import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

from evolis.multica_intake import BINDING_FIELDS, read_issue, resolve_issue
from evolis.multica_integration import MulticaReadFailure, save_config
from evolis.query import Queries
from evolis.run_store import RunStore
from evolis.workspace import WorkspaceError
import test_guides

FLOW, NODE = 'evolis-multica-intake', 'intake'
BIND, READ = 'evolis_multica_issue_bind', 'evolis_multica_issue_read'


class MulticaIntakeTests(unittest.TestCase):
    workspace = 'a1111111-1111-1111-1111-111111111111'
    project = 'b2222222-2222-2222-2222-222222222222'
    issue = 'c3333333-3333-3333-3333-333333333333'
    other = 'd4444444-4444-4444-4444-444444444444'

    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('MULTICA_CLI_PATH', None)
        self.host = test_guides.GuideTests()
        self.addCleanup(self.host.doCleanups)
        self.host.setUp()
        root = self.host.root
        fixture = Path(__file__).resolve().parents[1] / 'examples' / 'multica-intake'
        for directory in ('workflow', 'task'):
            for file in (fixture / directory).iterdir():
                shutil.copyfile(file, root / directory / file.name)
        self.source = root.parent / 'source'
        subprocess.run(['git', '-C', self.source, 'remote', 'add', 'origin',
                        'https://github.com/TestOwner/TestRepo.git'], check=True)
        self.policy = root / 'evolis' / 'multica.json'
        self.policy.parent.mkdir(exist_ok=True)
        self.scope = {'workspace_id': self.workspace, 'project_id': self.project,
                      'repository': 'TestOwner/TestRepo'}
        self.configure()
        self.store = RunStore(root)
        self.calls = []
        self.remote: dict[str, str | None] = {'workspace_id': self.workspace, 'project_id': self.project,
                       'identifier': 'TEST-1', 'status': 'backlog', 'description': 'PRIVATE-BODY'}
        self.before_response = None
        original = subprocess.run

        def route(command, *args, **kwargs):
            if 'issue' not in command or 'get' not in command:
                return original(command, *args, **kwargs)
            self.calls.append(command)
            selector = command[-3]
            response = {'id': self.issue if selector == self.remote['identifier'] else selector, **self.remote}
            if callback := self.before_response:
                self.before_response = None
                callback()
            payload = json.dumps(response)
            return subprocess.CompletedProcess(command, 0, stdout=payload if 'encoding' in kwargs else payload.encode())

        transport = patch('evolis.multica_intake.subprocess.run', side_effect=route)
        transport.start()
        self.addCleanup(transport.stop)
        self.call = self.host.call

    def configure(self, *, scopes=None, **settings):
        self.policy.write_text(json.dumps({'scopes': scopes if scopes is not None else [self.scope], **settings}),
                               encoding='utf-8')

    def create(self, flow=FLOW):
        result = self.call('evolis_run', workflow_name=flow)
        self.assertIn('run_id', result, result)
        return result['run_id']

    def bind(self, issue=None, *, node=NODE, **extra):
        args = {'workspace_id': self.workspace, 'issue_id': issue or self.issue, **extra}
        return self.call('evolis_task_tool', task_name=node, tool_name=BIND, tool_args=args)

    def bind_by_issue_id(self, issue_id):
        return self.call('evolis_task_tool', task_name=NODE, tool_name=BIND, tool_args={'issue_id': issue_id})

    def test_full_link_does_not_drop_the_workspace_slug(self):
        server = 'https://multica.example.invalid/multica'
        self.configure(scopes=[{**self.scope, 'workspace_slug': 'polaris'}], server_url=server)
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        url = {'issue_url': f'{server}/test/issues/{self.issue}'}
        rejected = self.call('evolis_task_tool', task_name=NODE, tool_name=BIND, tool_args=url)
        self.assertIn('slug test is not uniquely authorized', rejected['error'])
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.bound(rid))
        self.configure(scopes=[{**self.scope, 'workspace_slug': 'test'}], server_url=server)
        accepted = self.call('evolis_task_tool', task_name=NODE, tool_name=BIND, tool_args=url)
        self.assertEqual(accepted.get('workspace_id'), self.workspace, accepted)

    def test_cli_failure_keeps_only_safe_diagnostics_on_the_original_call(self):
        rid = self.create()
        self.assertTrue(self.host.checkout(NODE, 'claim')['accepted'])
        prior = self.store.read(rid)
        private = 'never-retain-test-credential-or-provider-output'
        launch_error = OSError(9, private)
        setattr(launch_error, 'winerror', 6)
        for exc, expected in (
            (launch_error, {'kind': 'spawn_error', 'errno': 9, 'winerror': 6}),
            (subprocess.CalledProcessError(7, [private], output=private, stderr=private),
             {'kind': 'cli_exit', 'exit_code': 7}),
            (subprocess.TimeoutExpired([private], 20, output=private, stderr=private),
             {'kind': 'timeout'}),
            (UnicodeDecodeError('utf-8', private.encode(), 0, 1, private),
             {'kind': 'output_encoding'}),
            (json.JSONDecodeError(private, private, 0), {'kind': 'invalid_json'}),
        ):
            with self.subTest(kind=expected['kind']):
                original_run = subprocess.run

                def invoke(command, *args, **kwargs):
                    if command[-4:-2] == ['get', self.issue]:
                        self.calls.append(command)
                        if isinstance(exc, json.JSONDecodeError):
                            raw = private if 'encoding' in kwargs else private.encode()
                            return subprocess.CompletedProcess(command, 0, stdout=raw)
                        if isinstance(exc, UnicodeDecodeError) and 'encoding' not in kwargs:
                            return subprocess.CompletedProcess(command, 0, stdout=b'\xff')
                        raise exc
                    return original_run(command, *args, **kwargs)

                with patch('evolis.multica_intake.subprocess.run', side_effect=invoke):
                    reply = self.bind()
                current = self.store.read(rid)
                operation = self.call('evolis_list', instance='workflow_run', operation_id=reply['call_id'])
                self.assertEqual(reply.get('multica_failure'), expected, reply)
                self.assertEqual(operation['receipt'].get('multica_failure'), expected, operation)
                self.assertEqual(current['revision'], prior['revision'] + 2)
                self.assertEqual(current['task_states'], prior['task_states'])
                self.assertIsNone(self.bound(rid))
                self.assertNotIn(private, json.dumps([reply, operation, current]))
                prior = current
        self.assertEqual(len(self.calls), 7)  # The transport timeout gets two additional attempts.
        result = self.bind()
        self.assertEqual(result.get('issue_id'), self.issue, result)
        self.assertEqual(len(self.calls), 8)

    def identifier_inputs(self):
        identifier = self.remote['identifier']
        assert isinstance(identifier, str)
        return 'https://multica.example.invalid/multica', identifier

    def bind_url(self, server, slug, selector):
        return self.call('evolis_task_tool', task_name=NODE, tool_name=BIND,
                         tool_args={'issue_url': f'{server}/{slug}/issues/{selector}'})

    def test_identifier_and_uuid_bind_the_same_issue_on_the_same_claim(self):
        server, number = self.identifier_inputs()
        self.configure(scopes=[{**self.scope, 'workspace_slug': 'test'}], server_url=server)
        rid = self.create()
        self.assertTrue(self.host.checkout(NODE, 'claim')['accepted'])
        for args in ({'issue_url': f'{server}/test/issues/{number}'},
                     {'issue_id': number}, {'workspace_id': self.workspace, 'issue_id': number}):
            result = self.call('evolis_task_tool', task_name=NODE, tool_name=BIND, tool_args=args)
            self.assertEqual(result.get('issue_id'), self.issue, result)
        calls_after_number = len(self.calls)
        self.assertGreater(calls_after_number, 0)
        self.assertTrue(all(cmd[-7:] == ['--workspace-id', self.workspace, 'issue', 'get', number,
                                         '--output', 'json'] for cmd in self.calls))
        again = self.bind_url(server, 'test', self.issue)
        self.assertTrue(again.get('already_bound'), again)
        self.assertEqual(len(self.calls), calls_after_number)
        self.assertEqual(self.binding_value(rid, 'issue_id'), self.issue)
        read = self.read()
        self.assertEqual(self.calls[-1][-3], self.issue)
        self.assertTrue(self.accept(read['call_id'], self.issue)['accepted'])
        self.assertEqual(self.store.read(rid)['task_states'][NODE], 'S')

    def test_number_requires_an_explicit_workspace_when_ambiguous(self):
        server, number = self.identifier_inputs()
        self.configure(scopes=[{**self.scope, 'workspace_slug': 'test'},
                               {**self.scope, 'workspace_slug': 'other', 'workspace_id': self.other}],
                       server_url=server)
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        self.assertIn('Multiple Multica workspaces', self.bind_by_issue_id(number)['error'])
        self.assertIn('slug unknown is not uniquely authorized', self.bind_url(server, 'unknown', number)['error'])
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.bound(rid))
        self.assertIn('identity', self.bind_url(server, 'other', number)['error'])  # Provider returned test instead.
        self.assertEqual([cmd[-6] for cmd in self.calls], [self.other])
        self.assertIsNone(self.bound(rid))
        resolved = self.bind_url(server, 'test', number)
        self.assertEqual(resolved.get('issue_id'), self.issue, resolved)
        self.assertEqual([cmd[-6] for cmd in self.calls], [self.other, self.workspace])

    def test_number_rejects_mismatched_provider_identity_and_never_rebinds(self):
        server, number = self.identifier_inputs()
        self.configure(scopes=[{**self.scope, 'workspace_slug': 'test'}], server_url=server)
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        self.remote['id'] = self.issue
        self.assertIn('identity', self.bind_url(server, 'test', 'TEST-2')['error'])
        self.remote['id'] = 'not-a-uuid'
        self.assertIn('identity', self.bind_url(server, 'test', number)['error'])
        self.remote.update(id=self.issue, project_id=self.other)
        self.assertIn('project is outside', self.bind_url(server, 'test', number)['error'])
        self.assertIsNone(self.bound(rid))
        self.remote['project_id'] = self.project
        first = self.bind_url(server, 'test', number)
        self.assertEqual(first.get('issue_id'), self.issue, first)
        self.remote['id'] = self.other
        self.assertIn('already bound to a different', self.bind_url(server, 'test', number)['error'])
        self.assertEqual(self.binding_value(rid, 'issue_id'), self.issue)

    def test_number_rejects_untrusted_urls_and_malformed_inputs_before_cli(self):
        server, number = self.identifier_inputs()
        self.configure(scopes=[{**self.scope, 'workspace_slug': 'test'}], server_url=server)
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        for args in ({'issue_url': f'https://other.example.invalid/multica/test/issues/{number}'},
                     {'issue_url': f'{server}/test/issues/{number}?q=1'},
                     {'issue_url': f'{server}/test/issues/%54EST-1'},
                     {'issue_id': '--help'}, {'issue_id': number.lower()},
                     {'issue_id': number, 'workspace_id': 'test'}):
            with self.subTest(args=args):
                result = self.call('evolis_task_tool', task_name=NODE, tool_name=BIND, tool_args=args)
                self.assertIn('error', result)
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.bound(rid))

    def read(self, *, node=NODE, **args):
        return self.call('evolis_task_tool', task_name=node, tool_name=READ, tool_args=args)

    def accept(self, call_id, issue_id, *, node=NODE):
        return self.call('evolis_checkout', task_name=node, action='success',
                         metadata={'call_id': call_id, 'issue_id': issue_id})

    def bound(self, rid):
        return Queries(self.host.root).run_show(rid).get('multica_issue')

    def binding_value(self, rid, key):
        value = self.bound(rid)
        if value is None:
            self.fail(f'Expected a committed binding for {rid}')
        return value[key]

    def test_start_without_multica_and_bind_only_after_claim(self):
        self.policy.unlink()
        rid = self.create()
        self.assertIsNone(self.bound(rid))
        self.assertNotIn('workspace', self.store.read(rid))
        self.assertIn('error', self.bind())
        self.host.checkout(NODE, 'claim')
        self.assertIn('No Multica issue', self.read()['error'])
        self.assertIn('multica.json', self.bind()['error'])
        self.assertEqual(self.calls, [])
        self.configure()
        reply = self.bind()
        self.assertEqual(reply['issue_id'], self.issue)
        self.assertEqual(self.binding_value(rid, 'issue_id'), self.issue)
        self.assertEqual(self.store.read(rid)['task_states'][NODE], 'R')
        self.assertFalse(self.accept(reply['call_id'], self.other)['accepted'])
        self.assertTrue(self.accept(reply['call_id'], self.issue)['accepted'])
        snapshot = self.store.read(rid)
        self.assertEqual(snapshot['task_states'], {NODE: 'S'})
        self.assertNotIn('PRIVATE-BODY', json.dumps(snapshot))

    def test_issue_id_only_resolves_one_workspace_even_with_multiple_project_scopes(self):
        self.configure(scopes=[self.scope, {**self.scope, 'project_id': None}])
        self.remote['project_id'] = None
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        result = self.bind_by_issue_id(self.issue)
        self.assertEqual(result.get('workspace_id'), self.workspace, result)
        self.assertEqual(result['issue_id'], self.issue)
        self.assertEqual(self.calls, [['multica', '--workspace-id', self.workspace,
                                       'issue', 'get', self.issue, '--output', 'json']])
        self.assertEqual(self.binding_value(rid, 'workspace_id'), self.workspace)
        self.assertIsNone(self.binding_value(rid, 'project_id'))
        self.assertTrue(self.accept(result['call_id'], self.issue)['accepted'])

    def test_duplicate_issue_id_requires_workspace_confirmation_before_cli(self):
        self.configure(scopes=[{**self.scope, 'workspace_id': self.other}, self.scope])
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        reply = self.bind_by_issue_id(self.issue)
        self.assertIn('Multiple Multica workspaces', reply['error'])
        self.assertIn('Ask the user to choose the target workspace', reply['error'])
        self.assertIn('full issue link', reply['error'])
        self.assertIn(f'Configured workspace IDs: {self.workspace}, {self.other}', reply['error'])
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.bound(rid))
        self.assertEqual(self.store.read(rid)['task_states'][NODE], 'R')
        self.assertFalse(self.accept(reply['call_id'], self.issue)['accepted'])

        # The same issue UUID is readable in either workspace when the caller
        # explicitly selects it. The saved pair distinguishes the two Runs.
        explicit = self.bind()
        self.assertTrue(self.accept(explicit['call_id'], self.issue)['accepted'])
        self.host.session = 'other-workspace'
        second_run = self.create()
        self.host.checkout(NODE, 'claim')
        self.remote['workspace_id'] = self.other
        second = self.bind(workspace_id=self.other)
        self.assertEqual(second['issue_id'], self.issue)
        self.assertEqual(self.binding_value(rid, 'workspace_id'), self.workspace)
        self.assertEqual(self.binding_value(second_run, 'workspace_id'), self.other)
        self.assertEqual([cmd[2] for cmd in self.calls], [self.workspace, self.other])
        self.assertFalse(self.accept(explicit['call_id'], self.issue)['accepted'])
        self.assertTrue(self.accept(second['call_id'], self.issue)['accepted'])

    def test_issue_id_only_reuses_existing_binding_without_looking_up_new_scope(self):
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        initial = self.bind()
        self.configure(scopes=[self.scope, {**self.scope, 'workspace_id': self.other}])
        retry = self.bind_by_issue_id(self.issue)
        self.assertTrue(retry.get('already_bound'), retry)
        self.assertEqual(retry['workspace_id'], self.workspace)
        self.assertIn('different Multica issue', self.bind_by_issue_id(self.other)['error'])
        self.assertIn('different Multica issue', self.bind(workspace_id=self.other)['error'])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual([d['call_id'] for d in self.store.read(rid)['decisions']
                          if 'multica_binding' in d], [initial['call_id']])

    def test_multiple_active_runs_and_workflows_do_not_share_binding_or_receipt(self):
        a = self.create()
        self.host.checkout(NODE, 'claim')
        ar = self.bind()
        flow = self.host.root / 'workflow' / 'demo.yaml'
        flow.write_text(flow.read_text().replace('uses: a', 'uses: multica-intake'), encoding='utf-8')
        self.host.session = 'research'
        b = self.create('demo')
        self.host.checkout('A', 'claim')
        br = self.bind(self.other, node='A')
        self.assertEqual(br['issue_id'], self.other)
        self.assertFalse(self.accept(ar['call_id'], self.other, node='A')['accepted'])
        self.assertTrue(self.accept(br['call_id'], self.other, node='A')['accepted'])
        self.host.session = 'second-dev'
        c = self.create()
        self.host.checkout(NODE, 'claim')
        third = 'e5555555-5555-5555-5555-555555555555'
        self.assertEqual(self.bind(third)['issue_id'], third)
        self.host.session = 'main'
        self.assertEqual(self.call('evolis_run', run_id=a)['multica_issue']['issue_id'], self.issue)
        self.assertEqual(self.read()['issue_id'], self.issue)
        self.assertEqual([self.binding_value(rid, 'issue_id') for rid in (a, b, c)], [self.issue, self.other, third])

    def test_same_bind_is_idempotent_and_retargeting_is_rejected(self):
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        first = self.bind()
        self.assertTrue(self.bind()['already_bound'])
        self.assertIn('different Multica issue', self.bind(self.other)['error'])
        self.assertIn('overrides', self.read(issue_id=self.other)['error'])
        self.assertEqual(len(self.calls), 1)
        self.configure(scopes=[{**self.scope, 'project_id': None}])
        self.assertIn('bound project is outside', self.read()['error'])
        self.assertEqual(len(self.calls), 1)
        snapshot = self.store.read(rid)
        self.assertEqual([d['call_id'] for d in snapshot['decisions'] if 'multica_binding' in d], [first['call_id']])
        self.assertEqual(self.binding_value(rid, 'issue_id'), self.issue)

    def test_scope_and_transport_are_operator_owned(self):
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        self.assertIn('outside', self.bind(workspace_id=self.other)['error'])
        self.assertIn('error', self.bind(cli_path='tool.exe'))
        self.assertEqual(self.calls, [])
        for key in ('workspace_id', 'project_id', 'id'):
            prior = self.remote.get(key)
            self.remote[key] = self.other
            with self.subTest(key=key):
                response = self.bind()
                self.assertIn('error', response)
                self.assertFalse(self.accept(response['call_id'], self.issue)['accepted'])
                self.assertIsNone(self.bound(rid))
            if prior is None:
                self.remote.pop(key)
            else:
                self.remote[key] = prior
        self.remote['project_id'] = None
        self.assertIn('outside', self.bind()['error'])
        cli = str(self.host.root / 'installed Multica' / 'multica.exe')
        self.configure(scopes=[{**self.scope, 'project_id': None}], cli_path=cli, cli_profile='desktop-host.example.net')
        self.assertIsNone(self.bind()['project_id'])
        self.assertEqual(self.calls[-1], [cli, '--profile', 'desktop-host.example.net', '--workspace-id',
                                          self.workspace, 'issue', 'get', self.issue, '--output', 'json'])

    def test_git_workflow_rejects_origin_redirect_before_multica(self):
        flow = self.host.root / 'workflow' / FLOW
        flow = flow.with_suffix('.yaml')
        flow.write_text(flow.read_text().replace('tasks:', 'workspace: git\ntasks:'), encoding='utf-8')
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        git = ['git', '-C', self.source]
        original = 'https://github.com/TestOwner/TestRepo.git'
        redirected = 'https://git.example.invalid/OtherOwner/TestRepo.git'
        setting = f'url.{redirected}.insteadOf'
        subprocess.run([*git, 'config', '--local', setting, original], check=True)
        self.assertEqual(subprocess.check_output([*git, 'remote', 'get-url', 'origin'], text=True).strip(), redirected)
        reply = self.bind()
        self.assertIn('Bound Git origin', reply['error'])
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.bound(rid))
        subprocess.run([*git, 'config', '--local', '--unset-all', setting], check=True)
        self.assertEqual(self.bind()['repository'], 'TestOwner/TestRepo')
        self.assertEqual(self.binding_value(rid, 'repository'), 'TestOwner/TestRepo')

    def test_inflight_first_bind_cannot_overwrite_winning_bind(self):
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        winner = []
        self.before_response = lambda: winner.append(self.bind(self.other))
        losing = self.bind()
        self.assertIn('different Multica issue', losing['error'])
        self.assertEqual(self.binding_value(rid, 'issue_id'), self.other)
        self.assertFalse(self.accept(losing['call_id'], self.other)['accepted'])
        self.assertTrue(self.accept(winner[0]['call_id'], self.other)['accepted'])

    def test_stopped_inflight_bind_leaves_no_binding(self):
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        self.before_response = lambda: self.store.set_execution(rid, allowed=False)
        reply = self.bind()
        self.assertIn('error', reply)
        self.assertTrue(reply['late_after_stop'])
        self.assertIsNone(self.bound(rid))
        fact = self.store.operation_receipt(self.store.read(rid), reply['call_id'])['receipt']
        self.assertEqual(fact['status'], 'error')
        self.store.set_execution(rid, allowed=True)
        self.assertEqual(self.bind(self.other)['issue_id'], self.other)

    def test_task_without_declared_capability_is_unaffected(self):
        self.policy.unlink()
        rid = self.create('demo')
        self.host.checkout('A', 'claim')
        self.assertIn('not authorized', self.bind(node='A')['error'])
        actual = self.call('evolis_task_tool', task_name='A', tool_name='evolis_git_status', tool_args={})
        self.assertEqual(actual['status'], '')
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.bound(rid))

    def test_explicit_untracked_scope_refuses_legacy_bind_before_cli(self):
        from evolis.multica_intake import execute

        with self.assertRaisesRegex(WorkspaceError, 'does not use a Multica tracker'):
            execute(self.host.root, {'decisions': [], 'execution_scope': {'tracker': 'none'}}, None, BIND,
                    {'workspace_id': self.workspace, 'issue_id': self.issue})
        self.assertEqual(self.calls, [])


