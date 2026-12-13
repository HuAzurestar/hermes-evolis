"""Isolated Run and native outbox. Only provider inputs and the Hermes peer are fixtures."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_external_wake_cli as ws
import test_promotion_await as promotion

from evolis.adapters.hermes.external_await import ExternalAwait, external_candidate
from evolis.adapters.hermes.external_wake_cli import resume_local_session
from evolis.adapters.hermes.promotion_await import release_delivery_id
from evolis.connectors.github.ci_observer import GitHubReadError
from evolis.connectors.github.release_observer import READY_CI, READY_TITLE, ReleaseObserver
from evolis.core.await_engine import AwaitStore
from evolis.core.continuation import PREFIX, Continuation
from evolis.core.continuation_handoff import binding_epoch
from evolis.core.run_events import read_observations, record_delivery
from evolis.core.session_binding import Caller
from evolis.gateway import GatewayClient, GitHubRead, HermesWake, Owner, Submission

ISSUE = 'https://tracker.example/multica/demo/issues/TEST-1'


def current(run, finish):
    return external_candidate(run, finish['task_name']) == finish


@contextmanager
def fails_with(error, reason=None):
    try:
        yield
    except error as exc:
        if reason is not None and str(exc) != reason:
            raise AssertionError(f'Unexpected failure: {exc}') from exc
    else:
        raise AssertionError(f'Expected {error.__name__}')


class GatewayCase(unittest.TestCase):
    def setUp(self):
        self.case = promotion.PromotionAwaitTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.enroll('main')

    def enroll(self, profile):
        case = self.case
        self.start = case.arm(READY_CI)
        self.key = self.start['operation_id']
        self.did = release_delivery_id(self.start)
        self.message = f'{PREFIX}{self.did}]'
        self.owner = Owner(profile, ISSUE, case.rid, promotion.TASK, self.start['claim_id'], self.start['binding_id'],
                           binding_epoch(case.read()))
        self.client = GatewayClient(case.root)
        self.client.watch(self.key, self.did, owner=self.owner)
        self.local = Mock(return_value={'status': 'uncertain'})
        self.connect()

    def connect(self):
        case = self.case
        self.wake = HermesWake(self.client, self.key, current=current, inject=case.deliver, resume=self.local)
        case.external.close()
        case.external = ExternalAwait(case.service, self.wake.deliver, lambda: True,
                                      resume=self.wake.resume, clock=lambda: case.now)
        self.addCleanup(case.external.close)

    def restart(self):
        case = self.case
        case.external.close()
        self.client = GatewayClient(case.root)
        self.connect()
        case.now += 600

    def consume(self, cause='ci_passed'):
        case = self.case
        recipient = Continuation(case.service, case.deliver)
        result = recipient.consume(case.caller, 'wake', self.message)
        if not result or cause not in result.get('context', ''):
            self.fail(f'Original Run did not consume {cause}: {result}')
        again = recipient.consume(case.caller, 'later', self.message)
        if not again or again.get('action') != 'block':
            self.fail('Delivery replay was accepted')
        consumed = [row for row in read_observations(case.service.store, case.read())
                    if row['kind'] == 'delivery_consumed']
        if [row['delivery_id'] for row in consumed] != [self.did]:
            self.fail('Expected exactly one receipt for the original delivery')
        self.restart()
        result = self.client.reconcile(self.key)
        if result.state != 'CONSUMED' or self.client.pending() or result.events.count('CONSUMED') != 1:
            self.fail(f'Lost or duplicated consumption across restart: {result}')


class DeliveryTests(GatewayCase):
    def test_required_owner_frozen_links_no_route_or_payload(self):
        view = self.client.watch(self.key, self.did, owner=self.owner)
        if (view.events, view.run_path, view.owner.issue_url) != (('WAITING',), f'/p/main/runs/{self.case.rid}', ISSUE):
            self.fail('Missing linked single intent')
        for values in ({'binding_epoch': 2}, {'claim_id': ' '}, {'binding_id': 'other'}, {'issue_url': ISSUE + '?k=x'},
                       {'issue_url': ISSUE + '2'}, {'issue_url': 'https://user:pw@tracker.example/issues/1'}):
            with self.subTest(values=values), fails_with(ValueError):
                self.client.watch(self.key, self.did, owner=replace(self.owner, **values))
        with fails_with(ValueError):
            self.client.watch(self.key, self.did, owner=Mock())
        self.case.observe_ready()
        with self.client.ledger.db.connect() as db:
            stored = str(db.execute('SELECT * FROM gateway_operations').fetchall())
        projection = str(asdict(self.client.reconcile(self.key)))
        if any(s in stored + projection for s in ('session_key', 'agent:main:', PREFIX, 'evidence_summary')):
            self.fail('Private routing or provider payload escaped')

    def test_wait_restart_admission_is_not_consumption(self):
        case = self.case
        case.runs = [case.ci_run(11, READY_TITLE, 'in_progress', None)]
        with patch('evolis.adapters.hermes.promotion_await.ReleaseObserver',
                   side_effect=lambda kind: ReleaseObserver(kind, case.api)):
            case.external.sweep()
        journal = AwaitStore.for_profile(case.root)
        before = journal.read(self.key)
        self.restart()
        if self.client.pending() != (self.key,) or self.client.reconcile(self.key).state != 'WAITING':
            self.fail('Lost original wait')
        case.observe_ready()
        after = journal.read(self.key)
        if before.started_at != after.started_at or before.identity != after.identity or journal.pending_wakes():
            self.fail('Restart changed attempt, budget or handoff')
        self.restart()
        case.external.sweep()
        case.deliver.assert_called_once_with(self.message, session_key=case.caller.session_key)
        if self.client.reconcile(self.key).state != 'ADMITTED':
            self.fail('Journal ACK or admission counted as consumption')
        self.consume()

    def test_lost_reply_no_second_route_even_after_restart(self):
        self.case.deliver.side_effect = TimeoutError('lost after submit')
        self.case.observe_ready()
        self.restart()
        self.case.external.sweep()
        self.case.deliver.assert_called_once()
        self.local.assert_not_called()
        if self.client.reconcile(self.key).state != 'OUTCOME_UNKNOWN':
            self.fail('Ambiguous write was not retained')
        self.consume()

    def test_process_exit_before_admission_persistence(self):
        self.case.deliver.side_effect = SystemExit
        with fails_with(SystemExit):
            self.case.observe_ready()
        self.restart()
        self.case.external.sweep()
        self.case.deliver.assert_called_once()
        if self.client.reconcile(self.key).events != ('WAITING', 'READY', 'SUBMIT_INTENT'):
            self.fail('Crash lost the durable pre-send fence')
        self.consume()

    def test_rejected_never_falls_back(self):
        self.case.deliver.return_value = False
        self.case.observe_ready()
        self.restart()
        self.case.external.sweep()
        self.local.assert_not_called()
        self.case.deliver.assert_called_once()
        if self.client.reconcile(self.key).state != 'REJECTED':
            self.fail('Explicit refusal lost')

    def ready_without_dispatch(self):
        with patch.object(AwaitStore, 'acknowledge_wake', side_effect=OSError('exit before ACK')):
            self.case.observe_ready()
        self.case.deliver.assert_not_called()
        if self.client.reconcile(self.key).state != 'READY':
            self.fail('Run handoff not recovered')

    def test_concurrent_reservation_and_crash_before_ack(self):
        self.ready_without_dispatch()
        send = Mock(return_value=Submission.ADMITTED)

        def race(_):
            return GatewayClient(self.case.root).dispatch(self.key, self.message, current=current, submit=send)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(race, range(8)))
        send.assert_called_once()
        self.restart()
        self.case.external.sweep()
        self.case.deliver.assert_not_called()
        self.consume()

    def test_stop_after_ready_blocks_submission(self):
        self.ready_without_dispatch()
        case = self.case
        case.service.store.set_execution(case.rid, allowed=False, expected_revision=case.read()['revision'])
        self.restart()
        self.wake.deliver(self.message, session_key=case.caller.session_key)
        case.deliver.assert_not_called()
        if self.client.reconcile(self.key).state != 'FENCED':
            self.fail('Stale generation remained executable')

    def test_wrong_offer_and_wrong_binding_cannot_confirm(self):
        self.ready_without_dispatch()
        with fails_with(ValueError):
            self.wake.deliver(self.message + ' extra', session_key=self.case.caller.session_key)
        self.wake.deliver(self.message, session_key='other')
        self.case.deliver.assert_not_called()
        offer = dict(delivery_id=self.did, candidate=dict(binding_id='stale', task_name=promotion.TASK))
        record_delivery(self.case.service.store, self.case.read(), offer, 'delivery_consumed', 'other')
        if self.client.reconcile(self.key).state != 'FENCED':
            self.fail('Unrelated receipt should quarantine the delivery')

    def test_lost_run_commit_does_not_admit_from_engine_alone(self):
        case = self.case
        with patch.object(case.service.store, 'commit', side_effect=OSError('lost CAS')):
            case.observe_ready()
        if not AwaitStore.for_profile(case.root).pending_wakes():
            self.fail('Missing terminal engine outbox')
        self.wake.deliver(self.message, session_key=case.caller.session_key)
        case.deliver.assert_not_called()
        self.restart()
        with patch.object(ReleaseObserver, 'observe', side_effect=AssertionError('provider replay')):
            case.external.sweep()
        case.deliver.assert_called_once()
        self.consume()

    def test_stop_before_reserved_send(self):
        self.ready_without_dispatch()
        case = self.case
        send = Mock(return_value=Submission.ADMITTED)

        def stop(run, finish):
            case.service.store.set_execution(case.rid, allowed=False, expected_revision=run['revision'])
            return current(run, finish)

        view = self.client.dispatch(self.key, self.message, current=stop, submit=send)
        if view.events[-2:] != ('SUBMIT_INTENT', 'FENCED') or view.state != 'FENCED' or self.client.pending():
            self.fail(f'Stopped reservation leaked: {view.events}')
        self.restart()
        self.case.external.sweep()
        send.assert_not_called()
        case.deliver.assert_not_called()
        self.check_terminal('FENCED')

    def check_terminal(self, expected):
        self.restart()
        view = self.client.reconcile(self.key)
        if view.state != expected or self.client.pending() or view.events.count(expected) != 1:
            self.fail(f'Expected a single terminal {expected}, got {view.events}')
        send = Mock(return_value=Submission.ADMITTED)
        if self.client.dispatch(self.key, self.message, current=current, submit=send) != view:
            self.fail('Restart or retry changed the terminal projection')
        send.assert_not_called()
        if self.client.ledger.advance(self.key, 'ADMITTED'):
            self.fail('Late admission reopened a terminal delivery')

    def admitted(self):
        self.case.observe_ready()
        events = read_observations(self.case.service.store, self.case.read())
        if not any(e['kind'] == 'delivery_accepted' and e.get('delivery_id') == self.did for e in events):
            self.fail('Missing original admission receipt')
        if self.client.reconcile(self.key).state != 'ADMITTED':
            self.fail('Expected admission before owner change')

    def test_stop_after_admission_fences_despite_accepted_receipt(self):
        self.admitted()
        case = self.case
        case.service.store.set_execution(case.rid, allowed=False, expected_revision=case.read()['revision'])
        self.check_terminal('FENCED')

    def test_cancel_after_admission_fences_despite_accepted_receipt(self):
        self.admitted()
        self.case.service.store.cancel(self.case.rid, expected_revision=self.case.read()['revision'])
        self.check_terminal('FENCED')

    def test_takeover_after_unknown_fences_late_acceptance(self):
        self.case.deliver.side_effect = TimeoutError
        self.case.observe_ready()
        self.record('delivery_accepted', self.start['origin_turn_id'])
        self.case.service.takeover(self.case.rid, 'successor', expected_revision=self.case.read()['revision'])
        self.check_terminal('FENCED')

    def record(self, kind, turn, *, snapshot=None, **fields):
        offer = {'delivery_id': self.did, 'candidate': {**self.start, **fields}}
        if not record_delivery(self.case.service.store, snapshot or self.case.read(), offer, kind, turn):
            self.fail('Receipt was not written')

    def test_unknown_quarantines_mismatched_binding(self):
        self.case.deliver.side_effect = TimeoutError
        self.case.observe_ready()
        if self.client.reconcile(self.key).state != 'OUTCOME_UNKNOWN':
            self.fail('Expected an uncertain submit')
        self.record('delivery_consumed', 'other', binding_id='stale')
        self.check_terminal('FENCED')

    def test_admitted_quarantines_wrong_task(self):
        self.admitted()
        self.record('delivery_consumed', 'other', task_name='review')
        self.check_terminal('FENCED')

    def test_admitted_quarantines_stale_revision(self):
        before_finish = self.case.read()
        self.admitted()
        self.record('delivery_consumed', 'other', snapshot=before_finish)
        self.check_terminal('FENCED')

    def test_admitted_quarantines_origin_turn_consumption(self):
        self.admitted()
        self.record('delivery_consumed', self.start['origin_turn_id'])
        self.check_terminal('FENCED')

    def test_consumption_before_stop_survives_delayed_reconciliation(self):
        self.admitted()
        case = self.case
        Continuation(case.service, case.deliver).consume(case.caller, 'wake', self.message)
        case.service.store.set_execution(case.rid, allowed=False, expected_revision=case.read()['revision'])
        self.check_terminal('CONSUMED')

    def test_rejection_before_cancel_survives_delayed_reconciliation(self):
        self.admitted()
        self.record('delivery_rejected', 'other')
        self.case.service.store.cancel(self.case.rid, expected_revision=self.case.read()['revision'])
        self.check_terminal('REJECTED')

    def test_late_admission_cannot_overwrite_consumed(self):
        self.ready_without_dispatch()

        def submit(_binding, token):
            Continuation(self.case.service, self.case.deliver).consume(self.case.caller, 'early', token)
            GatewayClient(self.case.root).reconcile(self.key)
            return Submission.ADMITTED

        view = self.client.dispatch(self.key, self.message, current=current, submit=submit)
        if view.state != 'CONSUMED' or 'ADMITTED' in view.events:
            self.fail('Late confirmation regressed terminal state')


@unittest.skipIf(getattr(ws.ExternalWakeCliTests, '__unittest_skip__', False), 'needs POSIX Hermes attach')
class LoopbackTests(GatewayCase):
    def setUp(self):
        self.peer = ws.ExternalWakeCliTests()
        self.addCleanup(self.peer.doCleanups)
        self.peer.setUp()
        case = self.case = promotion.PromotionAwaitTests()
        self.addCleanup(case.doCleanups)
        temp = SimpleNamespace(name=self.peer.home, cleanup=lambda: None)
        with (patch.object(promotion, 'TemporaryDirectory', return_value=temp),
              patch.object(promotion, 'Caller', return_value=Caller(ws.SID, 'agent:tester:local:dm:test'))):
            case.setUp()
        self.enroll('tester')
        self.local = Mock(side_effect=resume_local_session)
        self.connect()
        case.service.finalize_session(ws.SID)

    def check_peer(self, expected, cause='ci_passed'):
        self.restart()
        self.case.external.sweep()
        submits = [p['text'] for method, p in self.peer.calls if method == 'prompt.submit']
        if submits != [self.message] or self.client.reconcile(self.key).state != expected:
            self.fail(f'Expected one WS submission and {expected}: {self.client.reconcile(self.key)}')
        self.case.deliver.assert_not_called()
        self.consume(cause)

    def test_real_loopback_websocket_receipt(self):
        self.case.observe_ready()
        self.check_peer('ADMITTED')

    def test_real_loopback_lost_submit_reply(self):
        self.peer.drop_method = 'prompt.submit'
        self.case.observe_ready()
        self.check_peer('OUTCOME_UNKNOWN')


class ReadTests(unittest.TestCase):
    def test_only_pinned_public_get(self):
        read = GitHubRead(GitHubReadError)
        args = ['api', '--hostname', 'github.com', 'repos/team/repo/pulls/12']
        with patch('evolis.gateway.github.HTTPSConnection') as connect:
            for argv in (args + ['--method', 'POST'], args[:-1] + ['repos/team/../pulls/12'],
                         args[:-1] + ['repos/team/repo/issues'], ['api', '--hostname', 'example.org', args[-1]]):
                with fails_with(GitHubReadError, 'unsupported_read'):
                    read(argv, 2)
            connect.assert_not_called()
            reply = connect.return_value.getresponse.return_value.__enter__.return_value
            reply.status = 429
            with fails_with(GitHubReadError, 'rate_limited'):
                read(args, 2)
            reply.status = 200
            reply.getheader.return_value = '<next>; rel="next"'
            with fails_with(GitHubReadError, 'incomplete_workflow_history'):
                read(args, 2)
