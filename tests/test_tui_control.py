import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, call

from evolis.query import Queries
from evolis.session_binding import Caller, SessionBinding
from evolis.tui_control import control_tui
from evolis.workflow import CapabilityRegistry


class TuiControlTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ('workflow', 'task'):
            (self.root / name).mkdir()
        (self.root / 'workflow' / 'sample.yaml').write_text(
            'schema: evolis.workflow/v1\nid: sample\ntasks: [{id: A, uses: task, rely: []}]\n', encoding='utf-8')
        (self.root / 'task' / 'task.yaml').write_text(
            'title: Test\nguide: Test\ntools: []\nacceptance: []\n', encoding='utf-8')
        service = SessionBinding(self.root)
        self.store = service.store
        self.run_id = service.run(Caller('stored-a', 'delivery-a'), {'workflow_name': 'sample'},
                                  CapabilityRegistry({}, {}))['run_id']

    def execute(self, action, client, sid='live-a', **args):
        return asyncio.run(control_tui(self.store, self.run_id, sid, action, client, **args))

    def listing(self, sid='live-a', stored='stored-a'):
        return {'sessions': [{'id': sid, 'session_key': stored, 'status': 'working'}]}

    def handle(self):
        return {'session_id': 'live-a', 'stored_session_id': 'stored-a', 'running': True,
                'execution_generation': 7}

    def test_steer_is_routed_but_not_reported_as_consumed(self):
        client = AsyncMock(side_effect=[self.listing(), self.handle(),
                                        {'status': 'queued', 'execution_generation': 7}])
        result = self.execute('steer', client, text='private correction')
        self.assertEqual(client.call_args_list, [call('session.active_list'),
                         call('session.resume', session_id='live-a', omit_messages=True),
                         call('session.steer', session_id='live-a', execution_generation=7, text='private correction')])
        self.assertEqual((result['route'], result['host_status'], result['consumption']),
                         ('matched', 'queued', 'unknown'))
        timeline = Queries(self.root).events(self.run_id)
        self.assertNotIn('private correction', json.dumps(timeline))
        self.assertIn(result['operation_id'], json.dumps(timeline))

    def test_wrong_live_session_never_receives_steer_or_interrupt(self):
        client = AsyncMock(return_value=self.listing('live-b', 'stored-b'))
        self.assertEqual(self.execute('steer', client, 'live-b', text='correction')['route'], 'mismatch')
        stopped = self.execute('stop', client, 'live-b')
        self.assertEqual(stopped['host_interrupt'], 'unknown')
        self.assertFalse(stopped['execution_allowed'])
        self.assertEqual(client.call_args_list, [call('session.active_list')] * 2)

    def test_stop_revokes_before_rpc_and_does_not_infer_tool_result(self):
        async def native(method, **params):
            self.assertFalse(self.store.read(self.run_id)['control']['execution_allowed'])
            if method == 'session.active_list':
                return self.listing()
            self.assertEqual(params['session_id'], 'live-a')
            if method == 'session.resume':
                return self.handle()
            self.assertEqual(method, 'session.interrupt')
            self.assertEqual(params['execution_generation'], 7)
            return {'ref': {'session_id': 'live-a'}, 'execution_state': 'running', 'execution_generation': 7}

        result = self.execute('stop', native)
        self.assertEqual(result['host_interrupt'], 'confirmed')
        self.assertEqual(result['tool_outcome'], 'unknown')
        self.assertEqual(self.execute('stop', AsyncMock())['route'], 'already_stopped')
        with self.assertRaisesRegex(ValueError, 'not permitted'):
            self.execute('steer', AsyncMock(), text='late')

    def test_lost_interrupt_reply_stays_unknown_without_retry(self):
        client = AsyncMock(side_effect=[self.listing(), self.handle(), TimeoutError()])
        result = self.execute('stop', client)
        self.assertEqual(client.await_count, 3)
        self.assertFalse(result['execution_allowed'])
        self.assertEqual(result['host_interrupt'], 'unknown')

    def test_settled_interrupt_reply_is_not_confirmation(self):
        client = AsyncMock(side_effect=[self.listing(), self.handle(),
                         {'ref': {'session_id': 'live-a'}, 'execution_state': 'idle', 'execution_generation': 7}])
        self.assertEqual(self.execute('stop', client)['host_interrupt'], 'unknown')