class NamedRouteFactsTests(unittest.TestCase):
    workspace, foreign, project, issue, parent, ancestor = (str(UUID(int=n)) for n in range(1, 7))
    server = 'https://multica.example/team'
    target = {'issue_url': f'{server}/authorized/issues/TEST-1'}
    text = 'PRIVATE test prose about Org/Unregistered'

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        save_config(self.root, {'enabled': True, 'default_connection': 'other', 'connections': {
            'named': {'label': 'Named', 'server_url': self.server, 'auth': {'type': 'cli_profile', 'cli_profile': 'named'},
                      'workspace_policy': 'allowlist', 'allowed_workspace_ids': [self.workspace],
                      'defaults': {self.workspace: {'project_id': self.project, 'repository': 'Org/Default'}}},
            'other': {'label': 'Other', 'server_url': 'https://other.example', 'auth': {'type': 'cli_profile'}},
        }})
        self.rows = {'TEST-1': self.row(self.issue, 'TEST-1', self.project, parent_issue_id=self.parent,
                                      title='Evolis | Test', description=self.text,
                                      labels=[{'name': 'feature', 'private': self.text}, 'urgent', 'urgent', 7],
                                      private=self.text)}
        self.resources = []
        self.failures = {}
        self.calls = []
        for fixture in (patch.dict(os.environ, {}, clear=True),
                        patch('evolis.multica_integration.subprocess.run', side_effect=self.cli)):
            fixture.start()
            self.addCleanup(fixture.stop)

    def row(self, issue_id, identifier, project_id=None, **fields):
        return {'workspace_id': self.workspace, 'id': issue_id, 'identifier': identifier,
                'project_id': project_id, 'status': 'todo', **fields}

    def resource(self, url, kind='github_repo'):
        return {'workspace_id': self.workspace, 'project_id': self.project, 'resource_type': kind,
                'resource_ref': {'url': url, 'ref': 'main'}, 'label': self.text}

    def cli(self, command, **kwargs):
        self.assertEqual(command[:5], ['multica', '--profile', 'named', '--server-url', self.server])
        self.assertEqual(command[-2:], ['--output', 'json'])
        args = command[5:-2]
        if args == ['workspace', 'list']:
            self.calls.append(tuple(args))
            data = [{'id': self.workspace, 'slug': 'authorized'}, {'id': self.foreign, 'slug': 'foreign'}]
        else:
            self.assertEqual(args[:2], ['--workspace-id', self.workspace])
            args = args[2:]
            self.calls.append(tuple(args))
            if code := self.failures.get(tuple(args)):
                raise subprocess.CalledProcessError(code, command, stderr=self.text)
            if len(args) == 3 and args[:2] == ['issue', 'get']:
                data = self.rows[args[2]]
            else:
                self.assertEqual(args, ['project', 'resource', 'list', self.project])
                data = self.resources
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(data).encode())

    def facts(self):
        return resolve_issue(self.root, self.target, include_routing=True)

    def test_attached_resources_are_scoped_and_projected_without_fetching_urls(self):
        self.resources = [self.resource(url) for url in (
            'https://github.com/Org/Repo.git', 'https://github.com/org/repo', 'https://github.com/Org/Second',
            'https://github.com/Org/Repo/tree/main', 'https://github.com/Org/Repo?query=1',
            'https://user@github.com/Org/Repo', 'https://github.com.evil.example/Org/Repo',
            'https://github.com/Org/%52epo', 'https://github.com/Org/..',
        )] + [self.resource('https://github.com/Org/WrongType', 'link')]
        baseline = resolve_issue(self.root, self.target)
        usual_calls = [('workspace', 'list'), ('issue', 'get', 'TEST-1')]
        self.assertEqual(self.calls, usual_calls)
        self.calls.clear()
        self.assertEqual(self.facts(), {**baseline, 'routing_project_id': self.project,
                                       'project_repos': ('Org/Repo', 'Org/Second'), 'routing_title': 'Evolis | Test',
                                       'routing_description': self.text, 'routing_labels': ('feature', 'urgent')})
        self.assertEqual(baseline['repository'], 'Org/Default')
        self.assertEqual(self.calls, [*usual_calls, ('project', 'resource', 'list', self.project)])

    def test_parent_project_is_routing_only_and_child_prose_is_used(self):
        self.rows['TEST-1']['project_id'] = None
        self.rows[self.parent] = self.row(self.parent, 'TEST-2', parent_issue_id=self.ancestor)
        self.rows[self.ancestor] = self.row(self.ancestor, 'TEST-3', self.project, title='Ancestor',
                                            description='Ancestor repo', labels=['ancestor'])
        self.resources = {'resources': [self.resource('https://github.com/Org/Repo')]}
        facts = self.facts()
        self.assertIsNone(facts['project_id'])
        self.assertEqual(facts['issue_id'], self.issue)
        self.assertEqual(facts['routing_project_id'], self.project)
        self.assertEqual(facts['project_repos'], ('Org/Repo',))
        self.assertEqual((facts['routing_title'], facts['routing_description'], facts['routing_labels']),
                         ('Evolis | Test', self.text, ('feature', 'urgent')))
        self.assertNotIn('repository', facts)  # Project-scoped defaults still inspect the actual project.
        self.assertEqual(self.calls[2:], [('issue', 'get', self.parent), ('issue', 'get', self.ancestor),
                                          ('project', 'resource', 'list', self.project)])

        self.calls.clear()
        self.rows[self.issue] = self.rows['TEST-1']
        bound = {k: facts[k] for k in BINDING_FIELDS if k in facts}
        resolved = resolve_issue(self.root, {'issue_id': self.issue}, bound=bound, include_routing=True)
        self.assertEqual(resolved, {**bound, 'issue_status': 'todo'})
        self.assertEqual(self.calls, [('workspace', 'list'), ('issue', 'get', self.issue)])
        self.calls.clear()
        read = read_issue(self.root, self.target['issue_url'])
        self.assertTrue(read['untrusted'])
        self.assertFalse((facts.keys() - resolved.keys()) & read.keys())
        self.assertEqual(self.calls, [('workspace', 'list'), ('issue', 'get', 'TEST-1')])

    def test_missing_parent_is_not_a_route_but_other_cli_failures_propagate(self):
        self.rows['TEST-1']['project_id'] = None
        call = ('issue', 'get', self.parent)
        self.failures[call] = 4
        result = self.facts()
        self.assertIsNone(result['routing_project_id'])
        self.assertEqual(result['project_repos'], ())
        self.failures[call] = 7
        with self.assertRaises(MulticaReadFailure) as error:
            self.facts()
        self.assertEqual(error.exception.facts, {'kind': 'cli_exit', 'exit_code': 7})
        self.assertNotIn(self.text, str(error.exception))

    def test_parent_cycle_bad_selector_and_cross_workspace_response_are_rejected(self):
        self.rows['TEST-1']['project_id'] = None
        self.rows[self.parent] = self.row(self.parent, 'TEST-2', parent_issue_id=self.issue)
        with self.assertRaises(MulticaReadFailure):
            self.facts()
        self.assertEqual(self.calls[-1], ('issue', 'get', self.parent))
        self.rows['TEST-1']['parent_issue_id'] = '--help'
        with self.assertRaises(MulticaReadFailure):
            self.facts()
        self.assertEqual(self.calls[-1], ('issue', 'get', 'TEST-1'))
        self.rows['TEST-1']['parent_issue_id'] = self.parent
        self.rows[self.parent]['workspace_id'] = self.foreign
        with self.assertRaisesRegex(WorkspaceError, 'requested issue identity'):
            self.facts()

    def test_parent_lookup_is_bounded(self):
        self.rows['TEST-1']['project_id'] = None
        self.rows['TEST-1']['parent_issue_id'] = str(UUID(int=100))
        for n in range(100, 117):
            parent = str(UUID(int=n))
            self.rows[parent] = self.row(parent, f'TEST-{n}', parent_issue_id=str(UUID(int=n + 1)))
        with self.assertRaises(MulticaReadFailure) as error:
            self.facts()
        self.assertEqual(error.exception.facts, {'kind': 'invalid_response'})
        self.assertEqual(self.calls[2:], [('issue', 'get', str(UUID(int=n))) for n in range(100, 116)])

    def test_resource_response_cannot_change_workspace_or_project(self):
        good = self.resource('https://github.com/Org/Repo')
        for response in ({'wrong': []}, [dict(good, workspace_id=self.foreign)], [dict(good, project_id=self.foreign)]):
            with self.subTest(response=response), self.assertRaises(MulticaReadFailure) as error:
                self.resources = response
                self.facts()
            self.assertEqual(error.exception.facts, {'kind': 'invalid_response'})
            self.assertNotIn(self.text, str(error.exception))

    def test_resource_cli_failure_is_not_silently_treated_as_empty(self):
        self.failures[('project', 'resource', 'list', self.project)] = 7
        with self.assertRaises(MulticaReadFailure) as error:
            self.facts()
        self.assertEqual(error.exception.facts, {'kind': 'cli_exit', 'exit_code': 7})
        self.assertNotIn(self.text, str(error.exception))

    def test_oversized_prose_is_not_projected_as_partial_routing_evidence(self):
        self.rows['TEST-1'].update(title='Evolis | ' + 'x' * 1000, description='Org/One ' + 'x' * 24000 + ' Org/Two')
        result = resolve_issue(self.root, self.target, include_routing=True, include_project_resources=False)
        fields = ('routing_project_id', 'project_repos', 'routing_title', 'routing_description')
        self.assertEqual(tuple(result[key] for key in fields), (self.project, (), '', ''))
        self.assertEqual(self.calls, [('workspace', 'list'), ('issue', 'get', 'TEST-1')])
