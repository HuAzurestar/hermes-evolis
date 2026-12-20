"""Reconcile a detached release wait without contacting GitHub or a live Gateway."""

import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import test_external_wake_cli as loopback
import test_promotion_await as promotion

from evolis.adapters.hermes.external_await_observation import local_wake_outcome
from evolis.adapters.hermes.external_wake_cli import resume_local_session
from evolis.core.assets.asset_install import CAPABILITIES
from evolis.core.continuation import Continuation
from evolis.core.continuation_external import pending_release
from evolis.core.continuation_state import ExecutionObservation, StateReconciler
from evolis.core.query import Queries
from evolis.core.run_events import read_observations, record_delivery


class ExternalResultTests(unittest.TestCase):
    def setUp(self):
        case = promotion.PromotionAwaitTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.case = case
        self.query = Queries(case.root)
        self.gateway = Mock(return_value={'status': 'scheduled', 'reason': 'gateway_admitted'})
        case.external.resume = self.gateway
        self.op = case.arm(promotion.READY_CI)

    def check(self, state, reason, control='active'):
        before = self.case.read()
        detail = self.query.run_show(self.case.rid)
        listed, = self.query.run_list()['runs']
        for view in (detail, listed):
            actual = view['execution_state'], view['execution_reason'], view['control_state']
            if actual != (state, reason, control):
                self.fail(f'Expected {(state, reason, control)}, observed {actual}')
            if view['revision'] != before['revision'] or view['display_status'] != detail['display_status']:
                self.fail('Inconsistent list and detail views')
        if before != self.case.read():
            self.fail('Reading state changed the Run')
        return detail['display_status']

    def detach(self):
        self.case.service.finalize_session(self.case.caller.session_id, reason='ws_orphan_reap')

    def reconnect(self):
        case = self.case
        case.service.run(case.caller, {'run_id': case.rid}, CAPABILITIES)

    def lease(self):
        self.query.state_observer = lambda run: ExecutionObservation(
            run['run_id'], run['revision'], 'owner', 'leased', 'lease', datetime.now(timezone.utc) + timedelta(hours=1))

    def test_wait_and_detached_result_are_not_session_failure_or_recovery(self):
        self.check('awaiting', 'outstanding_operation')
        self.detach()
        if '等待' not in self.check('awaiting', 'outstanding_operation', 'session_ended'):
            self.fail('Session cleanup hid the outstanding wait')
        self.case.observe_ready()
        if '待消费' not in self.check('paused_ghost', 'external_result_unconsumed', 'session_ended'):
            self.fail('Session cleanup hid the available result')
        self.gateway.assert_called_once()
        self.case.deliver.assert_not_called()
        self.reconnect()
        self.lease()
        self.check('paused_ghost', 'external_result_unconsumed')

    def test_native_acceptance_does_not_prove_consumption_or_grant_execution(self):
        case = self.case
        case.observe_ready()
        self.lease()
        self.check('paused_ghost', 'external_result_unconsumed')
        case.now += 600
        case.external.sweep()
        case.deliver.assert_called_once()
        token = case.deliver.call_args.args[0]
        handler = Continuation(case.service, case.deliver)
        response = handler.consume(case.caller, 'fresh', token)
        if not response or 'ci_passed' not in response['context']:
            self.fail('The original wake is not consumable')
        self.query.state_observer = None
        self.check('paused_ghost', 'no_execution_lease')
        self.lease()
        self.check('active', 'execution_lease')
        handler.consume(case.caller, 'duplicate', token)
        case.external.sweep()
        case.deliver.assert_called_once()
        events = read_observations(case.service.store, case.read())
        if sum(e['kind'] == 'delivery_consumed' for e in events) != 1:
            self.fail('Expected exactly one consumption')

    def test_gateway_admission_survives_restart_and_route_refresh_without_second_sender(self):
        case = self.case
        self.detach()
        case.observe_ready()
        self.gateway.assert_called_once()
        case.external.close()
        case.external = case.host()
        case.external.resume = self.gateway
        case.now += 600
        case.external.sweep()
        self.reconnect()
        case.now += 600
        case.external.sweep()
        attempts = self.gateway.call_count, case.deliver.call_count
        if attempts != (1, 0):
            self.fail(f'Expected one Gateway and zero native sends; saw {attempts}')
        self.check('paused_ghost', 'external_result_unconsumed')
        token = self.gateway.call_args.args[-1]
        handler = Continuation(case.service, case.deliver)
        response = handler.consume(case.caller, 'fresh', token)
        if not response or 'ci_passed' not in response['context']:
            self.fail('The original wake is not consumable')
        self.check('paused_ghost', 'no_execution_lease')

    def test_confirmed_gateway_admission_is_durable_before_attempt_telemetry(self):
        case = self.case
        self.detach()
        with patch.object(case.external.wake_state, 'record', side_effect=OSError('lost attempt log')):
            case.observe_ready()
        snap = case.read()
        finish = snap['decisions'][-1]
        events = read_observations(case.service.store, snap)
        matching = [event for event in events if event.get('delivery_id') == finish['delivery_id']]
        if [event['kind'] for event in matching] != ['delivery_accepted']:
            self.fail('Expected only an acceptance receipt for this delivery, not consumption')
        if any(matching[0][key] != finish[key] for key in ('binding_id', 'task_name')):
            self.fail('Acceptance attributed to the wrong owner')
        case.now += 600
        case.external.sweep()
        self.gateway.assert_called_once()
        case.deliver.assert_not_called()
        self.check('paused_ghost', 'external_result_unconsumed', 'session_ended')

    def test_unconfirmed_gateway_response_is_not_acceptance(self):
        self.detach()
        self.gateway.return_value = {'status': 'uncertain', 'reason': 'gateway_admission_unconfirmed'}
        self.case.observe_ready()
        self.gateway.assert_called_once()
        self.case.deliver.assert_not_called()
        if any(event['kind'] in ('delivery_accepted', 'delivery_consumed')
               for event in read_observations(self.case.service.store, self.case.read())):
            self.fail('Unconfirmed Gateway response became acceptance or consumption')
        self.check('paused_ghost', 'external_result_unconsumed', 'session_ended')

    def test_manual_readback_supersedes_unconsumed_token_even_after_late_duplicate(self):
        case = self.case
        case.observe_ready()
        finish = case.read()['decisions'][-1]
        self.lease()
        self.check('paused_ghost', 'external_result_unconsumed')
        with (patch('evolis.core.task_tools.bound_worktree', return_value=case.root),
              patch.object(promotion.release_promotion, 'execute', return_value={'ready': False}) as execute):
            promotion.dispatch_task_tool(case.service, case.caller, promotion.TASK, promotion.TOOL, {},
                                         turn_id='manual', external=case.external)
        execute.assert_called_once()
        self.check('active', 'execution_lease')
        case.service.store.commit(case.rid, expected_revision=case.read()['revision'], task_states={}, decision=finish)
        self.check('active', 'execution_lease')
        handler = Continuation(case.service, case.deliver)
        if 'ci_passed' in str(handler.consume(case.caller, 'late', case.deliver.call_args.args[0])):
            self.fail('Replayed completion revived an obsolete token')

    def test_foreign_and_out_of_order_consumption_do_not_mask_pending_result(self):
        case = self.case
        case.observe_ready()
        snap = case.read()
        finish = snap['decisions'][-1]
        offer = dict(candidate=finish, delivery_id=finish['delivery_id'])
        earlier = dict(snap, revision=snap['revision'] - 1)
        record_delivery(case.service.store, earlier, offer, 'delivery_consumed', 'old')
        self.lease()
        self.check('paused_ghost', 'external_result_unconsumed')

    def test_unrelated_delivery_and_unavailable_observations_never_prove_recovery(self):
        case = self.case
        case.observe_ready()
        snap = case.read()
        finish = snap['decisions'][-1]
        offer = dict(candidate=dict(finish, binding_id='earlier'), delivery_id=finish['delivery_id'])
        record_delivery(case.service.store, snap, offer, 'delivery_consumed', 'foreign')
        self.lease()
        self.check('paused_ghost', 'external_result_unconsumed')
        with patch('evolis.core.query.read_delivery_observations', side_effect=OSError('offline')):
            self.check('paused_ghost', 'external_result_pending_readback')
        self.check('paused_ghost', 'external_result_unconsumed')
        case.deliver.assert_called_once()

    def test_late_tool_receipt_from_before_wait_is_not_a_readback(self):
        case = self.case
        case.observe_ready()
        snap = case.read()
        original = next(row for row in snap['decisions'] if row['kind'] == 'task_tool_finished')
        case.service.store.commit(case.rid, expected_revision=snap['revision'], task_states={}, decision=original)
        self.lease()
        self.check('paused_ghost', 'external_result_unconsumed')
        token = case.deliver.call_args.args[0]
        reply = Continuation(case.service, case.deliver).consume(case.caller, 'fresh', token)
        if not reply or 'ci_passed' not in reply['context']:
            self.fail('A late tool receipt suppressed the current delivery')
        self.check('active', 'execution_lease')
        case.external.sweep()
        case.deliver.assert_called_once()

    def test_admission_without_consumption_warns_once_and_does_not_resubmit(self):
        case = self.case
        self.detach()
        case.observe_ready()
        snap = case.read()
        logger = 'evolis.adapters.hermes.external_await_observation'
        with self.assertNoLogs(logger, 'WARNING'):
            case.external.sweep()
        with (patch(logger + '.datetime', wraps=datetime) as clock, self.assertLogs(logger, 'WARNING') as logs):
            clock.now.return_value = datetime.now(timezone.utc) + timedelta(minutes=5)
            case.now += 300
            case.external.sweep()
            case.external.sweep()
        if len(logs.output) != 1 or 'external_result_unconsumed' not in logs.output[0]:
            self.fail('Missing or repeated consumption warning')
        if case.rid not in logs.output[0] or snap['decisions'][-1]['delivery_id'] in logs.output[0]:
            self.fail('Missing Run identity or exposed delivery token')
        if case.read() != snap:
            self.fail('Observation changed the Run')
        self.gateway.assert_called_once()
        self.reconnect()
        token = self.gateway.call_args.args[-1]
        reply = Continuation(case.service, case.deliver).consume(case.caller, 'fresh', token)
        if not reply or 'ci_passed' not in reply['context']:
            self.fail('The warning revoked a valid delivery')
        with self.assertNoLogs(logger, 'WARNING'):
            case.external.sweep()
        self.check('paused_ghost', 'no_execution_lease')

    def test_foreign_receipt_cannot_turn_uncertainty_into_success(self):
        case = self.case
        self.detach()
        case.observe_ready()
        snap = case.read()
        finish = snap['decisions'][-1]
        did = finish['delivery_id']
        offer = dict(candidate=dict(finish, binding_id='foreign'), delivery_id=did)
        record_delivery(case.service.store, snap, offer, 'delivery_consumed', 'other')
        receipt = dict(status='uncertain', reason='gateway_admission_unconfirmed')
        if local_wake_outcome(case.service.store, snap, did, receipt) != (False, receipt['reason']):
            self.fail('Foreign receipt established consumption')
        with self.assertLogs('evolis.adapters.hermes.external_await_observation', 'WARNING') as logs:
            case.external.sweep()
        if 'external_wake_receipt_mismatch' not in logs.output[0]:
            self.fail('Conflicting receipt was not flagged')
        self.gateway.assert_called_once()
        self.check('paused_ghost', 'external_result_unconsumed', 'session_ended')

    def test_stale_scope_and_previous_snapshot_cannot_confer_consumption(self):
        case = self.case
        case.observe_ready()
        snapshot = case.read()
        result = pending_release(snapshot, promotion.TASK)
        if not result:
            self.fail('Missing pending result')
        self.detach()
        current = case.read()
        projection = StateReconciler.project(current, delivery=(result, True))
        if projection.reason != 'external_result_pending_readback':
            self.fail('Earlier snapshot established consumption')
        for field in ('binding_id', 'session_id', 'claim_id', 'stop_revision', 'target', 'operation_id'):
            with self.subTest(field=field):
                changed = case.read()
                changed['decisions'][-2][field] = 'foreign'
                if pending_release(changed, promotion.TASK):
                    self.fail(f'Accepted conflicting {field}')

    def test_host_approval_and_pause_take_precedence_over_pending_result(self):
        case = self.case
        case.observe_ready()
        self.query.state_observer = lambda run: ExecutionObservation(
            run['run_id'], run['revision'], 'owner', 'approval_pending')
        self.check('needs_human', 'host_approval_pending')
        snap = case.read()
        snap['control']['execution_allowed'] = False
        if StateReconciler.project(snap).reason != 'operator_paused':
            self.fail('Pending result overrode operator pause')

    def test_new_cd_result_wins_over_late_ci_events_and_stale_lease(self):
        case = self.case
        case.observe_ready()
        ci = case.read()['decisions'][-1]
        case.arm(promotion.FIXED_CD)
        case.pull.update(state='closed', merged=True, merge_commit_sha=promotion.MERGE)
        case.runs = [dict(id=99, run_attempt=1, head_sha=promotion.MERGE, head_branch='develop', event='push',
                          status='completed', conclusion='success')]
        with patch('evolis.adapters.hermes.promotion_await.ReleaseObserver',
                   side_effect=lambda kind: promotion.ReleaseObserver(kind, case.api)):
            case.external.sweep()
        current = case.read()
        cd = current['decisions'][-1]
        if cd.get('result', {}).get('cause') != 'cd_passed':
            self.fail('Missing second completion')
        self.check('paused_ghost', 'external_result_unconsumed')
        for late in (self.op, ci):
            case.service.store.commit(case.rid, expected_revision=case.read()['revision'],
                                      task_states={}, decision=late)
        result = pending_release(case.read(), promotion.TASK)
        if not result or result.delivery_id != cd['delivery_id']:
            self.fail('Late CI event displaced CD')
        offer = dict(candidate=cd, delivery_id=cd['delivery_id'])
        record_delivery(case.service.store, case.read(), offer, 'delivery_consumed', 'fresh')
        self.query.state_observer = lambda run: ExecutionObservation(
            run['run_id'], current['revision'], 'owner', 'leased', 'lease',
            datetime.now(timezone.utc) + timedelta(hours=1))
        self.check('paused_ghost', 'no_execution_lease')
        self.lease()
        self.check('active', 'execution_lease')


