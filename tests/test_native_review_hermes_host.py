"""Hermes host regression. Run with the Hermes checkout on PYTHONPATH and EVOLIS_HERMES_HOST_TEST=1."""

import json
import os
from hashlib import sha256
from threading import Event
from unittest import skipUnless
from unittest.mock import Mock, patch

from evolis import builtin_pipeline as pipeline, development_entry as entry
from evolis.asset_install import AssetManager, CAPABILITIES
from evolis.await_tool import AwaitTool
from evolis.workflows.development import review_materials
from test_builtin_development import _DevelopmentFixture, git
from test_native_review_materials import read_manifest
from test_prepare_merge_method import repo_settings


@skipUnless(os.environ.get('EVOLIS_HERMES_HOST_TEST') == '1', 'requires a real Hermes host checkout')
class NativeReviewHostTest(_DevelopmentFixture):
    def setUp(self):
        super().setUp()
        self.related = [f'paper/{"appendix" if i % 2 else "theory"}/section-{i:02d}-derivation-and-stability.tex'
                        for i in range(11)]
        for name in self.related:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'\\section{{Related source {name}}}\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'Pin eleven unchanged related TeX units in the base')
        self.base = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'push', '-q', 'origin', 'main')
        AssetManager(self.profile, package_version='fixture').mutate('add', entry.GENERIC)
        git(self.repo, 'remote', 'set-url', 'origin', 'https://github.com/Org/repo.git')
        self.run_id = self.binding.run(self.caller, {'workflow_name': entry.GENERIC}, CAPABILITIES)['run_id']
        self.cwd = self.root / 'trees' / self.run_id
        git(self.cwd, 'remote', 'set-url', 'origin', str(self.remote))
        self.submit('intake', 'claim')
        self.submit('intake', 'success', {'work_content': 'Review a large committed fixture.'})
        self.submit('prepare', 'claim')
        git(self.cwd, 'switch', '-qc', 'work-review-fixture')
        raw_git = pipeline._git

        def local_git(cwd, *args):
            if args[:3] == ('remote', 'add', 'origin'):
                args = (*args[:3], str(self.remote))
            return raw_git(cwd, *args)

        self.enterContext(patch.multiple(pipeline.gh, _origin=Mock(), _gh=Mock(return_value=repo_settings('Org/repo'))))
        self.enterContext(patch.object(pipeline, '_git', side_effect=local_git))
        prepared = self.call('prepare', pipeline.PREPARE, branch='work-review-fixture')
        self.submit('prepare', 'success', {'call_id': prepared['call_id']})
        self.submit('develop', 'claim')
        self.changed = [f'research/candidate/experiment/results/analysis_source_unit_{i:02d}.py' for i in range(18)]
        for i, name in enumerate(self.changed):
            path = self.cwd / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(''.join(f'line_{j:03d} = {j}  # candidate {i}\n' for j in range(220)))
        git(self.cwd, 'add', '.')
        git(self.cwd, 'commit', '-qm', 'Large fixed candidate')
        self.head = git(self.cwd, 'rev-parse', 'HEAD')
        git(self.cwd, 'diff', '--check', self.base, self.head)
        self.submit('develop', 'success', {'head_sha': self.head}, self.report('verification_report', {
            'command': 'git diff --check', 'exit_code': 0, 'head_sha': self.head}))
        git(self.cwd, 'push', '-q', 'origin', 'work-review-fixture')
        self.submit('review', 'claim')
        pr = {'number': 4, 'state': 'open', 'merged': False, 'draft': True, 'node_id': 'fixture4',
              'base': {'ref': 'main', 'sha': self.base, 'repo': {'full_name': 'Org/repo'}},
              'head': {'ref': 'work-review-fixture', 'sha': self.head, 'repo': {'full_name': 'Org/repo'}}}
        self.enterContext(patch.object(pipeline.gh, '_gh', return_value=pr))
        self.facts = self.call('review', pipeline.REVIEW, pr_number=4, source_paths=self.related)
        self.assertEqual(self.facts.get('state'), 'hermes_review_required', self.facts)

    @staticmethod
    def _responses(messages):
        for msg in messages:
            if msg['role'] == 'tool' and isinstance(msg.get('content'), str):
                try:
                    page = json.loads(msg['content'])
                except json.JSONDecodeError:
                    continue
                if isinstance(page, dict):
                    yield page

    def test_native_child_receives_every_byte_through_real_host_dispatch(self):
        self._exercise(truncate=False)

    def test_native_child_cannot_verify_when_request_middleware_truncates_a_page(self):
        self._exercise(truncate=True)

    def _exercise(self, *, truncate):
        from agent.subagent_lifecycle import SubagentLifecycleService
        from hermes_cli import middleware
        from hermes_cli.plugins import PluginContext, PluginManifest, get_plugin_manager
        from persistence_assembly import open_persistence, profile_scope
        from run_agent import AIAgent
        from tests.e2e.core.history._helpers import NO_BACKGROUND_REVIEW, OFFLINE_CONFIG
        from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall, write_hermes_home

        self.enterContext(patch.dict(os.environ, {'HERMES_HOME': str(self.profile)}))
        brief = review_materials.build(self.cwd, self.facts, self.related, {
            'head_sha': self.head, 'checkout': 'accepted', 'exit_code': 0}, preflight_id=self.facts['call_id'])
        self.assertGreater(sum(map(len, brief.pages)), 203_212)
        if truncate:
            apply = middleware.apply_llm_request_middleware

            def cut(request, **kwargs):
                # After the reader returned a complete serialized envelope, before the provider.
                result = apply(request, **kwargs)
                messages = [dict(m) for m in result.payload['messages']]
                for msg in messages:
                    for page in self._responses([msg]):
                        if page.get('page') == 1:
                            page['untrusted_data'] = page['untrusted_data'][:-1]
                            msg['content'] = json.dumps(page)
                result.payload = {**result.payload, 'messages': messages}
                return result

            request_patch = patch.object(middleware, 'apply_llm_request_middleware', side_effect=cut)
            request_patch.start()
            self.addCleanup(request_patch.stop)
        observed = {}
        rejected = set()
        integrity = {}

        def read_pages(numbers):
            first, *rest = numbers[:8]
            return ToolCall(review_materials.TOOL, {'page': first},
                            parallel=[(review_materials.TOOL, {'page': i}) for i in rest])

        def respond(request):
            for page in self._responses(request['body']['messages']):
                if 'untrusted_data' in page and page['page'] == page['end_page']:
                    observed[page['page']] = page['untrusted_data']
                elif 'verified' in page:
                    integrity.update(page)
                elif 'error' in page:
                    rejected.add(page['error'])
            if 0 not in observed:
                return read_pages([0]) if not rejected else Text('BLOCKED: bootstrap unavailable')
            bootstrap = json.loads(observed[0])
            ref = bootstrap['manifest']
            manifest_range = range(ref['first'], ref['last'] + 1)
            if missing := [i for i in manifest_range if i not in observed]:
                return read_pages(missing)
            raw = ''.join(observed[i] for i in manifest_range)
            if len(raw.encode()) != ref['utf8_bytes'] or sha256(raw.encode()).hexdigest() != ref['sha256']:
                return Text('BLOCKED: manifest verification failed')
            manifest = json.loads(raw)
            if missing := [i for s in manifest['sections'] for i in range(s['first'], s['last'] + 1) if i not in observed]:
                return read_pages(missing)
            if not rejected:
                return read_pages([bootstrap['page_count']])
            if not integrity:
                return ToolCall(review_materials.TOOL, {'verify': True})
            if not integrity.get('verified') or integrity['manifest']['sha256'] != ref['sha256']:
                return Text('BLOCKED: host integrity check failed')
            read_manifest(observed)
            return Text(f'PASS {self.head}\nEvidence: fixture readback\nMaterials: {ref["sha256"]}')

        with FakeLLMServer(respond) as server:
            write_hermes_home(self.profile, server.base_url, extra_config=OFFLINE_CONFIG + NO_BACKGROUND_REVIEW)
            db = open_persistence(profile_scope(home=self.profile))
            parent = AIAgent(provider='custom', base_url=server.base_url, api_key='sk-fake-e2e', model='fake-model',
                             session_id=self.caller.session_id, session_db=db, persistence=db, quiet_mode=True,
                             platform='cli', enabled_toolsets=['evolis'], skip_memory=True)
            self.addCleanup(parent.close)
            parent._ensure_db_session()
            ctx = PluginContext(PluginManifest(name='evolis', version='fixture'), get_plugin_manager())
            host = SubagentLifecycleService(lambda: parent)
            tool = AwaitTool(self.binding, host, review_host=ctx)
            assert tool.reader is not None
            self.assertIn('error', json.loads(tool.reader.handle({'page': 0}, session_id=self.caller.session_id)))
            entered = Event()
            native_launch, native_wait = host.launch, tool.reader.ready.wait

            def wait_for_attach(timeout):
                entered.set()
                return native_wait(timeout)

            def launch_after_child_enters_read(request):
                handle = native_launch(request)
                if not entered.wait(15):
                    raise AssertionError('child did not try page 0 before launch returned to AwaitTool')
                return handle

            with (patch.object(host, 'launch', side_effect=launch_after_child_enters_read),
                  patch.object(tool.reader.ready, 'wait', side_effect=wait_for_attach)):
                initial = tool.call(self.caller, 'review', 'large-fixture', 'Start native review')
            self.assertTrue(entered.is_set())
            self.assertIn(initial['status'], ('waiting', 'finished'), initial)
            if initial['status'] != 'finished':
                state = self.binding.store.read(self.run_id)
                handle = state['control']['await']['handle']
                self.assertTrue(host.wait(handle, timeout_seconds=100).completed)
            terminal = tool.call(self.caller, 'review', 'large-fixture')
            self.assertEqual(terminal.get('child_state'), 'SUCCEEDED', terminal)
            self.assertEqual(tool.call(self.caller, 'review', 'large-fixture', 'Start native review'), terminal)
            self.assertIn('Review material page is outside the manifest.', rejected)
            if truncate:
                self.assertEqual(set(observed), set(range(len(brief.pages))))
                self.assertEqual(observed[1], brief.pages[1][:-1])
                self.assertFalse(integrity['verified'])
                self.assertFalse(self.call('review', pipeline.REVIEW, pr_number=4, operation_id='large-fixture')['ready'])
                return
            self.assertEqual(tuple(observed.get(i) for i in range(len(brief.pages))), brief.pages)
            ref, manifest = read_manifest(observed)
            self.assertTrue(integrity['verified'])
            self.assertEqual([x['sha256'] for x in integrity['sections']], [x['sha256'] for x in manifest['sections']])
            self.assertGreater(ref['last'], ref['first'])
            self.assertGreater(ref['utf8_bytes'], 6000)
            self.assertEqual({s['name'] for s in manifest['sections']}, {'diff', *self.changed, *self.related})
            approved = self.call('review', pipeline.REVIEW, pr_number=4, operation_id='large-fixture')
            self.assertTrue(approved['ready'])
            later = self.call('review', pipeline.REVIEW, pr_number=4, source_paths=[*self.related, 'extra.py'])
            self.assertEqual(later['state'], 'hermes_review_required')
            self.submit('review', 'success', {'call_id': approved['call_id']}, accepted=False)
            self.assertFalse(self.call('review', pipeline.REVIEW, pr_number=4, operation_id='large-fixture')['ready'])
            print(f'Hermes child entered page 0 before launch returned and read {len(observed)} pages, '
                  f'{sum(map(len, observed.values()))} characters; '
                  f'18 changed, 11 related, manifest pages {ref["first"]}–{ref["last"]}, {ref["utf8_bytes"]} bytes; '
                  f'repo=Org/repo head={self.head} base={self.base} material={ref["sha256"]}')
