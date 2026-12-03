from contextvars import copy_context
from importlib.resources import files
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from typing import Any

import evolis._plugin as plugin
import evolis.development_entry as entry
from evolis.checkout import BUILTIN_ACCEPTANCE
from evolis.run_store import RunStore
from evolis.session_binding import Caller, SessionBinding
from evolis.workflow import CapabilityRegistry
from evolis.workspace import WorkspaceError, bound_worktree, create_workspace
from test_guides import Host


class RepositoryRegistryTests(unittest.TestCase):
    COMPANY = 'Acme/alpha'
    EVOLIS = 'HuAzurestar/hermes-evolis'
    W1 = '11111111-1111-1111-1111-111111111111'
    W2 = '22222222-2222-2222-2222-222222222222'
    PROJECT = '33333333-3333-3333-3333-333333333333'
    I1 = '44444444-4444-4444-4444-444444444444'
    I2 = '55555555-5555-5555-5555-555555555555'
    NUMBER = 'POLA-93'

    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('MULTICA_CLI_PATH', None)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.profile = self.root / 'profile'
        (self.profile / 'evolis').mkdir(parents=True)
        self.first, self.second = self.root / 'src alpha', self.root / 'src evolis'
        self.first_head = self.make_repo(self.first, self.COMPANY)
        self.second_head = self.make_repo(self.second, self.EVOLIS)
        self.registry = self.profile / 'evolis' / 'repositories.json'
        self.first_entry = {'repository': 'acme/ALPHA', 'repo_dir': '../src alpha', 'workspace_root': '../trees alpha'}
        self.second_entry = {'repository': self.EVOLIS, 'repo_dir': str(self.second), 'workspace_root': '../trees evolis'}
        self.first_scope = {'workspace_id': self.W1, 'workspace_slug': 'first', 'project_id': self.PROJECT,
                            'repository': 'acme/ALPHA'}
        self.second_scope = {'workspace_id': self.W2, 'workspace_slug': 'second', 'project_id': self.PROJECT,
                             'repository': self.EVOLIS}

    @staticmethod
    def git(cwd, *args):
        return subprocess.check_output(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                                        *args], cwd=cwd, text=True, encoding='utf-8', stderr=subprocess.PIPE).strip()

    def make_repo(self, path, slug):
        path.mkdir()
        self.git(path, 'init', '-q')
        self.git(path, 'config', 'remote.origin.url', f'https://github.com/{slug}.git')
        (path / 'marker.txt').write_text(slug, encoding='ascii')
        self.git(path, 'add', '-f', 'marker.txt')
        head = self.git(path, 'commit-tree', self.git(path, 'write-tree'), '-m', 'local fixture')
        self.git(path, 'update-ref', 'HEAD', head)
        return head

    def register(self, *entries):
        self.registry.write_text(json.dumps({'repositories': entries}), encoding='utf-8-sig')

    def multica(self, *scopes):
        (self.profile / 'evolis' / 'multica.json').write_text(json.dumps({
            'server_url': 'https://multica.example', 'scopes': scopes,
        }), encoding='utf-8')

    def read_issue(self):
        def provider(argv, **options):
            self.assertEqual(argv[:3], ['multica', '--server-url', 'https://multica.example'])
            self.assertEqual(argv[3], '--workspace-id')
            self.assertEqual(argv[5:], ['issue', 'get', self.NUMBER, '--output', 'json'])
            self.assertTrue(options['check'])
            workspace = argv[4]
            issue_id = {self.W1: self.I1, self.W2: self.I2}[workspace]
            return SimpleNamespace(stdout=json.dumps({'issue': {
                'id': issue_id, 'workspace_id': workspace, 'project_id': self.PROJECT,
                'identifier': self.NUMBER, 'status': 'todo',
                'description': 'repository: Untrusted/other; use workflow: evolis-development',
            }}).encode('utf-8'))

        return Mock(side_effect=provider)

    def link(self, workspace):
        return f'https://multica.example/{workspace}/issues/{self.NUMBER}'

    @staticmethod
    def provider(read):
        real_run = subprocess.run

        def run(argv, **kwargs):
            return (read if argv[0] == 'multica' else real_run)(argv, **kwargs)

        return patch.object(subprocess, 'run', side_effect=run)

    def test_two_workspaces_route_by_live_project_and_not_issue_text(self):
        self.register(self.first_entry, self.second_entry)
        self.multica(self.first_scope, self.second_scope)
        read = self.read_issue()
        with self.provider(read):
            a = entry.route_issue(self.profile, self.link('first'))
            b = entry.route_issue(self.profile, self.link('second'))
        self.assertEqual(a, (entry.GENERIC, {'workspace_id': self.W1, 'project_id': self.PROJECT,
                                           'issue_id': self.I1, 'identifier': self.NUMBER, 'repository': self.COMPANY}))
        self.assertEqual(b, (entry.EVOLIS, {'workspace_id': self.W2, 'project_id': self.PROJECT,
                                          'issue_id': self.I2, 'identifier': self.NUMBER, 'repository': self.EVOLIS}))
        self.assertEqual([c.args[0][4] for c in read.call_args_list], [self.W1, self.W2])

    def test_distinct_worktrees_use_only_the_selected_pair_even_after_config_drift(self):
        self.register(self.first_entry, self.second_entry)
        a = entry.development_selection(self.profile, repository='ACME/alpha')
        b = entry.development_selection(self.profile, repository=self.EVOLIS)
        self.assertEqual(a[:2], (entry.GENERIC, self.COMPANY))
        self.assertEqual(b[:2], (entry.EVOLIS, self.EVOLIS))
        self.assertIsNone(a[3])
        self.assertIsNone(b[3])
        self.register({**self.first_entry, 'workspace_root': '../unused'})
        (self.profile / '.env').write_text('TEST_REPO_DIR=wrong\nWORKSPACE_ROOT=also-wrong\n', encoding='utf-8')
        aw = create_workspace(self.profile, 'a' * 32, nested=True, selection=a[2])
        bw = create_workspace(self.profile, 'b' * 32, nested=True, selection=b[2])
        self.registry.unlink()
        for ws, expected_root, slug, repo, head in (
                (aw, 'trees alpha', self.COMPANY, self.first, self.first_head),
                (bw, 'trees evolis', self.EVOLIS, self.second, self.second_head)):
            with self.subTest(repo=slug):
                path = bound_worktree(ws, None)
                self.assertEqual(path, self.root / expected_root / path.parent.name / slug.split('/')[1])
                self.assertEqual(ws['repo_dir'], str(repo))
                self.assertEqual(ws['base_sha'], head)
                self.assertEqual(self.git(path, 'rev-parse', 'HEAD'), head)
                self.assertEqual(self.git(path, 'rev-parse', '--abbrev-ref', 'HEAD'), 'HEAD')
                self.assertEqual((path / 'marker.txt').read_text(encoding='ascii'), slug)
                self.assertEqual(self.git(repo, 'status', '--porcelain'), '')
        self.assertFalse((self.root / 'unused').exists())

    def test_no_implicit_repository_for_ambiguous_profile_even_with_legacy_fallback(self):
        self.register(self.first_entry, self.second_entry)
        (self.profile / '.env').write_text('TEST_REPO_DIR="../src alpha"\nWORKSPACE_ROOT=../legacy\n', encoding='utf-8')
        with self.assertRaisesRegex(WorkspaceError, 'Select an explicit repository: acme/ALPHA, HuAzurestar/hermes-evolis'):
            entry.configured_origin(self.profile)
        for value in ('Unknown/repo', '../src alpha', 'https://github.com/Acme/alpha.git'):
            with self.subTest(value=value), self.assertRaises(WorkspaceError):
                entry.development_selection(self.profile, repository=value)
        self.assertFalse((self.root / 'legacy').exists())

    def test_registry_mismatch_duplicate_and_invalid_registry_fail_closed(self):
        (self.profile / '.env').write_text('TEST_REPO_DIR="../src alpha"\nWORKSPACE_ROOT=../legacy\n', encoding='utf-8')
        cases = [(({**self.first_entry, 'repo_dir': self.second_entry['repo_dir']},), 'does not match'),
                 ((self.first_entry, {**self.second_entry, 'repository': self.COMPANY}), 'Duplicate repository slug'),
                 (({**self.first_entry, 'workspace_root': '../src alpha/work'},), 'Invalid Profile'),
                 (({**self.first_entry, 'default_workflow': entry.EVOLIS},), 'Invalid Profile'),
                 ((), 'Invalid Profile')]
        for rows, message in cases:
            with self.subTest(rows=rows):
                self.register(*rows)
                with self.assertRaisesRegex(WorkspaceError, message):
                    entry.configured_origin(self.profile)
        self.registry.write_text('{"repositories":[],"repositories":[]}', encoding='utf-8')
        with self.assertRaisesRegex(WorkspaceError, 'Invalid Profile'):
            entry.configured_origin(self.profile)
        self.assertFalse((self.root / 'legacy').exists())

    def test_legacy_pair_and_registry_default_keep_explicit_workflow_authority(self):
        (self.profile / '.env').write_text('TEST_REPO_DIR="../src alpha"\nWORKSPACE_ROOT=../legacy\n', encoding='utf-8')
        self.assertEqual(entry.configured_origin(self.profile), (self.first, self.COMPANY))
        self.assertEqual(entry.development_selection(self.profile, repository='acme/alpha'),
                         (entry.GENERIC, self.COMPANY, (self.first, self.root / 'legacy'), None))
        with self.assertRaisesRegex(WorkspaceError, 'does not match the local Git origin'):
            entry.development_selection(self.profile, repository=self.EVOLIS)
        with self.assertRaisesRegex(WorkspaceError, 'workflow does not match'):
            entry.development_selection(self.profile, workflow_name=entry.EVOLIS)
        self.register({**self.first_entry, 'default_workflow': 'custom-development'})
        self.assertEqual(entry.development_selection(self.profile)[0], 'custom-development')
        self.assertEqual(entry.development_selection(self.profile, workflow_name=entry.GENERIC)[0], entry.GENERIC)

    def test_selected_origin_must_have_one_literal_and_effective_fetch_and_push_url(self):
        self.register(self.first_entry)
        for key, value, message in (
                ('url.https://github.com/Other/alpha.git.insteadOf', f'https://github.com/{self.COMPANY}.git', 'fetch and push'),
                ('remote.origin.pushurl', 'https://github.com/Other/alpha.git', 'fetch and push'),
                ('remote.origin.url', '', 'unique HTTPS')):
            with self.subTest(key=key):
                self.git(self.first, 'config', '--add', key, value)
                try:
                    with self.assertRaisesRegex(WorkspaceError, message):
                        entry.configured_origin(self.profile)
                finally:
                    self.git(self.first, 'config', '--fixed-value', '--unset', key, value)
        self.assertFalse((self.root / 'trees alpha').exists())

    def test_issue_repository_conflict_or_ambiguity_never_creates_worktree(self):
        self.register(self.first_entry, self.second_entry)
        self.multica(self.first_scope)
        read = self.read_issue()
        with self.provider(read):
            with self.assertRaisesRegex(WorkspaceError, 'does not match the authorized Multica issue scope'):
                entry.development_selection(self.profile, issue_url=self.link('first'), repository=self.EVOLIS)
            self.multica(self.first_scope, {**self.first_scope, 'repository': self.EVOLIS})
            with self.assertRaisesRegex(WorkspaceError, 'maps to multiple repositories'):
                entry.route_issue(self.profile, self.link('first'))
            self.assertEqual(entry.development_selection(self.profile, issue_url=self.link('first'),
                                                         repository=self.EVOLIS)[:2], (entry.EVOLIS, self.EVOLIS))
            self.multica({k: v for k, v in self.first_scope.items() if k != 'repository'})
            with self.assertRaisesRegex(WorkspaceError, 'No repository is configured'):
                entry.route_issue(self.profile, self.link('first'))
        self.assertFalse((self.root / 'trees alpha').exists())
        self.assertFalse((self.root / 'trees evolis').exists())

    def test_short_identifier_uses_only_a_unique_configured_workspace(self):
        self.register(self.first_entry, self.second_entry)
        self.multica(self.first_scope, self.second_scope)
        read = self.read_issue()
        with self.provider(read):
            with self.assertRaisesRegex(WorkspaceError, 'Multiple Multica workspaces'):
                entry.route_issue(self.profile, self.NUMBER)
            read.assert_not_called()
            self.multica(self.first_scope)
            workflow, issue = entry.route_issue(self.profile, self.NUMBER)
        self.assertEqual((workflow, issue['issue_id'], issue['repository']), (entry.GENERIC, self.I1, self.COMPANY))
        read.assert_called_once()

    def install_verify_only(self):
        assets = files('evolis.assets')
        for kind, names in (('workflow', ('verify-only',)),
                            ('task', ('verify-workspace', 'verify-change', 'verify-summary'))):
            dest = self.profile / kind
            dest.mkdir()
            for name in names:
                filename = f'{name}.yaml'
                (dest / filename).write_bytes(assets.joinpath(kind + 's').joinpath(filename).read_bytes())
        return CapabilityRegistry({}, BUILTIN_ACCEPTANCE)

    def test_verify_only_uses_registry_and_keeps_original_worktree_after_registry_changes(self):
        capabilities = self.install_verify_only()
        self.register(self.second_entry)
        (self.profile / '.env').write_text('TEST_REPO_DIR="../src alpha"\nWORKSPACE_ROOT=../legacy\n', encoding='utf-8')
        service = SessionBinding(self.profile)
        caller = Caller('fixture-session', 'fixture-route')
        run = service.run(caller, {'workflow_name': 'verify-only'}, capabilities)
        workspace = run['workspace']
        self.assertEqual(workspace['repo_dir'], str(self.second))
        self.assertEqual(workspace['base_sha'], self.second_head)
        expected = self.root / 'trees evolis' / run['run_id']
        self.assertEqual(Path(workspace['worktree']), expected)
        self.register(self.first_entry)
        self.assertEqual(service.run(caller, {'run_id': run['run_id']}, capabilities)['workspace'], workspace)
        self.assertEqual((expected / 'marker.txt').read_text(encoding='ascii'), self.EVOLIS)
        self.assertFalse((self.root / 'legacy').exists())

    def test_direct_git_run_requires_registry_selection_before_creating_worktree(self):
        capabilities = self.install_verify_only()
        store = RunStore(self.profile)
        (self.profile / '.env').write_text('TEST_REPO_DIR="../src alpha"\nWORKSPACE_ROOT=../legacy\n', encoding='utf-8')
        self.register(self.first_entry, self.second_entry)
        with self.assertRaisesRegex(WorkspaceError, 'Select an explicit repository'):
            store.create('verify-only', capabilities)
        self.registry.write_text('invalid', encoding='utf-8')
        with self.assertRaisesRegex(WorkspaceError, 'Invalid Profile'):
            store.create('verify-only', capabilities)
        self.assertEqual(list(store.list_runs()), [])
        self.assertFalse((self.root / 'legacy').exists())

        # Non-Git workflows do not require or inspect repository configuration.
        (self.profile / 'workflow' / 'read-only.yaml').write_text(
            'schema: evolis.workflow/v1\nid: read-only\ntasks:\n'
            '  - {id: read, uses: read, rely: []}\n', encoding='utf-8')
        (self.profile / 'task' / 'read.yaml').write_text(
            'title: Read only\nguide: Read only\ntools: []\nacceptance: []\n', encoding='utf-8')
        self.assertNotIn('workspace', store.create('read-only', capabilities))

    def test_issue_entities_match_whole_references_in_natural_language(self):
        link = self.link('first')
        for text, ref in ((f'继续工作 {self.NUMBER} 数学工作流', self.NUMBER), (f'{self.NUMBER}。', self.NUMBER),
                          (f'处理{self.NUMBER}中的问题', self.NUMBER), (f'{link} 请开始', link),
                          (f'Implement [issue]({link}).', link), (f'fix {self.I1}!', self.I1)):
            with self.subTest(text=text):
                self.assertEqual(entry.issue_entities(text)[0], (ref,))
        for text in (f'> {link}', f'`{self.NUMBER}`', f'prefix-{self.NUMBER}', f'{self.NUMBER}0z',
                     f'{self.NUMBER}.txt', f'{link}?next={self.NUMBER}', f'{link}/tail', f'test/{self.NUMBER}', 'pola-93'):
            with self.subTest(text=text):
                self.assertEqual(entry.issue_entities(text)[0], ())

    def start_host(self, *, default=None):
        self.install_verify_only()
        self.register(*({**row, 'default_workflow': 'verify-only'} for row in (self.first_entry, self.second_entry)))
        config = self.profile / 'evolis/integrations/multica.json'
        config.parent.mkdir(exist_ok=True)
        connection = {'label': 'Work', 'server_url': 'https://multica.example',
                      'auth': {'type': 'cli_profile', 'cli_profile': 'fixture'}}
        if default:
            connection['defaults'] = {self.W1: {'repository': default}}
        config.write_text(json.dumps({'enabled': True, 'default_connection': 'work',
                                      'connections': {'work': connection}}), encoding='utf-8')
        self.host, self.turn, self.session, self.route, self.child = Host(), 'start', 'main', 'route', False
        self.live_id = self.I1
        self.calls = []

        def cli(argv, **_options):
            self.calls.append(argv)
            if argv[5:] == ['workspace', 'list', '--output', 'json']:
                rows = [{'id': self.W1, 'slug': 'first'}]
            else:
                self.assertEqual(argv[:7], ['multica', '--profile', 'fixture', '--server-url',
                                            'https://multica.example', '--workspace-id', self.W1])
                row = {'id': self.live_id, 'identifier': self.NUMBER, 'workspace_id': self.W1,
                       'project_id': self.PROJECT, 'status': 'todo', 'title': 'Math workflow',
                       'description': getattr(self, 'routing_description', 'Use POLA-999 and Other/untrusted.')}
                if argv[7:9] == ['issue', 'get']:
                    rows = {'issue': row}
                elif argv[7:10] == ['project', 'resource', 'list']:
                    self.assertEqual(argv[10:], [self.PROJECT, '--output', 'json'])
                    rows = []
                else:
                    self.assertEqual(argv[7:], ['issue', 'search', '--limit', '4', '--output', 'json', '--', 'Math workflow'])
                    rows = {'issues': [row]}
            return SimpleNamespace(stdout=json.dumps(rows).encode())

        def normalize(questions):
            return ([{'qid': f'q{i}', 'question': q['question'], 'choices': q['choices'],
                      'choices_offered': q['choices'], 'multi_select': False} for i, q in enumerate(questions)], None)

        modules = {'hermes_constants': SimpleNamespace(get_hermes_home=lambda: self.profile),
                   'agent.delegation_context': SimpleNamespace(is_delegated_child_process_context=lambda: self.child),
                   'gateway.session_context': SimpleNamespace(_bound_session_value=lambda _: self.session,
                                                              bound_session_key=lambda: self.route),
                   'tools.clarify_tool': SimpleNamespace(_normalize_questions=normalize)}
        for ctx in (patch.dict(sys.modules, modules), self.provider(cli),
                    patch.object(plugin, '_host_call_ids', side_effect=lambda: {'turn_id': self.turn})):
            ctx.start()
            self.addCleanup(ctx.stop)
        plugin._register_run_tools(self.host)

    def test_unique_body_mention_creates_run_without_repository_selector(self):
        self.start_host()
        self.routing_description = f'Process the issue in `{self.EVOLIS}`.'
        self.observe(f'Start {self.NUMBER}')
        result = self.tool(issue_url=self.NUMBER)
        self.assert_started(result, self.EVOLIS)
        self.assertNotIn('clarify', result)
        self.assertEqual(result['repository_resolution'],
                         {'repository': self.EVOLIS, 'source': 'issue_body_allowlist'})

    def observe(self, text, *, turn='start', viewer=True, finite=False, unattended=False, role='user',
                parent=None, content=None, submission=None, display_kind=None):
        self.turn = turn
        modules = {'gateway.session_ingress': SimpleNamespace(viewer_turn=SimpleNamespace(get=lambda: viewer or None)),
                   'gateway.session_finite': SimpleNamespace(finite_turn_required=lambda: finite, unattended_turn=lambda: unattended)}
        with patch.dict(sys.modules, modules):
            return self.signal('pre_llm_call', turn_id=turn, user_message=text, parent_session_id=parent,
                               conversation_history=[{'role': role, 'content': text if content is None else content,
                                                      'display_kind': display_kind,
                                                      'display_metadata': {'submission_id': submission if submission is not None else turn}}])

    def signal(self, name, **facts):
        return [hook(session_id=self.session, **facts) for hook in self.host.hooks[name]]

    def tool(self, name='evolis_run', **args):
        return json.loads(self.host.tools[name](args, session_id=self.session))

    def clarify(self, args, choice, *, outcome='submitted', stale=False, presented=True, call='pick', resolved=True):
        facts = {'tool_name': 'clarify', 'turn_id': self.turn, 'tool_call_id': call}

        def native():
            copy_context().run(self.signal, 'pre_tool_call', **facts, args=args)
            if presented:
                self.signal('on_human_input_request', kind='clarify', request_id='native')
                if resolved:
                    self.signal('on_human_input_resolved', kind='clarify',
                                request_id='other' if stale else 'native', outcome=outcome)

        self.host.middleware['tool_execution'](**facts, session_id=self.session, next_call=native)
        q, = args['questions']
        result = {'outcome': 'submitted', 'responses': [{'question': q['question'], 'choices_offered': q['choices'],
                                                        'status': 'answered', 'user_response': choice}]}
        self.signal('post_tool_call', **facts, args=args, result=json.dumps(result), status='ok')

    def assert_no_run(self):
        self.assertEqual(list(RunStore(self.profile).list_runs()), [])
        self.assertFalse((self.root / 'trees alpha').exists())
        self.assertFalse((self.root / 'trees evolis').exists())

    def assert_started(self, result, repository):
        self.assertIn('run_id', result, result)
        stored = RunStore(self.profile).read(result['run_id'])
        self.assertEqual(stored['execution_scope']['issue']['issue_id'], self.I1)
        self.assertEqual(stored['execution_scope']['issue']['workspace_id'], self.W1)
        self.assertEqual(stored['execution_scope']['repository'], repository)
        expected = self.first if repository == self.COMPANY else self.second
        self.assertEqual(stored['workspace']['repo_dir'], str(expected))
        self.assertTrue(Path(stored['workspace']['worktree']).is_dir())

    def test_current_human_natural_text_and_workspace_default(self):
        self.start_host(default=self.COMPANY)
        cases: tuple[dict[str, Any], ...] = ({'viewer': False}, {'finite': True}, {'role': 'tool'},
                                            {'parent': 'parent'}, {'content': 'not the original input'})
        for i, kwargs in enumerate(cases):
            self.observe(self.NUMBER, turn=f'not-human-{i}', **kwargs)
            self.assertIn('current human turn', self.tool(issue_url=self.NUMBER)['error'])
        self.observe(f'继续工作 {self.NUMBER} 数学工作流。')
        for args in ({'issue_url': 'POLA-999'}, {'issue_url': self.link('first')},
                     {'issue_url': self.NUMBER, 'repository': self.EVOLIS},
                     {'issue_url': self.NUMBER, 'release_branch': 'release-20261128000000-123'}):
            self.assertIn('error', self.tool(**args))
        self.assertEqual(self.calls, [])
        self.assert_no_run()
        self.assert_started(self.tool(issue_url=self.NUMBER), self.COMPANY)

    def test_reopen_refreshes_scope_for_original_issue_and_repo(self):
        self.start_host(default=self.COMPANY)
        self.observe(self.NUMBER)
        original = self.tool(issue_url=self.NUMBER)
        self.assert_started(original, self.COMPANY)
        self.observe('Reopen the Run', turn='before-logout')
        self.assertIn('error', self.tool(reopen=True))
        self.assertTrue(self.tool('evolis_logout')['unbound'])
        self.observe('Reopen the Run', turn='before-logout')
        self.assertIn('error', self.tool(reopen=True))
        self.assertIn('error', self.tool(run_id=original['run_id']))
        store = RunStore(self.profile)
        before = store.read(original['run_id'])
        config = self.profile / 'evolis/integrations/multica.json'
        cfg = json.loads(config.read_text())
        connection = cfg['connections']['work']
        connection['defaults'][self.W1]['repository'] = self.EVOLIS
        role = {'agent_id': self.I2, 'platform': 'hermes', 'label': 'Reviewer'}
        connection['roles'] = {self.W1: {'reviewer': role}}
        config.write_text(json.dumps(cfg))
        context, = self.observe('用原工单新建 Run', turn='reopen')
        self.assertIn('{"reopen": true}', context['context'])
        invalid: tuple[dict[str, Any], ...] = ({'issue_url': self.NUMBER}, {'reopen': True, 'issue_url': 'POLA-999'},
                                              {'reopen': True, 'repository': self.EVOLIS},
                                              {'reopen': True, 'release_branch': 'release-20261128000000-123'},
                                              {'reopen': False}, {'reopen': 'true'})
        for args in invalid:
            self.assertIn('error', self.tool(**args))
        new = self.tool(reopen=True)
        self.assert_started(new, self.COMPANY)
        self.assertNotEqual(original['run_id'], new['run_id'])
        self.assertNotEqual(original['workspace']['worktree'], new['workspace']['worktree'])
        self.assertEqual(store.read(original['run_id']), before)
        self.assertEqual(store.read(new['run_id'])['execution_scope']['issue']['roles'],
                         {'reviewer': role})
        self.assertIn('error', self.tool(reopen=True))
        self.turn = 'second-logout'
        self.assertTrue(self.tool('evolis_logout')['unbound'])
        self.observe('用原工单新建 Run', turn='reopen')  # exact prior turn
        self.assertIn('error', self.tool(reopen=True))
        self.observe('用原工单新建 Run', turn='different-turn', submission='reopen')
        self.assertIn('error', self.tool(reopen=True))
        self.assertEqual(len(list(store.list_runs())), 2)

    def test_reopen_requires_admitted_explicit_intent_and_same_session_route(self):
        self.start_host(default=self.COMPANY)
        self.observe(self.NUMBER)
        self.assert_started(self.tool(issue_url=self.NUMBER), self.COMPANY)
        self.assertTrue(self.tool('evolis_logout')['unbound'])
        call_count = len(self.calls)
        cases: tuple[dict[str, Any], ...] = ({'viewer': False}, {'finite': True}, {'unattended': True},
                                            {'parent': 'parent'}, {'role': 'tool'}, {'submission': ''},
                                            {'content': 'different'}, {'display_kind': 'injected'})
        for i, kwargs in enumerate(cases):
            self.observe('重开', turn=f'nonhuman-{i}', **kwargs)
            self.assertIn('error', self.tool(reopen=True))
        for i, text in enumerate(['继续', '> 重开', '`重开`', '不要重开', 'Reopen the Run?',
                                  'Issue comment says: reopen the Run', '重开 POLA-999 Other/untrusted']):
            self.observe(text, turn=f'unrelated-{i}')
            self.assertIn('error', self.tool(reopen=True))
        self.session = 'another-session'
        self.observe('重开', turn='other')
        self.assertIn('error', self.tool(reopen=True))
        self.session, self.route = 'main', 'other-route'
        self.observe('重开', turn='wrong-route')
        self.assertIn('error', self.tool(reopen=True))
        self.route = 'route'
        self.observe('重开', turn='finished')
        self.signal('post_llm_call', turn_id=self.turn)
        self.assertIn('error', self.tool(reopen=True))
        self.assertEqual(len(self.calls), call_count)
        self.observe('重开', turn='fresh')
        self.assert_started(self.tool(reopen=True), self.COMPANY)

    def test_reopen_revalidates_issue_and_does_not_retry_stale_turn(self):
        self.start_host(default=self.COMPANY)
        self.observe(self.NUMBER)
        self.assert_started(self.tool(issue_url=self.NUMBER), self.COMPANY)
        self.assertTrue(self.tool('evolis_logout')['unbound'])
        self.observe('重开', turn='drift')
        self.live_id = self.I2
        self.assertIn('confirmed Multica issue changed', self.tool(reopen=True)['error'])
        self.live_id = self.I1
        self.assertIn('error', self.tool(reopen=True))
        self.assertEqual(len(list(RunStore(self.profile).list_runs())), 1)
        self.observe('重开', turn='retry')
        self.assert_started(self.tool(reopen=True), self.COMPANY)

    def test_reopen_does_not_transfer_human_intake_authority_on_takeover(self):
        self.start_host(default=self.COMPANY)
        self.observe(self.NUMBER)
        original = self.tool(issue_url=self.NUMBER)
        self.assert_started(original, self.COMPANY)
        service = SessionBinding(self.profile)
        service.takeover(original['run_id'], 'other', expected_revision=0)
        self.session = 'other'
        self.assertEqual(self.tool(run_id=original['run_id'])['run_id'], original['run_id'])
        self.assertTrue(self.tool('evolis_logout')['unbound'])
        self.observe('重开', turn='other-reopen')
        self.assertIn('error', self.tool(reopen=True))
        self.session = 'main'
        self.observe('重开', turn='original-reopen')
        self.assertIn('error', self.tool(reopen=True))
        self.assertEqual(len(list(service.store.list_runs())), 1)

    def test_reopen_cannot_skip_an_intervening_nonissue_run(self):
        self.start_host(default=self.COMPANY)
        self.observe(self.NUMBER)
        self.assert_started(self.tool(issue_url=self.NUMBER), self.COMPANY)
        self.assertTrue(self.tool('evolis_logout')['unbound'])
        self.turn = 'intervening-run'
        self.assertIn('run_id', self.tool(workflow_name='verify-only', repository=self.COMPANY))
        self.assertTrue(self.tool('evolis_logout')['unbound'])
        self.observe('重开', turn='reopen')
        self.assertIn('error', self.tool(reopen=True))
        self.assertEqual(len(list(RunStore(self.profile).list_runs())), 2)

    def test_repository_chat_reply_uses_same_issue_and_requires_human_choice(self):
        self.start_host()
        ref = self.link('first')
        self.observe(f'{ref} 请开始。')
        need = self.tool(issue_url=ref)
        self.assertEqual(need.get('repositories'), ['acme/ALPHA', self.EVOLIS])
        self.assertIn('error', self.tool(issue_url=ref, repository=self.EVOLIS))
        self.assert_no_run()
        self.signal('post_llm_call', turn_id=self.turn)
        self.observe(self.EVOLIS, turn='synthetic', viewer=False)
        self.assertIn('error', self.tool(issue_url=ref, repository=self.EVOLIS))
        self.observe(f'用 {self.EVOLIS}。', turn='select')
        self.assertIn('error', self.tool(issue_url=self.NUMBER, repository=self.EVOLIS))
        self.assertIn('error', self.tool(issue_url=ref, repository=self.COMPANY))
        self.assert_started(self.tool(issue_url=ref, repository=self.EVOLIS), self.EVOLIS)

    def test_repository_native_choice_rejects_unrelated_or_cancelled_receipts(self):
        self.start_host()
        self.observe(f'{self.NUMBER}。')
        need = self.tool(issue_url=self.NUMBER)
        self.assertIn('clarify', need, need)
        cases: tuple[dict[str, Any], ...] = ({'stale': True}, {'presented': False}, {'outcome': 'cancelled'}, {'resolved': False})
        for i, kwargs in enumerate(cases):
            self.clarify(need['clarify'], self.EVOLIS, call=f'wrong-{i}', **kwargs)
            self.assertIn('error', self.tool(issue_url=self.NUMBER, repository=self.EVOLIS))
        self.assert_no_run()
        self.clarify(need['clarify'], self.EVOLIS)
        self.assert_started(self.tool(issue_url=self.NUMBER, repository=self.EVOLIS), self.EVOLIS)

    def test_repository_reply_cannot_rebind_an_issue_whose_short_id_drifted(self):
        self.start_host()
        self.observe(f'Start {self.NUMBER}.')
        self.assertIn('repositories', self.tool(issue_url=self.NUMBER))
        self.signal('post_llm_call', turn_id=self.turn)
        self.observe(self.EVOLIS, turn='select')
        self.live_id = self.I2
        self.assertIn('confirmed Multica issue changed', self.tool(issue_url=self.NUMBER, repository=self.EVOLIS)['error'])
        self.assert_no_run()

    def test_title_lookup_has_no_authority_until_native_confirmation(self):
        self.start_host(default=self.COMPANY)
        self.observe('Start the Math workflow issue')
        result = self.tool('evolis_issue_search', query='Math workflow')
        self.assertIn('candidates', result, result)
        card, = result['candidates']
        self.assertEqual(set(card), {'choice', 'issue_url', 'identifier', 'title'})
        self.assert_no_run()
        self.assertIn('error', self.tool(issue_url=card['issue_url']))
        self.clarify(result['clarify'], 'POLA-999', call='not-a-choice')
        self.assertIn('error', self.tool(issue_url=card['issue_url']))
        self.clarify(result['clarify'], card['choice'])
        self.assertIn('error', self.tool(issue_url=self.NUMBER))  # confirmation authorizes exact candidate link only
        self.assert_started(self.tool(issue_url=card['issue_url']), self.COMPANY)

    def test_title_lookup_can_be_confirmed_in_later_chat_turn(self):
        self.start_host(default=self.COMPANY)
        self.observe('Start the Math workflow issue')
        result = self.tool('evolis_issue_search', query='Math workflow')
        self.assertIn('candidates', result, result)
        card, = result['candidates']
        self.signal('post_llm_call', turn_id=self.turn)
        self.observe('Yes, that one', turn='vague')
        self.assertIn('error', self.tool(issue_url=card['issue_url']))
        self.assert_no_run()
        self.observe(f"确认开始 {card['issue_url']}。", turn='confirm')
        self.assert_started(self.tool(issue_url=card['issue_url']), self.COMPANY)

    def test_named_connection_pins_verified_routing_and_rejects_conflicting_slug(self):
        self.register(self.first_entry, self.second_entry)
        config = self.profile / 'evolis/integrations/multica.json'
        config.parent.mkdir()
        config.write_text(json.dumps({'enabled': True, 'default_connection': 'work', 'connections': {'work': {
            'label': 'Work', 'server_url': 'https://multica.example',
            'auth': {'type': 'cli_profile', 'cli_profile': 'fixture'},
            'defaults': {self.W1: {'project_id': self.PROJECT, 'repository': self.COMPANY}},
        }}}), encoding='utf-8')
        read_issue = self.read_issue()

        def read(argv, **kwargs):
            self.assertEqual(argv[:5], ['multica', '--profile', 'fixture', '--server-url', 'https://multica.example'])
            if argv[5:] == ['workspace', 'list', '--output', 'json']:
                return SimpleNamespace(stdout=json.dumps([{'id': self.W1, 'slug': 'first'},
                                                         {'id': self.W2, 'slug': 'second'}]).encode())
            if argv[7:10] == ['project', 'resource', 'list']:
                self.assertEqual(argv[5:], ['--workspace-id', self.W1, 'project', 'resource', 'list',
                                            self.PROJECT, '--output', 'json'])
                return SimpleNamespace(stdout=b'[]')
            return read_issue([argv[0], *argv[3:]], **kwargs)

        with self.provider(read):
            workflow, issue = entry.route_issue(self.profile, self.link('first'))
            self.assertEqual((workflow, issue['repository'], issue['connection'], issue['issue_id']),
                             (entry.GENERIC, self.COMPANY, 'work', self.I1))
            self.assertRegex(issue['connection_fingerprint'], r'^[0-9a-f]{64}$')
            self.assertNotIn('description', issue)
            override, slug, pair, overridden_issue = entry.development_selection(
                self.profile, issue_url=self.link('first'), repository=self.EVOLIS.lower())
            self.assertEqual((override, slug, pair), (entry.EVOLIS, self.EVOLIS, (self.second, self.root / 'trees evolis')))
            self.assertEqual(overridden_issue, {**issue, 'repository': self.EVOLIS})
            with self.assertRaisesRegex(WorkspaceError, 'not registered'):
                entry.route_issue(self.profile, self.link('first'), 'Other/unregistered')
            self.registry.unlink()
            (self.profile / '.env').write_text('TEST_REPO_DIR="../src evolis"\nWORKSPACE_ROOT=../legacy\n', encoding='utf-8')
            with self.assertRaisesRegex(WorkspaceError, 'requires a registered repository'):
                entry.route_issue(self.profile, self.link('first'), self.EVOLIS)
        self.assertEqual([choice.args[0][4] for choice in read_issue.call_args_list], [self.W1] * 3)
        self.assertFalse((self.root / 'trees alpha').exists())
        self.assertFalse((self.root / 'trees evolis').exists())