@unittest.skipUnless(os.name == 'posix' and hasattr(os, 'O_NOFOLLOW'), 'requires POSIX wake locks')
class LoopbackReleaseTests(unittest.TestCase):
    def test_single_gateway_submission_across_reconnect_and_restart(self):
        # Share the isolated Profile across the real dispatcher and the local WebSocket fixture.
        server = loopback.ExternalWakeCliTests()
        self.addCleanup(server.doCleanups)
        server.setUp()
        case = promotion.PromotionAwaitTests()
        self.addCleanup(case.doCleanups)
        caller = promotion.Caller(loopback.SID, f'agent:tester:local:dm:{loopback.SID}')
        directory = Mock()
        directory.name = str(server.home)
        with (patch.object(promotion, 'TemporaryDirectory', return_value=directory),
              patch.object(promotion, 'Caller', return_value=caller)):
            case.setUp()
        case.external.resume = resume_local_session
        case.arm(promotion.READY_CI)
        case.service.finalize_session(caller.session_id, reason='ws_orphan_reap')
        case.observe_ready()
        detail = Queries(server.home).run_show(case.rid)
        if detail['execution_reason'] != 'external_result_unconsumed':
            self.fail('Gateway acceptance was confused with consumption')
        case.external.close()
        case.external = case.host()
        case.external.resume = resume_local_session
        case.now += 600
        case.external.sweep()
        case.service.run(caller, {'run_id': case.rid}, CAPABILITIES)
        case.now += 600
        case.external.sweep()
        case.deliver.assert_not_called()
        methods = [method for method, _ in server.calls]
        if methods != ['session.resume', 'prompt.submit', 'prompt.receipt']:
            self.fail(f'Expected one confirmed Gateway submission, got {methods}')
        token = server.calls[1][1]['text']
        reply = Continuation(case.service, case.deliver).consume(caller, 'later', token)
        if not reply or 'ci_passed' not in reply['context']:
            self.fail('Confirmed delivery no longer consumable on the original session')
        if Queries(server.home).run_show(case.rid)['execution_reason'] != 'no_execution_lease':
            self.fail('Consumption alone was mistaken for an active lease')
