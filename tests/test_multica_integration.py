import copy
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import evolis.multica_intake as intake
from evolis.workspace import WorkspaceError

A = 'a1111111-1111-1111-1111-111111111111'
B = 'b2222222-2222-2222-2222-222222222222'
ISSUE = 'c3333333-3333-3333-3333-333333333333'
AGENT = 'd4444444-4444-4444-4444-444444444444'
RUNTIME = 'e5555555-5555-5555-5555-555555555555'
ROLE = {'agent_id': AGENT, 'platform': 'macos', 'label': 'Desk reviewer'}
TOKEN = 'synthetic-credential-value'
L = 'https://multica.example.invalid/dept'
R = 'https://multica.example.invalid/other'


class MulticaIntegrationTests(unittest.TestCase):
    def setUp(self):
        # Import per test so discovery also runs against the pre-feature tree.
        self.api = import_module('evolis.multica_integration')
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = {'enabled': True, 'default_connection': 'west', 'connections': {
            'west': {'label': 'West', 'server_url': L + '/', 'auth': {'type': 'cli_profile', 'cli_profile': 'desk.host'},
                     'roles': {A: {'reviewer': ROLE}}, 'defaults': {A: {'project_id': None, 'repository': 'org/repo'}}},
            'east': {'label': 'East', 'server_url': R, 'auth': {'type': 'env', 'env_var': 'EVOLIS_TEST_TOKEN'},
                     'roles': {A: {'reviewer': {**ROLE, 'platform': 'windows'}}}}}}
        self.calls = []
        self.memberships = {L: [A, B], R: [A]}
        self.issues = {(L, A): 'TEST-1', (L, B): 'SECOND-1', (R, A): 'TEST-1'}
        self.errors = {}
        p = patch('evolis.gateway.multica.subprocess.run', side_effect=self.cli)
        p.start()
        self.addCleanup(p.stop)
        p = patch.dict(os.environ, {'EVOLIS_TEST_TOKEN': TOKEN, 'MULTICA_TOKEN': 'ambient-token',
                                    'MULTICA_SERVER_URL': 'ambient-url', 'MULTICA_WORKSPACE_ID': B})
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop('MULTICA_CLI_PATH', None)
        self.expected_profile = ['--profile', 'desk.host']
        self.api.save_config(self.root, self.cfg)

    def cli(self, command, **kwargs):
        env = kwargs['env']
        self.assertEqual({k: v for k, v in kwargs.items() if k != 'env'},
                         {'capture_output': True, 'check': True, 'timeout': 20})
        self.assertNotIn(TOKEN, str(command))
        self.assertNotIn('MULTICA_SERVER_URL', env)
        self.assertNotIn('MULTICA_WORKSPACE_ID', env)

        server = command[command.index('--server-url') + 1]
        if server == R:
            self.assertEqual(env['MULTICA_TOKEN'], TOKEN)
            self.assertNotIn('EVOLIS_TEST_TOKEN', env)
        else:
            self.assertNotIn('MULTICA_TOKEN', env)
            self.assertNotIn('EVOLIS_TEST_TOKEN', env)
            self.assertEqual(command[1:command.index('--server-url')], self.expected_profile)
        self.calls.append(command)
        if command[-4:-2] == ['workspace', 'list']:
            result = [{'id': wid, 'slug': 'one' if wid == A else 'two', 'name': 'Workspace', 'secret': TOKEN}
                      for wid in self.memberships[server]]
        else:
            wid = command[command.index('--workspace-id') + 1]
            key = (server, wid)
            if command[-4:-2] == ['agent', 'list']:
                result = [{'id': AGENT, 'workspace_id': wid, 'name': 'Agent', 'runtime_id': RUNTIME,
                           'status': 'idle', 'instructions': TOKEN}]
            elif command[-4:-2] == ['runtime', 'list']:
                result = [{'id': RUNTIME, 'workspace_id': wid, 'status': 'online', 'metadata': {'os': 'darwin'},
                           'custom_env': TOKEN}]
            else:
                identifier = self.issues.get(key)
                if key in self.errors or command[-3] not in (identifier, ISSUE):
                    raise subprocess.CalledProcessError(self.errors.get(key, 4), command,
                                                        output=TOKEN, stderr=TOKEN)
                result = {'issue': {'id': ISSUE, 'workspace_id': wid, 'project_id': None, 'identifier': identifier,
                                    'status': 'backlog', 'description': 'Other issue: ' + R + '/one/issues/TEST-1',
                                    'unexpected': TOKEN}}
        return subprocess.CompletedProcess(command, 0, b'\xef\xbb\xbf' + json.dumps(result).encode(), b'\xff')

    def resolve(self, **identity):
        return intake.resolve_issue(self.root, identity)

    def test_routes_same_uuid_without_crossing_connection_or_roles(self):
        west = self.resolve(issue_url=L + '/one/issues/TEST-1')
        east = self.resolve(issue_url=R + '/one/issues/TEST-1')
        two = self.resolve(issue_url=L + '/two/issues/SECOND-1')
        self.assertEqual([r['connection'] for r in (west, east, two)], ['west', 'east', 'west'])
        self.assertEqual([r['workspace_id'] for r in (west, east, two)], [A, A, B])
        self.assertEqual(west['issue_id'], east['issue_id'])
        self.assertNotEqual(west['connection_fingerprint'], east['connection_fingerprint'])
        self.assertEqual([r['roles'].get('reviewer', {}).get('platform') for r in (west, east, two)],
                         ['macos', 'windows', None])
        self.assertEqual(west['repository'], 'org/repo')
        self.assertNotIn('repository', east)
        self.assertNotIn(TOKEN, json.dumps([west, east, two, self.api.load_config(self.root)]))
        self.assertNotIn('issue_content', west)

    def test_short_identifier_requires_a_unique_exact_result(self):
        self.assertEqual(self.resolve(issue_id='TEST-1')['workspace_id'], A)
        self.issues[L, B] = 'TEST-1'
        with self.assertRaisesRegex(WorkspaceError, 'ambiguous'):
            self.resolve(issue_id='TEST-1')
        self.assertEqual(self.resolve(issue_id='TEST-1', workspace_id=B)['workspace_id'], B)
        self.errors[L, B] = 7
        with self.assertRaises(self.api.MulticaReadFailure) as failure:
            self.resolve(issue_id='TEST-1')
        self.assertEqual(failure.exception.facts, {'kind': 'cli_exit', 'exit_code': 7})
        self.assertNotIn(TOKEN, str(failure.exception))
        self.assertIsNone(failure.exception.__cause__)

    def test_rejects_invalid_link_policy_and_disabled_before_io(self):
        for link in (L + '/one/issues/TEST-1?', L + '/one/issues/TEST-1#', L + '/one/issues/%54EST-1',
                     'https://name:password@multica.example.invalid/dept/one/issues/TEST-1',
                     'https://multica.example.invalid/dept-x/one/issues/TEST-1'):
            with self.subTest(link=link), self.assertRaises(WorkspaceError):
                self.resolve(issue_url=link)
        self.cfg['connections']['west'].update(workspace_policy='allowlist', allowed_workspace_ids=[A])
        self.api.save_config(self.root, self.cfg)
        with self.assertRaisesRegex(WorkspaceError, 'scope'):
            self.resolve(issue_id=ISSUE, workspace_id=B)
        self.api.save_config(self.root, {**self.cfg, 'enabled': False})
        with self.assertRaisesRegex(WorkspaceError, 'disabled'):
            self.resolve(issue_url=L + '/one/issues/TEST-1')
        self.assertEqual(self.calls, [])

    def test_bound_route_fingerprints_authority_and_freezes_roles(self):
        issue = self.resolve(issue_url=R + '/one/issues/TEST-1')
        self.cfg['connections']['east']['roles'] = {}
        self.api.save_config(self.root, self.cfg)
        command, env = self.api.command_for_bound(self.root, issue)
        self.assertEqual(command, ['multica', '--server-url', R])
        self.assertEqual(env['MULTICA_TOKEN'], TOKEN)
        refreshed = intake.resolve_issue(self.root, {'issue_id': ISSUE}, bound=issue)
        self.assertEqual(refreshed['roles'], issue['roles'])
        self.memberships[R] = []
        with self.assertRaisesRegex(WorkspaceError, 'accessible scope'):
            self.api.command_for_bound(self.root, issue)
        self.memberships[R] = [A]
        for change in ({'server_url': 'https://different.example.invalid'},
                       {'auth': {'type': 'env', 'env_var': 'OTHER_ENV'}},
                       {'workspace_policy': 'allowlist', 'allowed_workspace_ids': [B]}):
            with self.subTest(change=change):
                config = copy.deepcopy(self.cfg)
                config['connections']['east'].update(change)
                self.api.save_config(self.root, config)
                before = len(self.calls)
                with self.assertRaises(WorkspaceError):
                    self.api.command_for_bound(self.root, issue)
                self.assertEqual(len(self.calls), before)

    def test_remove_and_recreate_same_named_connection_revokes_old_binding(self):
        original = self.resolve(issue_url=R + '/one/issues/TEST-1')
        without = copy.deepcopy(self.cfg)
        without['connections'].pop('east')
        self.api.save_config(self.root, without)
        self.api.save_config(self.root, self.cfg)
        self.calls.clear()
        with self.assertRaisesRegex(WorkspaceError, 'authentication reference changed'):
            self.api.command_for_bound(self.root, original)
        self.assertEqual(self.calls, [])
        replacement = self.resolve(issue_url=R + '/one/issues/TEST-1')
        self.assertNotEqual(replacement['connection_fingerprint'], original['connection_fingerprint'])

    def test_cli_precedence_fingerprints_effective_executable_without_persisting_override(self):
        original = self.resolve(issue_id='TEST-1', workspace_id=A)
        path = self.root / self.api.CONFIG
        stored = json.loads(path.read_bytes())
        route = [L, {'type': 'cli_profile', 'cli_profile': 'desk.host'}, 'multica']
        old_route = hashlib.sha256(json.dumps(route, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        generation = stored['_connection_ids']['west']
        old_fingerprint = hashlib.sha256(f'{generation}:{old_route}'.encode()).hexdigest()
        self.assertEqual(original['connection_fingerprint'], old_fingerprint)
        self.assertEqual(self.calls[-1][0], 'multica')

        configured = str(self.root / 'configured-cli.exe')
        override = str(self.root / 'override cli.exe')
        self.cfg['connections']['west']['cli_path'] = configured
        self.api.save_config(self.root, self.cfg)
        configured_binding = self.resolve(issue_id='TEST-1', workspace_id=A)
        self.assertEqual(self.calls[-1][0], configured)
        with patch.dict(os.environ, {'MULTICA_CLI_PATH': override}):
            self.calls.clear()
            same_binding = self.resolve(issue_id='TEST-1', workspace_id=A)
            self.assertEqual(same_binding['connection_fingerprint'], configured_binding['connection_fingerprint'])
            self.assertEqual([cmd[0] for cmd in self.calls], [configured, configured])
            bound_command, env = self.api.command_for_bound(self.root, configured_binding)
            self.assertEqual(bound_command[0], configured)
            self.assertFalse('MULTICA_CLI_PATH' in env)
            before = path.read_bytes()
            self.api.save_config(self.root, self.cfg)
            self.assertEqual(path.read_bytes(), before)
        del self.cfg['connections']['west']['cli_path']
        self.api.save_config(self.root, self.cfg)
        with patch.dict(os.environ, {'MULTICA_CLI_PATH': override}):
            self.calls.clear()
            overridden_binding = self.resolve(issue_id='TEST-1', workspace_id=A)
            self.assertEqual([cmd[0] for cmd in self.calls], [override, override])
            self.assertEqual(self.api.command_for_bound(self.root, overridden_binding)[0][0], override)
            self.assertNotIn('cli_path', json.loads(path.read_bytes())['connections']['west'])
        self.calls.clear()
        with self.assertRaisesRegex(WorkspaceError, 'changed'):
            self.api.command_for_bound(self.root, overridden_binding)
        self.assertEqual(self.calls, [])

    def test_invalid_env_cli_is_ignored_only_when_explicitly_configured(self):
        configured = str(self.root / 'configured-cli.exe')
        self.cfg['connections']['west']['cli_path'] = configured
        self.api.save_config(self.root, self.cfg)
        for invalid in ('', 'relative.exe', str(self.root / 'bad.CMD'), str(self.root / 'bad.BAT')):
            with self.subTest(invalid=invalid), patch.dict(os.environ, {'MULTICA_CLI_PATH': invalid}):
                self.calls.clear()
                self.api.list_workspaces(self.root, 'west')
                self.assertEqual([command[0] for command in self.calls], [configured])
                with self.assertRaisesRegex(WorkspaceError, 'absolute executable path'):
                    self.api.list_workspaces(self.root, 'east')
                self.assertEqual([command[0] for command in self.calls], [configured])

    def test_default_cli_login_omits_profile_and_unsets_other_connection_credentials(self):
        self.expected_profile = []
        auth = {'type': 'cli_profile'}
        self.cfg['connections']['west']['auth'] = auth
        self.api.save_config(self.root, self.cfg)
        issue = self.resolve(issue_id='TEST-1', workspace_id=A)
        self.assertNotIn('--profile', self.calls[-1])
        self.cfg['connections']['west']['auth'] = {**auth, 'cli_profile': ''}
        self.api.save_config(self.root, self.cfg)
        command, env = self.api.command_for_bound(self.root, issue)
        self.assertEqual(command, ['multica', '--server-url', L])
        self.assertNotIn('MULTICA_TOKEN', env)
        self.assertNotIn('EVOLIS_TEST_TOKEN', env)
        for invalid in ('bad profile', 'trailing.', None, '../profile'):
            with self.subTest(invalid=invalid), self.assertRaises(WorkspaceError):
                self.cfg['connections']['west']['auth']['cli_profile'] = invalid
                self.api.save_config(self.root, self.cfg)

    def test_config_role_names_match_runtime_contract(self):
        connection = self.cfg['connections']['west']
        for invalid in ('Reviewer', 'review_er', 'review.er', '1reviewer', 'a' * 65, ' reviewer'):
            with self.subTest(invalid=invalid), self.assertRaises(WorkspaceError):
                connection['roles'][A] = {invalid: ROLE}
                self.api.save_config(self.root, self.cfg)
        role = 'reviewer-2' + 'a' * 54
        connection['roles'][A] = {role: ROLE}
        self.api.save_config(self.root, self.cfg)
        issue = self.resolve(issue_id='TEST-1', workspace_id=A)
        from evolis.builtin_development import resolve_role
        snapshot = {'execution_scope': {'issue': issue}, 'decisions': [
            {'kind': 'task_tool_finished', 'tool_name': intake.BIND, 'status': 'ok', 'multica_binding': issue}]}
        self.assertEqual(resolve_role(self.root, snapshot, None, {'role': role})['agent_id'], AGENT)

    def test_routed_bind_cannot_perform_discovery_for_model_redirect(self):
        issue = self.resolve(issue_url=L + '/one/issues/TEST-1')
        snap = {'decisions': [], 'execution_scope': {'tracker': 'multica', 'issue': issue}}
        self.calls.clear()
        for args in ({'issue_url': R + '/one/issues/TEST-1'}, {'issue_id': ISSUE, 'workspace_id': B},
                     {'issue_id': ISSUE, 'connection': 'east'}, {'issue_id': 'SECOND-1'}):
            with self.subTest(args=args), self.assertRaises(WorkspaceError):
                intake.execute(self.root, snap, None, intake.BIND, args)
        with self.assertRaisesRegex(WorkspaceError, 'does not use a Multica tracker'):
            intake.execute(self.root, {**snap, 'execution_scope': {'tracker': 'none'}}, None, intake.BIND,
                           {'issue_id': ISSUE})
        with self.assertRaises(WorkspaceError):
            intake.execute(self.root, {'decisions': []}, None, intake.BIND, {'issue_url': L + '/one/issues/TEST-1'})
        self.assertEqual(self.calls, [])
        bound = intake.execute(self.root, snap, None, intake.BIND, {'issue_id': ISSUE, 'workspace_id': A})
        self.assertEqual(bound['roles'], issue['roles'])
        self.assertEqual(bound['connection_fingerprint'], issue['connection_fingerprint'])

    def test_discovery_projects_whitelisted_fields_and_rejects_wrong_scope(self):
        self.assertEqual(self.api.test_connection(self.root, 'west'), {'ok': True, 'workspace_count': 2})
        self.assertEqual(self.api.list_workspaces(self.root, 'east'), [{'id': A, 'slug': 'one', 'name': 'Workspace'}])
        self.assertEqual(self.api.list_agents(self.root, 'west', A),
                         [{'id': AGENT, 'workspace_id': A, 'name': 'Agent', 'status': 'idle',
                           'online': True, 'platform': 'macos'}])
        with self.assertRaisesRegex(WorkspaceError, 'accessible scope'):
            self.api.list_agents(self.root, 'east', B)
        self.assertEqual(self.calls[-1][-4:], ['workspace', 'list', '--output', 'json'])

    def test_legacy_binding_keeps_its_scope_after_matching_migration(self):
        legacy = self.root / 'evolis' / 'multica.json'
        legacy.write_text(json.dumps({'cli_profile': 'desk.host', 'server_url': L,
                                      'scopes': [{'workspace_id': A, 'project_id': None, 'workspace_slug': 'one'}]}))
        bound = {'workspace_id': A, 'issue_id': ISSUE, 'project_id': None, 'identifier': 'TEST-1'}
        command, env = self.api.command_for_bound(self.root, bound)
        self.assertEqual(command, ['multica', '--profile', 'desk.host', '--server-url', L])
        self.assertIsNotNone(env)
        self.assertEqual(intake.execute(self.root, {'decisions': []}, None, intake.BIND,
                                        {'issue_url': L + '/one/issues/TEST-1'})['issue_id'], ISSUE)
        self.cfg['connections']['west']['auth']['cli_profile'] = 'different'
        self.api.save_config(self.root, self.cfg)
        with self.assertRaisesRegex(WorkspaceError, 'not authorized'):
            self.api.command_for_bound(self.root, bound)

    def test_invalid_config_does_not_replace_valid_file(self):
        original = (self.root / self.api.CONFIG).read_bytes()
        self.cfg['connections']['east']['auth']['token'] = TOKEN
        with self.assertRaises(WorkspaceError) as failure:
            self.api.save_config(self.root, self.cfg)
        self.assertNotIn(TOKEN, str(failure.exception))
        self.assertEqual((self.root / self.api.CONFIG).read_bytes(), original)
        self.assertEqual(self.calls, [])
