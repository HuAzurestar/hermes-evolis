import json
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

from evolis.multica_intake import FLOW, NODE, TOOL
from evolis.run_store import RunStore
import test_guides


class MulticaIntakeTests(unittest.TestCase):
    workspace = 'a1111111-1111-1111-1111-111111111111'
    project = 'b2222222-2222-2222-2222-222222222222'
    issue = 'c3333333-3333-3333-3333-333333333333'

    def setUp(self):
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
        self.policy = root / 'evolis' / 'multica-intake.json'
        self.policy.parent.mkdir(exist_ok=True)
        self.policy.write_text(json.dumps({'workspace_id': self.workspace, 'project_id': self.project,
                                           'issue_id': self.issue, 'repository': 'TestOwner/TestRepo'}),
                               encoding='utf-8')
        self.store = RunStore(root)
        self.calls = []
        self.remote = {'id': self.issue, 'workspace_id': self.workspace, 'project_id': self.project,
                       'identifier': 'TEST-1', 'status': 'backlog', 'description': 'PRIVATE-BODY'}
        original = subprocess.run

        def route(command, *args, **kwargs):
            if command[0] != 'multica':
                return original(command, *args, **kwargs)
            self.calls.append(command)
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(self.remote))

        transport = patch('evolis.multica_intake.subprocess.run', side_effect=route)
        transport.start()
        self.addCleanup(transport.stop)
        self.call = self.host.call

    def create(self):
        return self.call('evolis_run', workflow_name=FLOW)['run_id']

    def invoke(self, **args):
        return self.call('evolis_task_tool', task_name=NODE, tool_name=TOOL, tool_args=args)

    def accept(self, call_id, issue_id):
        return self.call('evolis_checkout', task_name=NODE, action='success',
                         metadata={'call_id': call_id, 'issue_id': issue_id})

    def test_registered_dispatch_and_same_claim_checkout(self):
        rid = self.create()
        self.assertIn('error', self.invoke(issue_id=self.issue))
        self.assertEqual(self.calls, [])
        self.host.checkout(NODE, 'claim')
        self.accept('not-a-call', self.issue)
        self.assertEqual(self.store.read(rid)['task_states'], {NODE: 'R'})
        reply = self.invoke(issue_id=self.issue)
        self.assertEqual(reply['identifier'], 'TEST-1')
        self.assertEqual(self.calls, [['multica', '--workspace-id', self.workspace, 'issue', 'get',
                                       self.issue, '--output', 'json']])
        self.accept(reply['call_id'], self.project)
        self.assertEqual(self.store.read(rid)['task_states'], {NODE: 'R'})
        self.accept(reply['call_id'], self.issue)
        snapshot = self.store.read(rid)
        self.assertEqual(snapshot['task_states'], {NODE: 'S'})
        self.assertNotIn('PRIVATE-BODY', json.dumps(snapshot))
        self.assertEqual(len(self.calls), 1)

    def test_reject_wrong_issue_and_origin_before_multica(self):
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        self.assertIn('error', self.invoke(issue_id=self.project))
        self.assertIn('error', self.invoke(issue_id=self.issue, workspace_id=self.workspace))
        subprocess.run(['git', '-C', self.source, 'remote', 'set-url', 'origin',
                        'https://github.com/TestOwner/Other'], check=True)
        reply = self.invoke(issue_id=self.issue)
        self.assertIn('error', reply)
        self.assertEqual(self.calls, [])
        self.accept(reply['call_id'], self.issue)
        self.assertEqual(self.store.read(rid)['task_states'], {NODE: 'R'})

    def test_reject_origin_rewrite_before_multica(self):
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        git = ['git', '-C', self.source]
        authorized = 'https://github.com/TestOwner/TestRepo.git'
        unrelated = 'https://git.example.invalid/OtherOwner/TestRepo.git'
        subprocess.run([*git, 'config', '--local', f'url.{unrelated}.insteadOf', authorized], check=True)
        for args, expected in [(('config', '--get-all', 'remote.origin.url'), authorized),
                               (('remote', 'get-url', '--all', 'origin'), unrelated)]:
            self.assertEqual(subprocess.check_output([*git, *args], encoding='utf-8').splitlines(), [expected])
        reply = self.invoke(issue_id=self.issue)
        self.assertIn('error', reply)
        self.assertEqual(self.calls, [])
        self.accept(reply['call_id'], self.issue)
        snapshot = self.store.read(rid)
        self.assertEqual(snapshot['task_states'], {NODE: 'R'})
        result = next(d for d in snapshot['decisions'] if d.get('kind') == 'task_tool_finished')
        self.assertEqual((result['call_id'], result['status']), (reply['call_id'], 'error'))

    def test_wrong_workspace_or_project_from_platform_cannot_checkout(self):
        rid = self.create()
        self.host.checkout(NODE, 'claim')
        for field, expected in [('workspace_id', self.workspace), ('project_id', self.project)]:
            with self.subTest(field=field):
                self.remote[field] = self.issue
                reply = self.invoke(issue_id=self.issue)
                self.assertIn('error', reply)
                self.accept(reply['call_id'], self.issue)
                self.assertEqual(self.store.read(rid)['task_states'], {NODE: 'R'})
                self.remote[field] = expected
        self.assertEqual(len(self.calls), 2)

    def test_intake_tool_cannot_be_added_to_unrelated_workflow(self):
        flow = self.host.root / 'workflow' / 'demo.yaml'
        flow.write_text(flow.read_text().replace('uses: a', 'uses: multica-intake'), encoding='utf-8')
        result = self.call('evolis_run', workflow_name='demo')
        self.assertIn(TOOL, result['error'])
        self.assertEqual(self.call('evolis_list', instance='workflow_run')['runs'], [])
        self.assertEqual(self.calls, [])
