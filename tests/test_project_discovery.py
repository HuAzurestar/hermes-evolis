from dataclasses import FrozenInstanceError, asdict
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any
import unittest
from unittest.mock import patch

import evolis.multica_integration as multica_integration
import evolis.project_discovery as discovery
from evolis.workspace import WorkspaceError

WORKSPACE = 'a1111111-1111-1111-1111-111111111111'
OTHER = 'b2222222-2222-2222-2222-222222222222'
AGENT = 'c3333333-3333-3333-3333-333333333333'
ARCHIVED = 'd4444444-4444-4444-4444-444444444444'
RUNTIME = 'e5555555-5555-5555-5555-555555555555'
UNASSIGNED = 'f6666666-6666-6666-6666-666666666666'
SERVER = 'https://multica.example.invalid/deployment'
TOKEN = 'synthetic-selected-credential'
PRIVATE = 'synthetic-private-provider-payload'


class ProjectDiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = {'enabled': True, 'default_connection': 'login', 'connections': {
            'key': {'label': 'Key', 'server_url': SERVER, 'auth': {'type': 'env', 'env_var': 'KEY_TOKEN'},
                    'workspace_policy': 'allowlist', 'allowed_workspace_ids': [WORKSPACE]},
            'login': {'label': 'Login', 'server_url': SERVER + '-other',
                      'auth': {'type': 'cli_profile', 'cli_profile': 'desk'}},
            'another': {'label': 'Another', 'server_url': SERVER,
                        'auth': {'type': 'env', 'env_var': 'OTHER_TOKEN'}},
        }}
        self.save_config()
        self.memberships = [{'id': WORKSPACE, 'slug': 'main', 'name': 'Main', 'auth': PRIVATE},
                            {'id': OTHER, 'slug': 'other', 'name': 'Other'}]
        self.agents: list[dict[str, Any]] = [
            {'id': AGENT, 'workspace_id': WORKSPACE, 'name': 'Helper', 'runtime_id': RUNTIME,
             'status': 'idle', 'instructions': PRIVATE},
            {'id': ARCHIVED, 'workspace_id': WORKSPACE, 'archived_at': 'yesterday'},
        ]
        self.runtimes = [{'id': RUNTIME, 'workspace_id': WORKSPACE, 'display_name': 'Desktop',
                          'status': 'online', 'metadata': {'os': 'darwin', 'hostname': PRIVATE}},
                         {'id': UNASSIGNED, 'workspace_id': WORKSPACE, 'status': 'offline',
                          'device_info': {'platform': 'linux', 'serial': PRIVATE}, 'custom_env': PRIVATE}]
        self.env = patch.dict(os.environ, {
            'KEY_TOKEN': TOKEN, 'OTHER_TOKEN': PRIVATE, 'MULTICA_TOKEN': 'ambient-secret',
            'MULTICA_WORKSPACE_ID': OTHER, 'MULTICA_SERVER_URL': 'https://ambient.example.invalid',
            'MULTICA_DEBUG': '1',
        }, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        cli = patch.object(multica_integration.subprocess, 'run', side_effect=self.cli_response)
        self.cli = cli.start()
        self.addCleanup(cli.stop)

    def save_config(self):
        multica_integration.save_config(self.root, self.config)

    def cli_response(self, argv, *, env, check, capture_output, timeout):
        self.assertTrue(check and capture_output)
        self.assertEqual(timeout, 20)
        self.assertFalse({'KEY_TOKEN', 'OTHER_TOKEN', 'MULTICA_WORKSPACE_ID', 'MULTICA_SERVER_URL',
                          'MULTICA_DEBUG'}.intersection(env))
        self.assertNotIn(TOKEN, repr(argv))
        if argv[:5] == ['multica', '--profile', 'desk', '--server-url', SERVER + '-other']:
            self.assertNotIn('MULTICA_TOKEN', env)
            args = argv[5:]
        else:
            self.assertEqual(argv[:3], ['multica', '--server-url', SERVER])
            self.assertEqual(env.get('MULTICA_TOKEN'), TOKEN)
            args = argv[3:]
        if args == ['workspace', 'list', '--output', 'json']:
            payload = {'workspaces': self.memberships}
        elif args == ['--workspace-id', WORKSPACE, 'agent', 'list', '--output', 'json']:
            payload = self.agents
        else:
            self.assertEqual(args, ['--workspace-id', WORKSPACE, 'runtime', 'list', '--output', 'json'])
            payload = {'runtimes': self.runtimes}
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload).encode(), b'')

    def verbs(self):
        return [call.args[0][-4] for call in self.cli.call_args_list]

    def test_typed_projection_includes_unassigned_hosts_and_does_not_write(self):
        path = self.root / multica_integration.CONFIG
        initial = (path.read_bytes(), path.stat().st_mtime_ns, set(self.root.rglob('*')))
        workspaces = discovery.list_workspaces(self.root, 'key')
        agents = discovery.list_agents(self.root, 'key', WORKSPACE)
        runtimes = discovery.list_runtimes(self.root, 'key', WORKSPACE)
        self.assertEqual(workspaces, (discovery.WorkspaceSummary(WORKSPACE, 'main', 'Main'),))
        self.assertEqual(agents, (discovery.AgentSummary(AGENT, WORKSPACE, 'Helper', RUNTIME, 'idle', None),))
        self.assertEqual(runtimes, (discovery.RuntimeHostSummary(RUNTIME, WORKSPACE, 'Desktop', 'online', 'macos'),
                                    discovery.RuntimeHostSummary(UNASSIGNED, WORKSPACE, UNASSIGNED, 'offline', 'linux')))
        self.assertEqual(self.verbs(), ['workspace', 'workspace', 'agent', 'workspace', 'runtime'])
        serialized = json.dumps([asdict(row) for row in (*workspaces, *agents, *runtimes)])
        for private in (TOKEN, PRIVATE, 'hostname', 'device_info', 'instructions', 'custom_env', SERVER):
            self.assertNotIn(private, serialized)
        with self.assertRaises(FrozenInstanceError):
            setattr(workspaces[0], 'name', 'Other')
        self.assertEqual(initial, (path.read_bytes(), path.stat().st_mtime_ns, set(self.root.rglob('*'))))

    def test_named_login_profile_and_all_memberships(self):
        self.assertEqual([row.id for row in discovery.list_workspaces(self.root, 'login')], [WORKSPACE, OTHER])
        self.assertEqual(self.verbs(), ['workspace'])
        self.memberships = []
        self.assertEqual(discovery.list_workspaces(self.root, 'login'), ())

    def test_denied_malformed_and_revoked_workspace_never_reaches_scoped_list(self):
        for reader in (discovery.list_agents, discovery.list_runtimes):
            for workspace_id in (OTHER, '--help', ''):
                with self.subTest(reader=reader, workspace_id=workspace_id):
                    self.cli.reset_mock()
                    with self.assertRaisesRegex(WorkspaceError, 'scope'):
                        reader(self.root, 'key', workspace_id)
                    self.cli.assert_not_called()
        self.memberships = [self.memberships[1]]
        for reader in (discovery.list_agents, discovery.list_runtimes):
            with self.assertRaisesRegex(WorkspaceError, 'scope'):
                reader(self.root, 'key', WORKSPACE)
        self.assertEqual(self.verbs(), ['workspace', 'workspace'])
        self.assertEqual(discovery.list_workspaces(self.root, 'key'), ())

    def test_bad_connection_and_missing_credentials_fail_without_io(self):
        with self.assertRaisesRegex(WorkspaceError, 'not configured'):
            discovery.list_workspaces(self.root, 'missing')
        with patch.dict(os.environ, {'KEY_TOKEN': ''}):
            with self.assertRaisesRegex(WorkspaceError, 'unavailable'):
                discovery.list_workspaces(self.root, 'key')
        self.config['enabled'] = False
        self.save_config()
        with self.assertRaisesRegex(WorkspaceError, 'disabled'):
            discovery.list_workspaces(self.root, 'key')
        self.cli.assert_not_called()

    def test_foreign_duplicate_and_malformed_records_fail_closed(self):
        for reader, storage in ((discovery.list_agents, 'agents'), (discovery.list_runtimes, 'runtimes')):
            valid = getattr(self, storage)[0]
            for rows in ([valid, {**valid, 'workspace_id': OTHER}], [valid, valid],
                         [{**valid, 'id': PRIVATE}], [None], {'unexpected': []}):
                with self.subTest(storage=storage, rows=rows):
                    setattr(self, storage, rows)
                    with self.assertRaises(multica_integration.MulticaReadFailure) as error:
                        reader(self.root, 'key', WORKSPACE)
                    self.assertEqual(error.exception.facts, {'kind': 'invalid_response'})
                    self.assertNotIn(PRIVATE, str(error.exception))

    def test_unknown_metadata_and_echoed_auth_are_not_exposed(self):
        self.memberships[0]['name'] = TOKEN
        self.agents[0].update(name=TOKEN, status={'value': PRIVATE}, runtime_id=PRIVATE, platform=PRIVATE)
        self.runtimes[0].update(display_name=TOKEN, name='  ', status=PRIVATE, metadata={'os': PRIVATE})
        self.assertEqual(discovery.list_workspaces(self.root, 'key')[0].name, 'main')
        self.assertEqual(discovery.list_agents(self.root, 'key', WORKSPACE)[0],
                         discovery.AgentSummary(AGENT, WORKSPACE, AGENT, None, None, None))
        self.assertEqual(discovery.list_runtimes(self.root, 'key', WORKSPACE)[0],
                         discovery.RuntimeHostSummary(RUNTIME, WORKSPACE, RUNTIME, None, None))

    def test_cli_failures_do_not_include_output_arguments_or_credentials(self):
        for failure, facts in (
            (subprocess.CalledProcessError(7, [TOKEN], output=PRIVATE, stderr=PRIVATE),
             {'kind': 'cli_exit', 'exit_code': 7}),
            (subprocess.TimeoutExpired([TOKEN], 20, output=PRIVATE, stderr=PRIVATE), {'kind': 'timeout'}),
            (None, {'kind': 'invalid_json'}),
        ):
            with self.subTest(facts=facts):
                self.cli.side_effect = failure
                self.cli.return_value = subprocess.CompletedProcess([TOKEN], 0, PRIVATE.encode(), b'')
                with self.assertRaises(multica_integration.MulticaReadFailure) as error:
                    discovery.list_workspaces(self.root, 'key')
                self.assertEqual(error.exception.facts, facts)
                self.assertTrue(error.exception.__suppress_context__)
                self.assertNotIn(TOKEN, str(error.exception))
                self.assertNotIn(PRIVATE, str(error.exception))


if __name__ == '__main__':
    unittest.main()
