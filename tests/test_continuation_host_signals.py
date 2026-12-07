"""Offline coverage of the Hermes host adapter, using the pinned wire shapes."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import evolis._plugin as plugin
from evolis._plugin.host_signals import edit_fingerprint, native_async_active
from evolis.continuation import Continuation
from evolis.run_store import RunStore
from evolis.session_binding import Caller
from test_guides import Host


class HostSignalsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.db_path = self.root / 'state.db'
        self.caller = Caller('main', 'route')

    def db(self):
        return closing(sqlite3.connect(self.db_path))

    def ledger(self):
        with self.db() as db:
            db.execute('''CREATE TABLE async_delegations (
                origin_session TEXT, parent_session_id TEXT, origin_session_id TEXT,
                state TEXT, delivery_state TEXT, event_json TEXT
            )''')

    def unit(self, state, delivery='pending', event=None, *, route='route', parent='main', origin='main'):
        with self.db() as db, db:
            db.execute('INSERT INTO async_delegations VALUES (?, ?, ?, ?, ?, ?)',
                       (route, parent, origin, state, delivery, event))

    def host(self):
        self.ambient = {'HERMES_SESSION_ID': 'main', 'HERMES_UI_SESSION_ID': 'tab'}
        self.route = 'route'
        self.child = False
        self.notices = []
        self.cleared = []
        record = {'session_key': 'route', 'profile_home': str(self.root),
                  'agent': SimpleNamespace(session_id='main', notice_callback=self.notices.append,
                                           notice_clear_callback=self.cleared.append)}
        modules = {
            'hermes_constants': SimpleNamespace(get_hermes_home=lambda: self.root),
            'agent.delegation_context': SimpleNamespace(is_delegated_child_process_context=lambda: self.child),
            'gateway.session_context': SimpleNamespace(_bound_session_value=self.ambient.get,
                                                       bound_session_key=lambda: self.route),
            'agent.credits_tracker': SimpleNamespace(AgentNotice=SimpleNamespace),
            'tui_gateway.server': SimpleNamespace(_sessions_lock=Lock(), _sessions={'tab': record}),
        }
        env = patch.dict(sys.modules, modules)
        env.start()
        self.addCleanup(env.stop)
        host = Host()
        plugin.register(host)
        return host, record

    def fire(self, host, hook, **facts):
        for callback in host.hooks[hook]:
            self.assertIsNone(callback(**{'session_id': 'main', **facts}))

    def test_ledger_is_read_only_and_scoped_to_exact_session(self):
        self.assertFalse(native_async_active(self.root, self.caller))
        self.assertFalse(self.db_path.exists())
        with self.db() as db:
            db.execute('CREATE TABLE legacy (state TEXT)')
        self.assertFalse(native_async_active(self.root, self.caller))
        self.ledger()
        self.unit('running', parent='other', origin='other')  # same route alone is insufficient
        self.unit('running', route='other-route')
        self.unit('completed', 'delivered', 'private payload')
        self.unit('error', 'dropped', 'private payload')
        self.unit('completed')  # no callback was committed
        self.assertFalse(native_async_active(self.root, self.caller))
        self.unit('completed', event='opaque callback bytes', parent='pre-rotation')
        before = self.db_path.read_bytes()
        self.assertTrue(native_async_active(self.root, self.caller))
        self.assertEqual(self.db_path.read_bytes(), before)
        with self.db() as db, db:
            db.execute("UPDATE async_delegations SET delivery_state='delivered' WHERE parent_session_id='pre-rotation'")
        self.assertFalse(native_async_active(self.root, self.caller))
        for state in ('running', 'stalling', 'finalizing'):
            with self.subTest(state=state):
                self.unit(state, route='main', origin='')  # TUI/CLI route can be the durable ID
                self.assertTrue(native_async_active(self.root, self.caller))
                with self.db() as db, db:
                    db.execute("DELETE FROM async_delegations WHERE origin_session_id='' ")

    def test_progress_fingerprints_require_successful_edits_and_ignore_result_text(self):
        args = {'path': 'private-path', 'old_string': 'old', 'new_string': 'secret-fixture'}
        result = {'success': True, 'files_modified': ['private-path'], 'diff': 'private result'}
        fingerprint = edit_fingerprint('patch', 'ok', args, json.dumps(result))
        self.assertRegex(fingerprint or '', r'^[0-9a-f]{64}$')
        self.assertEqual(fingerprint, edit_fingerprint('patch', 'ok', dict(reversed(list(args.items()))),
                                                       {**result, 'diff': 'different body'}))
        self.assertNotEqual(fingerprint, edit_fingerprint('patch', 'ok', {**args, 'new_string': 'new'}, result))
        for tool, status, payload in (
            ('read_file', 'ok', result), ('terminal', 'ok', {'exit_code': 0}),
            ('patch', 'cancelled', result), ('patch', 'ok', {**result, 'no_change': True}),
            ('patch', 'ok', {'success': True}), ('patch', 'ok', {**result, 'error': 'denied'}),
            ('patch', 'ok', 'not-json'),
        ):
            with self.subTest(tool=tool, status=status, payload=payload):
                self.assertIsNone(edit_fingerprint(tool, status, args, payload))
        write = {'path': 'private-path', 'content': ''}
        self.assertIsNotNone(edit_fingerprint('write_file', 'ok', write, {'bytes_written': 0}))
        self.assertIsNone(edit_fingerprint('write_file', 'ok', write, {'bytes_written': True}))
        self.assertIsNone(edit_fingerprint('write_file', 'ok', write, {'bytes_written': 0, 'verified': False}))

    def test_finish_receives_deduped_same_turn_progress_and_native_wait(self):
        host, _ = self.host()
        self.ledger()
        self.unit('running')
        args = {'path': 'private-path', 'content': 'a'}
        tool = dict(turn_id='turn', tool_call_id='call', tool_name='write_file', status='ok',
                    args=args, result='{"bytes_written":1}')
        self.fire(host, 'post_tool_call', **tool)
        self.fire(host, 'post_tool_call', **{**tool, 'tool_call_id': 'another-call'})
        for mismatch in ({'session_id': 'other'}, {'parent_session_id': 'parent'},
                         {'turn_id': ''}, {'tool_call_id': ''}):
            self.fire(host, 'post_tool_call', **{**tool, 'args': {**args, 'content': 'b'}, **mismatch})
        self.child = True
        self.fire(host, 'post_tool_call', **{**tool, 'args': {**args, 'content': 'child'}})
        self.child = False
        with patch.object(Continuation, 'finish', autospec=True) as finish:
            self.fire(host, 'post_llm_call', turn_id='other-turn')
            self.assertEqual(finish.call_args.kwargs['tool_progress'], ())
            self.assertIs(finish.call_args.kwargs['native_async_active'], True)
            self.route = 'other-route'
            self.fire(host, 'post_llm_call', turn_id='turn')
            self.assertEqual(finish.call_args.kwargs['tool_progress'], ())
            self.assertIs(finish.call_args.kwargs['native_async_active'], False)
            self.route = 'route'
            self.fire(host, 'post_llm_call', turn_id='turn')
            self.assertEqual(finish.call_args.kwargs['tool_progress'], (
                edit_fingerprint(tool['tool_name'], tool['status'], tool['args'], tool['result']),))
            self.fire(host, 'post_llm_call', turn_id='turn')
            self.assertEqual(finish.call_args.kwargs['tool_progress'], ())
        self.assertEqual(host.sent, [])

    def test_pending_native_delivery_defers_real_continuation_offer(self):
        host, _ = self.host()
        (self.root / 'workflow').mkdir()
        (self.root / 'task').mkdir()
        (self.root / 'workflow/demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\ntasks:\n  - {id: A, uses: a, rely: []}\n', encoding='utf-8')
        (self.root / 'task/a.yaml').write_text('title: a\nguide: demo\ntools: []\nacceptance: []\n', encoding='utf-8')
        run = json.loads(host.tools['evolis_run']({'workflow_name': 'demo'}, session_id='main'))
        self.assertIn('run_id', run, run)
        store = RunStore(self.root)
        self.ledger()
        self.unit('completed', event='host callback')
        initial = store.read(run['run_id'])
        self.fire(host, 'post_llm_call', turn_id='waiting')
        self.assertEqual(store.read(run['run_id']), initial)
        self.assertEqual(host.sent, [])
        with self.db() as db, db:
            db.execute("UPDATE async_delegations SET delivery_state='delivered'")
        self.fire(host, 'post_llm_call', turn_id='callback')
        decision = store.read(run['run_id'])['decisions'][-1]
        self.assertEqual((decision['kind'], decision['candidate']['action']), ('continuation_offer', 'claim'))
        self.assertEqual(len(host.sent), 1)

    def test_stall_callback_notifies_bound_tui_without_resuming(self):
        host, tab = self.host()

        def stalled(*_args, on_stalled, **_kwargs):
            on_stalled({'task_name': 'private-task', 'fingerprint': 'private-fingerprint'})

        with patch.object(Continuation, 'finish', side_effect=stalled):
            self.fire(host, 'post_llm_call', turn_id='turn')
            tab['agent'].session_id = 'rotated'
            self.fire(host, 'post_llm_call', turn_id='other-turn')
            tab['agent'].session_id = 'main'
            tab['profile_home'] = str(self.root / 'other-profile')
            self.fire(host, 'post_llm_call', turn_id='third-turn')
            tab['profile_home'] = str(self.root)
            self.ambient.pop('HERMES_UI_SESSION_ID')
            self.fire(host, 'post_llm_call', turn_id='fourth-turn')
        self.assertEqual(len(self.notices), 1)
        notice = self.notices[0]
        self.assertEqual((notice.key, notice.level), ('evolis.stalled', 'warn'))
        self.assertIn('paused automatic continuation', notice.text)
        self.assertNotIn('private', notice.text)
        self.assertEqual(host.sent, [])

    def test_committed_recovery_clears_sticky_notice_in_bound_tui(self):
        host, _ = self.host()
        (self.root / 'workflow').mkdir()
        (self.root / 'task').mkdir()
        (self.root / 'workflow/demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\ntasks:\n  - {id: A, uses: a, rely: []}\n', encoding='utf-8')
        (self.root / 'task/a.yaml').write_text('title: a\nguide: demo\ntools: []\nacceptance: []\n', encoding='utf-8')
        run = json.loads(host.tools['evolis_run']({'workflow_name': 'demo'}, session_id='main'))['run_id']
        self.fire(host, 'post_llm_call', turn_id='start', user_message='Start')
        for turn in ('idle-1', 'idle-2'):
            token = host.sent[-1][0]
            for callback in host.hooks['pre_llm_call']:
                callback(session_id='main', turn_id=turn, user_message=token)
            self.fire(host, 'post_llm_call', turn_id=turn, user_message=token)
        self.assertEqual([notice.key for notice in self.notices], ['evolis.stalled'])
        self.assertEqual(self.cleared, [])
        self.assertTrue(json.loads(host.tools['evolis_checkout'](
            {'task_name': 'A', 'action': 'claim'}, session_id='main'))['accepted'])
        self.fire(host, 'post_llm_call', turn_id='human', user_message='Start task A')
        snapshot = RunStore(self.root).read(run)
        self.assertEqual(snapshot['task_states'], {'A': 'R'})
        self.assertEqual(self.cleared, ['evolis.stalled'])

    def test_same_execution_failure_does_not_rearm_stalled_claim(self):
        host, _ = self.host()
        (self.root / 'workflow').mkdir()
        (self.root / 'task').mkdir()
        (self.root / 'workflow/demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\ntasks:\n  - {id: A, uses: a, rely: []}\n', encoding='utf-8')
        (self.root / 'task/a.yaml').write_text('title: a\nguide: demo\ntools: []\nacceptance: []\n', encoding='utf-8')
        run = json.loads(host.tools['evolis_run']({'workflow_name': 'demo'}, session_id='main'))['run_id']
        claim = json.loads(host.tools['evolis_checkout']({'task_name': 'A', 'action': 'claim'}, session_id='main'))
        self.assertTrue(claim['accepted'], claim)
        store = RunStore(self.root)

        def fail(turn):
            self.fire(host, 'post_tool_call', turn_id=turn, tool_call_id=f'call-{turn}', tool_name='terminal',
                      status='error', error_type='tool_error', error_message=f'private failure-{turn}',
                      args={'command': f'private command-{turn}'})

        self.fire(host, 'post_llm_call', turn_id='start', user_message='Start')
        for turn in ('idle-1', 'idle-2'):
            token = host.sent[-1][0]
            for callback in host.hooks['pre_llm_call']:
                callback(session_id='main', turn_id=turn, user_message=token)
            if turn == 'idle-2':
                fail(turn)  # The final idle turn must contribute to the stall baseline.
            self.fire(host, 'post_llm_call', turn_id=turn, user_message=token)
        stalled = store.read(run)
        self.assertEqual(stalled['task_states'], {'A': 'R'})
        self.assertEqual(stalled['decisions'][-1]['kind'], 'stalled_alert')
        self.assertNotIn('private', json.dumps(stalled))
        self.assertEqual(len(host.sent), 2)
        for turn in ('retry-1', 'retry-2'):
            fail(turn)
            self.fire(host, 'post_llm_call', turn_id=turn, user_message='Try again')
            self.assertEqual(store.read(run), stalled)
            self.assertEqual(len(host.sent), 2)
            self.assertEqual(self.cleared, [])
        self.assertEqual([notice.key for notice in self.notices], ['evolis.stalled'])

        fail('edit')  # The same failure must not mask independently confirmed progress.
        self.fire(host, 'post_tool_call', turn_id='edit', tool_call_id='edit-call', tool_name='write_file',
                  status='ok', args={'path': 'fixture', 'content': 'changed'}, result={'bytes_written': 7})
        self.fire(host, 'post_llm_call', turn_id='edit', user_message='Try again')
        recovered = store.read(run)
        self.assertEqual(recovered['decisions'][-2]['kind'], 'stalled_alert_cleared')
        self.assertEqual(recovered['decisions'][-1]['motion']['consecutive_idle_turns'], 0)
        self.assertEqual(recovered['control']['claims'], stalled['control']['claims'])
        self.assertEqual(self.cleared, ['evolis.stalled'])
        self.assertEqual(len(host.sent), 3)
