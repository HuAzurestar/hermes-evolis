"""Offline coverage of the Hermes host adapter, using the pinned wire shapes."""

from contextlib import closing
from importlib import import_module
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from continuation_projection_fixture import assert_active_projection, assert_stall_projection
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
        record = {'session_key': 'route', 'profile_home': str(self.root), 'history_lock': Lock(),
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
        host.plugin_id = 'evolis'
        host.on_unload = lambda _callback: None
        host._manager = SimpleNamespace(has_tui_message_injector=True, inject_tui_message=lambda **kwargs:
                                        host.inject_message(kwargs['content'], session_key=kwargs['session_key']))
        with patch.object(plugin, 'start_background_services', side_effect=self.capture_supervisor):
            plugin.register(host)
        return host, record

    def capture_supervisor(self, _unload, _config, supervisor):
        self.supervisor = supervisor

    def fire(self, host, hook, **facts):
        for callback in host.hooks[hook]:
            self.assertIsNone(callback(**{'session_id': 'main', **facts}))

    def start_continuation(self, host):
        (self.root / 'workflow').mkdir()
        (self.root / 'task').mkdir()
        (self.root / 'workflow/demo.yaml').write_text(
            'schema: evolis.workflow/v1\nid: demo\ntasks:\n  - {id: A, uses: a, rely: []}\n', encoding='utf-8')
        (self.root / 'task/a.yaml').write_text('title: a\nguide: demo\ntools: []\nacceptance: []\n', encoding='utf-8')
        run = json.loads(host.tools['evolis_run']({'workflow_name': 'demo'}, session_id='main'))['run_id']
        self.assertTrue(json.loads(host.tools['evolis_checkout'](
            {'task_name': 'A', 'action': 'claim'}, session_id='main'))['accepted'])
        self.fire(host, 'post_llm_call', turn_id='human', user_message='Start')
        store = RunStore(self.root)
        return lambda: store.read(run)

    def consume(self, host, turn, token):
        return host.hooks['pre_llm_call'][0](session_id='main', turn_id=turn, user_message=token)

    def disconnect(self, host, turn):
        self.fire(host, 'api_request_error', turn_id=turn, reason='timeout', retryable=True,
                  retry_count=2, max_retries=3, error={'message': 'private provider diagnostics'})

    def test_model_disconnect_retries_only_same_idle_host_at_15_45_120(self):
        host, tab = self.host()
        read = self.start_continuation(host)
        claim = read()['control']['claims']
        with patch('evolis.core.continuation_recovery.time', return_value=100) as clock:
            for attempt, delay in enumerate((15, 45, 120, None)):
                turn, token = f'continuation-{attempt}', host.sent[-1][0]
                self.assertIn('context', self.consume(host, turn, token))
                self.disconnect(host, turn)
                # Terminal provider errors can return without post_llm_call.
                stalled = read()['decisions'][-1]
                self.assertEqual((stalled['kind'], stalled['attempt']), ('continuation_suspended', attempt))
                due = clock.return_value + delay if delay is not None else None
                self.assertEqual(stalled['next_retry_at'], due)
                if due is None:
                    assert_stall_projection(self, read(), reason='model_retry_exhausted',
                                            message='Use /retry in the controlling Hermes session.',
                                            activity='stalled', wait_cause=None)
                    clock.return_value += 500
                    self.supervisor._wake(read())
                    self.assertEqual(len(host.sent), 4)
                    break
                assert_active_projection(self, read())
                clock.return_value = due - 1
                self.supervisor._wake(read())
                self.assertEqual(len(host.sent), attempt + 1)
                clock.return_value = due
                tab['running'] = True  # Hermes may still be in its native fallback/retry ladder.
                self.supervisor._wake(read())
                self.assertEqual(len(host.sent), attempt + 1)
                tab['running'] = False
                self.supervisor._wake(read())
                self.supervisor._wake(read())
                self.assertEqual(len(host.sent), attempt + 2)
                self.assertNotEqual(token, host.sent[-1][0])
        self.assertEqual(read()['control']['claims'], claim)
        self.assertNotIn('private provider diagnostics', json.dumps(read()))
        self.assertEqual(self.consume(host, 'untrusted-replay', token)['action'], 'block')
        with patch.object(plugin, '_host_viewer_submission', return_value='host-verified-retry'):
            self.assertIn('context', self.consume(host, 'viewer-retry', token))
            self.assertEqual(self.consume(host, 'duplicate-retry', token)['action'], 'block')
        assert_active_projection(self, read())
        self.disconnect(host, 'viewer-retry')
        self.assertEqual(read()['decisions'][-1]['kind'], 'continuation_suspended')
        self.assertEqual(read()['decisions'][-1]['next_retry_at'], None)
        self.fire(host, 'post_api_request', turn_id='viewer-retry', api_request_id='successful')
        self.assertEqual(read()['decisions'][-1]['kind'], 'continuation_model_recovered')
        assert_active_projection(self, read())
        self.disconnect(host, 'viewer-retry')
        assert_stall_projection(self, read(), reason='model_retry_exhausted',
                                message='Automatic model retries exhausted.', activity='stalled', wait_cause=None)
        store, run_id = RunStore(self.root), read()['run_id']
        store.set_execution(run_id, allowed=False)
        store.set_execution(run_id, allowed=True)
        assert_active_projection(self, read())

    def test_model_recovers_in_native_turn_and_does_not_wake_again(self):
        host, _ = self.host()
        read = self.start_continuation(host)
        token = host.sent[-1][0]
        self.assertIn('context', self.consume(host, 'retry', token))
        with patch('evolis.core.continuation_recovery.time', return_value=20) as clock:
            self.disconnect(host, 'retry')
            self.fire(host, 'post_api_request', turn_id='retry', api_request_id='successful')
            self.assertEqual(read()['decisions'][-1]['kind'], 'continuation_model_recovered')
            clock.return_value = 1000
            self.supervisor._wake(read())
        self.assertEqual(len(host.sent), 1)
        self.fire(host, 'post_llm_call', turn_id='retry', user_message=token)
        self.assertEqual(len(host.sent), 2)

    def test_automation_cap_limits_real_offers_despite_repeated_confirmed_progress(self):
        host, _ = self.host()
        with patch('evolis.core.continuation._OFFER_LIMIT', 3):
            read = self.start_continuation(host)
            for index in range(3):
                turn, token = f'progress-{index}', host.sent[-1][0]
                self.assertIn('context', self.consume(host, turn, token))
                edit = {'path': 'fixture', 'content': f'changed-{index}'}
                self.fire(host, 'post_tool_call', turn_id=turn, tool_call_id=turn, tool_name='write_file',
                          status='ok', args=edit, result={'bytes_written': 9})
                self.fire(host, 'post_llm_call', turn_id=turn, user_message=token)
            capped = read()
            self.assertEqual(capped['task_states'], {'A': 'R'})
            self.assertEqual(capped['decisions'][-1]['stalled_alert']['reason'], 'automation_budget_exhausted')
            self.assertEqual(len([d for d in capped['decisions'] if d['kind'] == 'continuation_offer']), 3)
            self.fire(host, 'post_tool_call', turn_id='human', tool_call_id='new', tool_name='write_file',
                      status='ok', args={'path': 'fixture', 'content': 'new'}, result={'bytes_written': 3})
            self.fire(host, 'post_llm_call', turn_id='human', user_message='Continue')
            self.assertEqual(read(), capped)
        self.assertEqual(len(host.sent), 3)

    def test_suspended_model_cannot_bypass_the_automation_cap(self):
        host, _ = self.host()
        with (patch('evolis.core.continuation._OFFER_LIMIT', 1),
              patch('evolis.core.continuation_recovery.time', return_value=100) as clock):
            read = self.start_continuation(host)
            token = host.sent[-1][0]
            self.assertIn('context', self.consume(host, 'before-loss', token))
            self.disconnect(host, 'before-loss')
            clock.return_value = 1000
            self.supervisor._wake(read())
            self.assertEqual(len(host.sent), 1)
            with patch.object(plugin, '_host_viewer_submission', return_value='explicit-viewer-retry'):
                self.assertIn('context', self.consume(host, 'viewer', token))

    def test_last_idle_turn_registers_real_block_only_for_concrete_input(self):
        host, _ = self.host()
        read = self.start_continuation(host)
        first = host.sent[-1][0]
        self.assertIn('context', self.consume(host, 'idle', first))
        self.fire(host, 'post_llm_call', turn_id='idle', user_message=first)
        last = host.sent[-1][0]
        self.assertIn('last automatic turn', self.consume(host, 'ask', last)['context'])
        with patch.object(plugin, '_host_call_ids', return_value={'turn_id': 'ask', 'call_id': 'confirm'}):
            receipt = json.loads(host.tools['evolis_ask']({
                'task_name': 'A', 'reason': 'Select a target', 'mode': 'question',
                'questions': [{'question': 'Which target?', 'kind': 'single_select', 'choices': ['A', 'B']}],
            }, session_id='main'))
        self.assertEqual(receipt['outcome'], 'deferred_to_dashboard')
        self.assertEqual(read()['task_states'], {'A': 'B'})
        self.fire(host, 'post_llm_call', turn_id='ask', user_message=last)
        self.assertEqual(len(host.sent), 2)

    def test_native_hermes_emitters_drive_the_registered_callbacks(self):
        try:
            request_hooks = import_module('agent.api_request_hooks')
            approval_context = import_module('approval.context')
            lifecycle = import_module('hermes_cli.lifecycle')
        except ImportError:
            self.skipTest('requires Hermes source and its Python environment')
        host, _ = self.host()
        read = self.start_continuation(host)
        self.assertIn('context', self.consume(host, 'native', host.sent[-1][0]))
        agent = request_hooks.ApiRequestHooksMixin()
        agent.session_id, agent.platform = 'main', 'tui'
        agent.model, agent.provider, agent.base_url, agent.api_mode = 'model', 'test', '', 'chat_completions'
        with (patch.object(lifecycle, 'has_hook', side_effect=host.hooks.__contains__),
              patch.object(lifecycle, 'invoke_hook', side_effect=lambda name, **facts: self.fire(host, name, **facts))):
            agent._invoke_api_request_error_hook(
                task_id='task', turn_id='native', api_request_id='request', api_call_count=1, api_start_time=0,
                api_kwargs=None, error_type='ReadTimeout', error_message='private error',
                reason='timeout', retryable=True, retry_count=2, max_retries=3)
            self.assertEqual(read()['decisions'][-1]['kind'], 'continuation_suspended')
            tokens = approval_context.set_current_observability_context(
                session_id='main', turn_id='native', tool_call_id='approval')
            try:
                approval_context._fire_approval_hook('post_approval_response', session_key='route', choice='timeout')
            finally:
                approval_context.reset_current_observability_context(tokens)
        self.fire(host, 'post_tool_call', turn_id='native', tool_call_id='approval', tool_name='patch', status='error')
        self.assertEqual(read()['decisions'][-1]['stalled_alert']['outcome'], 'timeout')
        with patch('evolis.core.continuation_recovery.time', return_value=10**12):
            self.supervisor._wake(read())
        self.assertEqual(len(host.sent), 1)  # Approval invalidated the pending model retry.

    def test_real_tool_approval_outcomes_pause_without_leaking_or_replaying(self):
        host, _ = self.host()
        read = self.start_continuation(host)
        original = read()
        token = host.sent[-1][0]
        self.assertIn('context', self.consume(host, 'tool-turn', token))
        self.fire(host, 'post_approval_response', turn_id='tool-turn', tool_call_id='foreign', choice='deny')
        self.fire(host, 'post_tool_call', turn_id='tool-turn', tool_call_id='stdout', tool_name='terminal',
                  status='ok', result={'output': 'BLOCKED: User denied this command.', 'exit_code': 0})
        self.assertEqual(read(), original)
        self.fire(host, 'post_approval_response', turn_id='tool-turn', tool_call_id='write', choice='deny',
                  command='private args')
        self.fire(host, 'post_tool_call', turn_id='tool-turn', tool_call_id='write', tool_name='patch', status='error')
        blocked = read()
        self.assertEqual(blocked['control']['claims'], original['control']['claims'])
        self.assertEqual(blocked['decisions'][-1]['stalled_alert']['outcome'], 'denied')
        assert_stall_projection(self, blocked, reason='hermes_host_approval_blocked',
                                message='Hermes tool approval was denied or timed out.',
                                activity='awaiting_human', wait_cause='host_approval_timeout')
        self.assertNotIn('private args', json.dumps(blocked))
        self.assertEqual([notice.key for notice in self.notices], ['evolis.stalled'])
        self.fire(host, 'post_llm_call', turn_id='tool-turn', user_message=token)
        self.fire(host, 'post_llm_call', turn_id='text-only', user_message='I approve')
        self.assertEqual(read(), blocked)
        self.assertEqual(len(host.sent), 1)
        self.fire(host, 'post_tool_call', turn_id='second', tool_call_id='terminal', tool_name='terminal', status='error',
                  args={'command': 'private fixture'},
                  result={'status': 'blocked', 'exit_code': -1, 'output': '',
                          'error': 'BLOCKED: Command timed out without user response.'})
        self.assertEqual(read()['decisions'][-1]['stalled_alert']['outcome'], 'timeout')
        timed_out = read()
        self.fire(host, 'post_approval_response', turn_id='unrelated', tool_call_id='terminal', choice='once')
        self.fire(host, 'post_tool_call', turn_id='unrelated', tool_call_id='terminal',
                  tool_name='terminal', status='ok', args={'command': 'different operation'})
        self.fire(host, 'post_llm_call', turn_id='unrelated', user_message='Continue')
        self.assertEqual(read(), timed_out)
        self.fire(host, 'post_approval_response', turn_id='fresh', tool_call_id='terminal', choice='once')
        self.fire(host, 'post_tool_call', turn_id='fresh', tool_call_id='terminal',
                  tool_name='terminal', status='ok', args={'command': 'private fixture'})
        self.fire(host, 'post_llm_call', turn_id='fresh', user_message='Try the same approved operation')
        self.assertEqual(read()['decisions'][-2]['kind'], 'stalled_alert_cleared')
        self.assertEqual(len(host.sent), 2)
        assert_active_projection(self, read())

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
            self.assertEqual([row['kind'] for row in store.read(run)['decisions'][stalled['revision']:]],
                             ['work_budget_sample'] * (1 if turn == 'retry-1' else 2))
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
