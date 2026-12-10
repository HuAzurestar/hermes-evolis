from datetime import datetime
from legacy_block_fixture import seed_historical
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast
import unittest
from legacy_block_fixture import legacy_block
from unittest.mock import patch

import evolis._plugin as plugin
from evolis.checkout import Checkout
from evolis.query import Queries
from evolis.run_store import RunConflictError
from evolis.session_binding import Caller, ControlDenied, SessionBinding
from evolis.workflow import CapabilityRegistry
from test_guides import Host


class SessionEndTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / 'workflow').mkdir()
        (self.root / 'task').mkdir()
        (self.root / 'workflow/demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\ntasks:\n  - {id: a, uses: a, rely: []}\n', encoding='utf-8')
        (self.root / 'task/a.yaml').write_text(
            'title: First\nguide: A guide\ntools: []\nacceptance: []\n', encoding='utf-8')
        self.service = SessionBinding(self.root)
        self.store = self.service.store
        self.queries = Queries(self.root)
        self.main = Caller('main', 'original-route')
        self.other = Caller('other', 'new-route')
        self.registry = CapabilityRegistry({}, {})
        self.checkout = Checkout(self.service, {})
        self.run_id = self.service.run(self.main, {'workflow_name': 'demo'}, self.registry)['run_id']

    def block(self):
        self.checkout.submit(self.main, 'a', 'claim')
        self.assertTrue(legacy_block(self.store, self.run_id, 'a', 'blocked', {'reason': 'Need human input'})['accepted'])

    def state(self, expected, text):
        item, = self.queries.run_list()['runs']
        run = self.queries.run_show(self.run_id)
        self.assertEqual((item['control_state'], item['display_status']), (expected, text))
        self.assertEqual((run['control_state'], run['display_status']), (expected, text))
        return run

    def test_host_finalization_preserves_blocker_and_evidence_until_reconnect(self):
        self.block()
        self.state('active', '等待输入')
        before = self.store.read(self.run_id)
        host = Host()
        ambient = SimpleNamespace(root=self.root, child=False)
        with patch.dict(sys.modules, {
            'hermes_constants': SimpleNamespace(get_hermes_home=lambda: ambient.root),
            'tools.registry': SimpleNamespace(registry=SimpleNamespace(get_all_tool_names=lambda: [])),
            'agent.delegation_context': SimpleNamespace(is_delegated_child_process_context=lambda: ambient.child),
        }):
            plugin.register(host)
            finalize, = host.hooks['on_session_finalize']
            self.assertIsNone(finalize(session_id='main', parent_session_id='parent', reason='exit'))
            ambient.child = True
            self.assertIsNone(finalize(session_id='main', reason='exit'))
            ambient.child = False
            ambient.root = self.root / 'other-profile'
            self.assertIsNone(finalize(session_id='main', reason='exit'))
            self.assertEqual(self.store.read(self.run_id), before)
            ambient.root = self.root
            with patch('evolis.run_store._replace', side_effect=OSError('publication failed')), self.assertLogs(plugin.LOG):
                self.assertIsNone(finalize(session_id='main', reason='exit'))
            self.assertEqual(self.store.read(self.run_id), before)
            self.assertIsNone(finalize(session_id='main', reason='exit'))
            after = self.store.read(self.run_id)
            self.assertIsNone(finalize(session_id='main', reason='duplicate'))
            self.assertEqual(self.store.read(self.run_id), after)
        self.assertEqual(after['task_states'], before['task_states'])
        self.assertEqual(after['definition'], before['definition'])
        self.assertEqual(after['decisions'][:-1], before['decisions'])
        self.assertEqual(after['control']['claims'], before['control']['claims'])
        self.assertEqual(after['control']['binding']['binding_id'], before['control']['binding']['binding_id'])
        self.assertEqual(after['control']['binding']['session_key'], '')
        self.assertEqual(after['control'].get('stop_revision'), before['control'].get('stop_revision'))
        fact = self.queries.events(self.run_id)['events'][-1]
        self.assertEqual((fact['kind'], fact['decision']['reason']), ('session_ended', 'exit'))
        self.assertIsNotNone(datetime.fromisoformat(fact['observed_at']).utcoffset())
        self.assertEqual(self.state('session_ended', '会话已结束（待恢复/接管）')['state'], 'B')
        self.assertIsNone(self.service.guide_context(self.main))
        run, = cast(list[dict], self.service.list(self.main, 'workflow_run')['runs'])
        self.assertEqual(run['next'], 'none')
        with self.assertRaises(ControlDenied):
            self.service.bound_run(self.main)
        view = self.service.run(self.main, {'run_id': self.run_id}, self.registry)
        self.assertEqual(view['next'], 'wait_for_human_reply')
        self.state('active', '等待输入')
        self.assertIsNotNone(self.service.resume_human_reply(self.main, 'new-turn', 'viewer-reply'))
        self.state('active', '执行暂停（无活跃租约）')

    def test_paused_and_logged_out_take_precedence(self):
        self.block()
        self.store.set_execution(self.run_id, allowed=False)
        self.state('paused', '已暂停')
        self.service.finalize_session(self.main.session_id)
        self.state('paused', '已暂停')
        self.store.set_execution(self.run_id, allowed=True)
        self.state('session_ended', '会话已结束（待恢复/接管）')
        self.service.run(self.main, {'run_id': self.run_id}, self.registry)
        self.service.logout(self.main)
        self.assertEqual(self.state('logged_out', '已登出（未绑定）')['state'], 'B')
        before = self.store.read(self.run_id)
        self.service.finalize_session(self.main.session_id)
        self.assertEqual(self.store.read(self.run_id), before)

    def test_takeover_clears_marker_and_old_hook_cannot_end_new_controller(self):
        self.checkout.submit(self.main, 'a', 'claim')
        old = self.store.read(self.run_id)
        self.service.finalize_session(self.main.session_id, reason='not a safe reason: private text')
        ended = self.store.read(self.run_id)
        self.assertEqual(ended['control']['session_ended']['reason'], 'unknown')
        with self.assertRaises(RunConflictError):
            self.service.takeover(self.run_id, self.other.session_id, expected_revision=old['revision'])
        self.service.takeover(self.run_id, self.other.session_id, expected_revision=ended['revision'])
        self.state('reconnect_required', '待重新连接')
        self.service.run(self.other, {'run_id': self.run_id}, self.registry)
        self.state('active', '执行暂停（无活跃租约）')
        before = self.store.read(self.run_id)
        self.service.finalize_session(self.main.session_id, reason='late')
        self.assertEqual(self.store.read(self.run_id), before)
        self.assertTrue(self.checkout.submit(self.other, 'a', 'success')['accepted'])
        self.service.logout(self.other)
        self.state('completed', '已通过')

    def test_takeover_keeps_an_ordinary_block_recoverable(self):
        self.block()
        self.service.finalize_session(self.main.session_id)
        before = self.store.read(self.run_id)
        self.service.takeover(self.run_id, self.other.session_id, expected_revision=before['revision'])
        after = self.store.read(self.run_id)
        self.assertEqual(after['task_states'], before['task_states'])
        self.assertNotEqual(after['control']['claims']['a']['claim_id'], before['control']['claims']['a']['claim_id'])
        view = self.service.run(self.other, {'run_id': self.run_id}, self.registry)
        self.assertEqual(view['next'], 'wait_for_human_reply')
        self.assertEqual(view['blocker']['reason'], 'Need human input')
        self.assertIsNotNone(self.service.resume_human_reply(self.other, 'new-turn', 'viewer-reply'))
        self.assertTrue(self.checkout.submit(self.other, 'a', 'success')['accepted'])
        self.state('completed', '已通过')

    def test_takeover_does_not_transfer_native_clarify(self):
        self.checkout.submit(self.main, 'a', 'claim')
        snapshot = self.store.read(self.run_id)
        seed_historical(self.store, self.run_id, expected_revision=snapshot['revision'], task_states={'a': 'B'},
                          decision={'kind': 'clarify_wait', 'task_name': 'a', 'to': 'B',
                                    **snapshot['control']['claims']['a']})
        self.service.finalize_session(self.main.session_id)
        before = self.store.read(self.run_id)
        self.service.takeover(self.run_id, self.other.session_id, expected_revision=before['revision'])
        after = self.store.read(self.run_id)
        self.assertEqual(after['task_states'], {'a': 'B'})
        self.assertNotIn('a', after['control']['claims'])

    def test_operator_recovers_logged_out_run_with_ordinary_block(self):
        self.block()
        original = self.store.read(self.run_id)
        self.service.logout(self.main)
        self.state('logged_out', '已登出（未绑定）')
        released = self.store.read(self.run_id)
        with self.assertRaises(RunConflictError):
            self.service.takeover(self.run_id, self.other.session_id, expected_revision=original['revision'])
        self.service.takeover(self.run_id, self.other.session_id, expected_revision=released['revision'])
        self.state('reconnect_required', '待重新连接')
        taken = self.store.read(self.run_id)
        self.assertEqual(taken['decisions'][:original['revision']], original['decisions'])
        self.assertEqual(taken['task_states'], {'a': 'B'})
        self.assertNotEqual(taken['control']['claims']['a']['claim_id'], original['control']['claims']['a']['claim_id'])
        result = self.service.run(self.other, {'run_id': self.run_id}, self.registry)
        self.assertEqual(result['blocker']['reason'], 'Need human input')
        self.assertIsNotNone(self.service.resume_human_reply(self.other, 'new-turn', 'viewer-reply'))
        self.assertTrue(self.checkout.submit(self.other, 'a', 'success')['accepted'])

    def test_stop_after_resume_and_logout_revokes_recovery(self):
        self.block()
        first_stop = self.store.set_execution(self.run_id, allowed=False)
        self.store.set_execution(self.run_id, allowed=True)
        self.service.logout(self.main)
        self.assertIn('recoverable_claims', self.store.read(self.run_id)['decisions'][-1])
        second_stop = self.store.set_execution(self.run_id, allowed=False)
        self.assertTrue(second_stop['changed'])
        self.assertGreater(second_stop['revision'], first_stop['revision'])
        self.assertFalse(self.store.set_execution(self.run_id, allowed=False)['changed'])
        with self.assertRaises(ControlDenied):
            self.service.takeover(self.run_id, self.other.session_id, expected_revision=second_stop['revision'])
        self.assertEqual(self.store.read(self.run_id)['revision'], second_stop['revision'])

    def test_stop_after_unblock_and_logout_revokes_recovery(self):
        self.block()
        unblocked = self.store.unblock(self.run_id, 'a', expected_revision=self.store.read(self.run_id)['revision'])
        self.assertTrue(legacy_block(self.store, self.run_id, 'a', 'blocked', {'reason': 'Still waiting'})['accepted'])
        self.service.logout(self.main)
        self.assertIn('recoverable_claims', self.store.read(self.run_id)['decisions'][-1])
        stopped = self.store.set_execution(self.run_id, allowed=False)
        self.assertTrue(stopped['changed'])
        self.assertGreater(stopped['revision'], unblocked['revision'])
        with self.assertRaises(ControlDenied):
            self.service.takeover(self.run_id, self.other.session_id, expected_revision=stopped['revision'])

    def test_takeover_does_not_recover_logged_out_native_clarify(self):
        self.checkout.submit(self.main, 'a', 'claim')
        snapshot = self.store.read(self.run_id)
        seed_historical(self.store, self.run_id, expected_revision=snapshot['revision'], task_states={'a': 'B'},
                          decision={'kind': 'clarify_wait', 'task_name': 'a', 'to': 'B',
                                    **snapshot['control']['claims']['a']})
        self.service.logout(self.main)
        before = self.store.read(self.run_id)
        with self.assertRaises(ControlDenied):
            self.service.takeover(self.run_id, self.other.session_id, expected_revision=before['revision'])
        self.assertEqual(self.store.read(self.run_id), before)

    def test_terminal_runs_are_never_modified(self):
        self.store.commit(self.run_id, expected_revision=0, task_states={'a': 'F'}, decision={'kind': 'fixture'})
        before = self.store.read(self.run_id)
        self.service.finalize_session(self.main.session_id, reason='exit')
        self.assertEqual(self.store.read(self.run_id), before)
        self.service.logout(self.main)
        self.state('failed', '验收失败')
