"""Regression coverage for exact Hermes approval boundaries."""

import json
import unittest
from importlib import import_module
from pathlib import Path
from unittest.mock import patch

import test_continuation_host_signals as fixtures
import test_external_result_reconciliation as external

from evolis._plugin.host_signals import approval_block
from evolis.adapters.hermes.external_await import ExternalAwait
from evolis.core.continuation import pending_clarify_wake
from evolis.core.continuation_alerts import stalled_receipt
from evolis.core.continuation_state import ExecutionObservation
from evolis.core.interaction import StaleInteraction, begin_interaction, resolve_interaction
from evolis.core.query import Queries
from evolis.core.run_events import read_observations
from evolis.core.run_store import RunStore
from evolis.storage.rollups import refresh, stop_index
from evolis.surfaces.dashboard.dashboard_interaction import submit_interaction
from evolis.surfaces.dashboard.dashboard_runs import RunViews
from evolis.surfaces.dashboard_api.read_common import safe_identifier
from evolis.surfaces.dashboard_api.read_runs import get_run, list_runs, project_indexed_run


class HostApprovalRegression(unittest.TestCase):
    root: Path
    supervisor: ExternalAwait
    setUp = fixtures.HostSignalsTests.setUp
    host = fixtures.HostSignalsTests.host
    fire = fixtures.HostSignalsTests.fire
    start_continuation = fixtures.HostSignalsTests.start_continuation
    capture_supervisor = fixtures.HostSignalsTests.capture_supervisor
    consume = fixtures.HostSignalsTests.consume
    approval_start = fixtures.HostSignalsTests.approval_start

    def finish_approval(self, host, turn, choice, *, status='error', operation='fixture'):
        tool = 'custom_approval_tool'
        self.approval_start(host, turn, 'call', tool)
        self.fire(host, 'post_approval_response', turn_id=turn, tool_call_id='call', choice=choice)
        self.fire(host, 'post_tool_call', turn_id=turn, tool_call_id='call', tool_name=tool,
                  args={'operation': operation}, status=status, result={'error': 'BLOCKED: fixture text'})
        self.fire(host, 'post_llm_call', turn_id=turn, user_message='Fixture')

    def test_generic_tools_require_trusted_request_and_report_delivery_failure(self):
        host, _ = self.host()
        read = self.start_continuation(host)
        facts = dict(turn_id='unpaired', tool_call_id='call', tool_name='custom_approval_tool')
        self.fire(host, 'pre_tool_call', **facts)
        self.fire(host, 'post_approval_response', **facts, choice='notify_failed')
        self.fire(host, 'post_tool_call', **facts, status='error')
        self.assertFalse(any('stalled_alert' in row for row in read()['decisions']))
        self.finish_approval(host, 'notify', 'notify_failed')
        shown = Queries(self.root).run_show(read()['run_id'])
        self.assertEqual(shown['stalled_alert']['outcome'], 'notify_failed')
        self.assertIs(shown['stalled_alert']['executed'], False)
        self.assertEqual(shown['execution_reason'], 'hermes_host_approval_blocked')
        detail = get_run(RunViews(self.root), shown['run_id'], {})
        self.assertEqual(detail.activity, 'awaiting_human')
        self.assertIsNone(detail.wait_cause)
        self.assertIn('未能送达', detail.status_label or '')

    def test_only_successful_human_approval_for_exact_operation_clears_block(self):
        host, _ = self.host()
        read = self.start_continuation(host)
        for choice in ('once', 'session', 'always'):
            with self.subTest(choice=choice):
                self.finish_approval(host, f'{choice}-expired', 'timeout')
                self.finish_approval(host, f'{choice}-other', choice, status='ok', operation='different')
                self.finish_approval(host, f'{choice}-error', choice)
                self.finish_approval(host, f'{choice}-smart', 'smart_allow', status='ok')
                run = read()['run_id']
                self.assertEqual(Queries(self.root).run_show(run)['stalled_alert']['outcome'], 'timeout')
                self.finish_approval(host, f'{choice}-approved', choice, status='ok')
                self.assertNotIn('stalled_alert', Queries(self.root).run_show(run))

    def test_live_pending_masks_but_does_not_clear_expired_receipt(self):
        host, _ = self.host()
        read = self.start_continuation(host)
        self.finish_approval(host, 'expired', 'timeout')
        snapshot = read()
        run = snapshot['run_id']
        pending = ExecutionObservation(run, snapshot['revision'], snapshot['control']['binding']['binding_id'],
                                       'approval_pending')
        queries = Queries(self.root, state_observer=lambda _: pending)
        shown = queries.run_show(run)
        self.assertEqual(shown['execution_reason'], 'host_approval_pending')
        self.assertEqual(shown['display_status'], '等待宿主审批')
        self.assertNotIn('stalled_alert', shown)
        views = RunViews(self.root)
        with patch.object(views, 'queries', queries):
            detail = get_run(views, run, {})
        self.assertEqual((detail.activity, detail.status_label, detail.wait_cause),
                         ('awaiting_human', '等待宿主审批', None))
        self.assertEqual(read(), snapshot)
        self.assertEqual(Queries(self.root).run_show(run)['stalled_alert']['outcome'], 'timeout')

    def test_dashboard_readiness_delivers_answer_but_keeps_exact_host_block(self):
        host, _ = self.host()
        read = self.start_continuation(host)
        token = host.sent[-1][0]
        self.assertIn('context', self.consume(host, 'initial', token))
        self.approval_start(host, 'initial', 'expired', 'terminal')
        self.fire(host, 'post_approval_response', turn_id='initial', tool_call_id='expired', choice='timeout')
        self.fire(host, 'post_tool_call', turn_id='initial', tool_call_id='expired', tool_name='terminal',
                  args={'command': 'fixture only'}, status='error')
        expired = read()
        store, run = RunStore(self.root), expired['run_id']
        claim = expired['control']['claims']['A']['claim_id']
        before = begin_interaction(store, run, expected_revision=expired['revision'], task_name='A',
                                   claim_id=claim, turn_id='initial', call_id='ready-form', mode='question',
                                   reason='Readiness only', questions=[dict(kind='text_input', question='Ready?')])
        self.assertEqual(before['task_states']['A'], 'B')
        fields = dict(run_id=[run], revision=[str(before['revision'])], claim_id=[claim],
                      interaction_id=[before['decisions'][-1]['interaction_id']], answer_0=['Ready, no consent'])
        after = submit_interaction(store, run, fields)
        result, wake = after['decisions'][before['revision']:]
        retained = result['host_approval_wait_retained']
        self.assertEqual((result['kind'], result['reason']), ('interaction_result', 'sufficient'))
        self.assertNotIn('stalled_alert_cleared', result)
        self.assertEqual(after['control']['claims'], before['control']['claims'])
        shown = Queries(self.root).run_show(run)
        self.assertEqual(shown['stalled_alert']['revision'], expired['revision'])
        self.assertNotIn('approval_call', json.dumps(shown))
        self.assertEqual(sum(row['kind'] == 'stalled_alert' for row in after['decisions']), 1)
        self.assertEqual(retained['original_approval_revision'], expired['revision'])
        self.assertEqual(pending_clarify_wake(after, read_observations(store, after)), wake)
        delivery = f"[Evolis continuation:{wake['delivery_id']}]"
        consumed = self.consume(host, 'ready', delivery)
        self.assertIn('Ready, no consent', consumed['context'])
        self.assertIsNone(pending_clarify_wake(read(), read_observations(store, read())))
        self.assertNotIn('context', self.consume(host, 'replay', delivery))
        self.fire(host, 'post_llm_call', turn_id='ready', user_message=delivery)
        for turn in ('silent-1', 'silent-2', 'silent-3'):
            self.fire(host, 'post_llm_call', turn_id=turn, user_message='[SILENT]')
        self.assertEqual(len(host.sent), 1)
        self.assertFalse({'continuation_offer', 'stalled_alert_cleared'} & {
            row['kind'] for row in read()['decisions'][after['revision']:]})
        with self.assertRaises(StaleInteraction):
            resolve_interaction(store, run, expected_revision=read()['revision'], claim_id=claim,
                                interaction_id=fields['interaction_id'][0], source='evolis_dashboard',
                                answers=['duplicate'])
        self.fire(host, 'on_session_finalize', reason='ended')
        shown = Queries(self.root).run_show(run)
        self.assertEqual(shown['execution_reason'], 'hermes_host_approval_blocked')
        self.assertTrue(shown['stalled_alert']['fresh_permission_required'])

    def test_session_cleanup_during_question_does_not_revive_an_old_hold(self):
        host, _ = self.host()
        self.route = 'agent:evolis:local:dm:original'
        read = self.start_continuation(host)
        self.finish_approval(host, 'blocked', 'timeout')
        expired = read()
        store, run = RunStore(self.root), expired['run_id']
        claim = expired['control']['claims']['A']['claim_id']
        waiting = begin_interaction(store, run, expected_revision=expired['revision'], task_name='A',
                                    claim_id=claim, turn_id='question', call_id='form', mode='question',
                                    reason='Next step', questions=[dict(kind='text_input', question='Ready?')])
        self.fire(host, 'on_session_finalize', reason='ws_orphan_reap')
        ended = read()
        self.assertIn('session_ended', ended['control'])
        after = resolve_interaction(store, run, expected_revision=ended['revision'], claim_id=claim,
                                    interaction_id=waiting['decisions'][-1]['interaction_id'],
                                    source='evolis_dashboard', answers=['ready'])
        result, wake = after['decisions'][-2:]
        forbidden = {'host_approval_wait_retained', 'stalled_alert_cleared', 'development_approval'}
        self.assertTrue(forbidden.isdisjoint(result))
        self.assertEqual(pending_clarify_wake(after, read_observations(store, after)), wake)
        self.route = 'agent:evolis:local:dm:refreshed'
        delivery = f"[Evolis continuation:{wake['delivery_id']}]"
        self.assertIn('ready', self.consume(host, 'answer', delivery)['context'])
        self.assertNotIn('stalled_alert', Queries(self.root).run_show(run))
        rows = read()['decisions']
        self.assertIn('route_refresh', [r['kind'] for r in rows])
        # A legacy pointer must not jump over session cleanup, even with the same claim.
        rows[ended['revision']]['host_approval_wait_retained'] = {'original_approval_revision': expired['revision']}
        self.assertIsNone(stalled_receipt(rows, 'A', result))

    def test_earlier_once_receipt_cannot_clear_a_later_timeout(self):
        host, _ = self.host()
        read = self.start_continuation(host)
        self.finish_approval(host, 'first', 'deny')
        self.approval_start(host, 'prior', 'ok', 'custom_approval_tool')
        self.fire(host, 'post_approval_response', turn_id='prior', tool_call_id='ok', choice='once')
        self.fire(host, 'post_tool_call', turn_id='prior', tool_call_id='ok', tool_name='custom_approval_tool',
                  args={'operation': 'fixture'}, status='ok')
        self.finish_approval(host, 'later', 'timeout')
        blocked = read()
        self.fire(host, 'post_llm_call', turn_id='prior', user_message='late finish')
        self.assertEqual(read(), blocked)
        self.assertEqual(get_run(RunViews(self.root), blocked['run_id'], {}).wait_cause, 'host_approval_timeout')
        self.assertEqual(len(host.sent), 1)

    def test_release_result_remains_owned_by_external_delivery(self):
        case = external.ExternalResultTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.case.observe_ready()
        recovery = external.Continuation(case.case.service, case.case.deliver).recovery
        self.assertIsNone(recovery.approval_scope(case.case.service.bound_run(case.case.caller), case.case.caller))
        case.detach()
        case.check('paused_ghost', 'external_result_unconsumed', 'session_ended')

    def test_native_emitters_drive_registered_callbacks(self):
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
                self.approval_start(host, 'native', 'approval', 'patch', request=False)
                approval_context._fire_approval_hook('pre_approval_request', session_key='route')
                approval_context._fire_approval_hook('post_approval_response', session_key='route', choice='timeout')
            finally:
                approval_context.reset_current_observability_context(tokens)
        self.fire(host, 'post_tool_call', turn_id='native', tool_call_id='approval', tool_name='patch', status='error')
        self.assertEqual(read()['decisions'][-1]['stalled_alert']['outcome'], 'timeout')
        with patch('evolis.core.continuation_recovery.time', return_value=10**12):
            self.supervisor._wake(read())
        self.assertEqual(len(host.sent), 1)

    def test_execute_code_native_timeout_deduplicates_and_survives_session_end(self):
        host, _ = self.host()
        read = self.start_continuation(host)
        token = host.sent[-1][0]
        self.assertIn('context', self.consume(host, 'code-turn', token))
        facts = dict(turn_id='code-turn', tool_call_id='code-call', tool_name='execute_code')
        result = dict(status='error', error='BLOCKED: execute_code script timed out without user response.',
                      tool_calls_made=0, duration_seconds=0, user_summary='No answer within 5 minutes')
        self.assertEqual(approval_block('execute_code', json.dumps(result)), 'timeout')
        for altered in ({'output': json.dumps(result)}, {'tool_calls_made': True}, {'duration_seconds': 0.001},
                        {'error': f"RuntimeError: {result['error']}"}, {'user_summary': ''}):
            self.assertIsNone(approval_block('execute_code', {**result, **altered}))
        self.assertIsNone(approval_block('terminal', result))
        for text, outcome in (('BLOCKED: execute_code script denied by user.', 'denied'),
                              ('BLOCKED: Failed to send execute_code approval request to user. Do NOT retry.',
                               'notify_failed')):
            self.assertEqual(approval_block('execute_code', {**result, 'error': text}), outcome)
        self.approval_start(host, 'code-turn', 'code-call', 'execute_code', request=False)
        self.fire(host, 'post_tool_call', **facts, result=json.dumps(result), status='error',
                  args={'code': 'private fixture marker'})
        blocked = read()
        self.fire(host, 'post_approval_response', **facts, pattern_key='execute_code', choice='timeout')
        self.fire(host, 'post_tool_call', **facts, result=result, status='error')
        self.fire(host, 'post_llm_call', turn_id='code-turn', user_message=token)
        self.assertEqual(read(), blocked)
        self.assertEqual(len(host.sent), 1)
        self.assertNotIn('private fixture marker', json.dumps(blocked))
        self.fire(host, 'on_session_finalize', reason='ended')
        shown = Queries(self.root).run_show(blocked['run_id'])
        self.assertEqual(shown['control_state'], 'session_ended')
        self.assertEqual(shown['execution_reason'], 'hermes_host_approval_blocked')
        self.assertEqual(shown['stalled_alert']['outcome'], 'timeout')
        self.assertIs(shown['stalled_alert']['executed'], False)
        self.assertIs(shown['stalled_alert']['fresh_permission_required'], True)
        views = RunViews(self.root, profile='evolis')
        self.addCleanup(stop_index, self.root)
        refresh(self.root, project_indexed_run, safe_identifier)
        detail = get_run(views, blocked['run_id'], {})
        for params in ({}, {'view': 'workbench'}, {'view': 'lite'}):
            row, = list_runs(views, params).items
            self.assertEqual((row.activity, row.status_label), ('awaiting_human', shown['display_status']))
            self.assertEqual(row.status_label, detail.status_label)
            self.assertFalse(row.answerable)
        self.assertEqual(detail.wait_cause, 'host_approval_timeout')

    def test_execute_code_late_native_result_cannot_block_new_stop_generation(self):
        host, _ = self.host()
        read = self.start_continuation(host)
        self.approval_start(host, 'old', 'code', 'execute_code', request=False)
        store, run_id = RunStore(self.root), read()['run_id']
        store.set_execution(run_id, allowed=False)
        store.set_execution(run_id, allowed=True)
        current = read()
        self.fire(host, 'pre_approval_request', turn_id='old', tool_call_id='code', pattern_key='execute_code')
        self.fire(host, 'post_approval_response', turn_id='old', tool_call_id='code',
                  pattern_key='execute_code', choice='timeout')
        self.fire(host, 'post_tool_call', turn_id='old', tool_call_id='code', tool_name='execute_code', status='error')
        self.assertEqual(read(), current)
