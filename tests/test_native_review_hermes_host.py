"""Hermes host regression. Run with the Hermes checkout on PYTHONPATH and EVOLIS_HERMES_HOST_TEST=1."""

import json
import os
from hashlib import sha256
from unittest import skipUnless
from unittest.mock import Mock, patch

from evolis import builtin_pipeline as pipeline, development_entry as entry
from evolis.asset_install import AssetManager, CAPABILITIES
from evolis.await_tool import AwaitTool
from evolis.workflows.development import review_materials
from test_builtin_development import _DevelopmentFixture, git
from test_prepare_merge_method import repo_settings


@skipUnless(os.environ.get('EVOLIS_HERMES_HOST_TEST') == '1', 'requires a real Hermes host checkout')
class NativeReviewHostTest(_DevelopmentFixture):
    def setUp(self):
        super().setUp()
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
        for i in range(18):
            (self.cwd / f'source_{i:02d}.py').write_text(''.join(f'line_{j:03d} = {j}  # candidate {i}\n' for j in range(220)))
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
        self.facts = self.call('review', pipeline.REVIEW, pr_number=4, source_paths=['change.txt'])
        self.assertEqual(self.facts.get('state'), 'hermes_review_required', self.facts)

    def test_native_child_receives_every_byte_through_real_host_dispatch(self):
        from agent.subagent_lifecycle import SubagentLifecycleService
        from hermes_cli.plugins import PluginContext, PluginManifest, get_plugin_manager
        from persistence_assembly import open_persistence, profile_scope
        from run_agent import AIAgent
        from tests.e2e.core.history._helpers import NO_BACKGROUND_REVIEW, OFFLINE_CONFIG
        from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall, write_hermes_home

        self.enterContext(patch.dict(os.environ, {'HERMES_HOME': str(self.profile)}))
        brief = review_materials.build(self.cwd, self.facts, ['change.txt'], {
            'head_sha': self.head, 'checkout': 'accepted', 'exit_code': 0})
        self.assertGreater(sum(map(len, brief.pages)), 203_212)
        with FakeLLMServer([]) as server:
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
            names = review_materials.TOOL
            server.push(ToolCall(names, {'page': 0}))
            for start in range(1, len(brief.pages), 8):
                server.push(ToolCall(names, {'page': start},
                                     parallel=[(names, {'page': i}) for i in range(start + 1, min(start + 8, len(brief.pages)))]))
            server.push(ToolCall(names, {'page': len(brief.pages)}),
                        Text(f'PASS {self.head}\nEvidence: fixture readback\nMaterials: {brief.pin["sha256"]}'))
            initial = tool.call(self.caller, 'review', 'large-fixture', 'Start native review')
            if initial['status'] != 'finished':
                state = self.binding.store.read(self.run_id)
                handle = state['control']['await']['handle']
                self.assertTrue(host.wait(handle, timeout_seconds=100).completed)
            terminal = tool.call(self.caller, 'review', 'large-fixture')
            self.assertEqual(terminal.get('child_state'), 'SUCCEEDED', terminal)
            self.assertEqual(tool.call(self.caller, 'review', 'large-fixture', 'Start native review'), terminal)
            received = {}
            out_of_bounds = False
            for request in server.main_requests():
                for m in request['messages']:
                    if m['role'] == 'tool' and isinstance(m.get('content'), str):
                        try:
                            page = json.loads(m['content'])
                        except json.JSONDecodeError:
                            continue
                        if 'untrusted_data' in page:
                            self.assertEqual(page['page'], page['end_page'])
                            received[page['page']] = page['untrusted_data']
                        elif 'outside the manifest' in page.get('error', ''):
                            out_of_bounds = True
            self.assertTrue(out_of_bounds, str(server.main_requests()[-1]['messages'][-2:])[:500])
            self.assertEqual(tuple(received.get(i) for i in range(len(brief.pages))), brief.pages)
            manifest = json.loads(received[0])
            for section in manifest['sections']:
                full = ''.join(received[i] for i in range(section['first'], section['last'] + 1))
                self.assertEqual(sha256(full.encode()).hexdigest(), section['sha256'])
            self.assertTrue(self.call('review', pipeline.REVIEW, pr_number=4, operation_id='large-fixture')['ready'])
            print(f'Hermes child read {len(received)} pages, {sum(map(len, received.values()))} characters; '
                  f'repo=Org/repo head={self.head} base={self.base} material={brief.pin["sha256"]}')
