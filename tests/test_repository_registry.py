from importlib.resources import files
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import evolis.development_entry as entry
from evolis.checkout import BUILTIN_ACCEPTANCE
from evolis.run_store import RunStore
from evolis.session_binding import Caller, SessionBinding
from evolis.workflow import CapabilityRegistry
from evolis.workspace import WorkspaceError, bound_worktree, create_workspace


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

    def test_issue_input_accepts_exact_action_or_reference_not_quotes_or_read_only_prose(self):
        link = self.link('first')
        for prefix in ('', 'implement ', 'Start work on: ', '完成', '开始工作：'):
            for ref in (self.NUMBER, link):
                with self.subTest(prefix=prefix, ref=ref):
                    self.assertEqual(entry.issue_input(prefix + ref), ref)
        for text in (f'> {link}', f'"{self.NUMBER}"', f'read {link}', f'check {self.NUMBER}', f'fix {self.NUMBER} now',
                     'pola-93'):
            with self.subTest(text=text):
                self.assertIsNone(entry.issue_input(text))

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
