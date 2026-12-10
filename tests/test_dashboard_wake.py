import json
import multiprocessing
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from evolis.asset_install import AssetManager, CAPABILITIES
from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from legacy_block_fixture import HistoricalClarify
from evolis.clarify import question_contract, retry_form
from evolis.continuation import detached_local
from evolis.dashboard_wake import ATTEMPT, RESERVED, WakeRetry, wake_diagnostics
from evolis.adapters.hermes.wake_state import LEASE_SECONDS, WAKE_MAX_SECONDS, WAKE_RETRY_SECONDS, WakeLease, WakeState
from evolis.run_events import read_observations, record_delivery
from evolis.session_binding import Caller, ControlDenied, SessionBinding, is_local_route


def _hold_profile_lease(root, ready):
    with WakeLease(root).tick() as held:
        ready.send(held)
        if held:
            sleep(25)


def _handoff_peer(root, channel):
    lease = WakeLease(root)
    state = WakeState(root)
    state.participate(lease.owner)
    channel.send(lease.owner)
    if channel.poll(5) and channel.recv() == 'try':
        with lease.tick() as held:
            channel.send((held, state.attempt('run', 'delivery', 'tui')))


class ProfileWakeStateTests(unittest.TestCase):
    def test_concurrent_fresh_heartbeat_survives_registration_and_handoff(self):
        with TemporaryDirectory() as root:
            state = WakeState(root)
            with state.connect() as db:
                db.executemany('INSERT INTO wake_peers VALUES (?, ?, ?, 0)',
                               [('fresh', os.getpid() + 1, 100.001), ('expired', os.getpid() + 2, 50)])
            with patch('evolis.adapters.hermes.wake_state.monotonic', return_value=100):
                state.participate('owner')
                state.needs_peer = True
                self.assertEqual(state.handoff(), ('fresh', os.getpid() + 1))
            with state.connect() as db:
                self.assertCountEqual(db.execute('SELECT owner FROM wake_peers').fetchall(), [('owner',), ('fresh',)])

    @unittest.skipUnless(os.name == 'posix', 'Profile lease uses POSIX flock')
    def test_refusal_hands_the_lease_to_a_peer_without_sharing_cooldown(self):
        ctx = multiprocessing.get_context('spawn')
        parent, peer = ctx.Pipe()
        with TemporaryDirectory() as root, parent, peer:
            lease = WakeLease(root)
            state = WakeState(root)
            child = ctx.Process(target=_handoff_peer, args=(root, peer))
            child.start()
            try:
                self.assertTrue(parent.poll(4))
                self.assertNotEqual(lease.owner, parent.recv())
                with lease.tick(handoff=state.handoff) as held:
                    self.assertTrue(held)
                    state.record('run', 'delivery', 'gateway', {'status': 'refused', 'next_retry_at': 200})
                with lease.tick() as held:
                    self.assertFalse(held)
                parent.send('try')
                self.assertTrue(parent.poll(4))
                self.assertEqual(parent.recv(), (True, {}))
            finally:
                child.join(2)
                if child.is_alive():
                    child.kill()
                    child.join(2)
                child.close()

    @unittest.skipUnless(os.name == 'posix', 'Profile lease uses POSIX flock')
    def test_three_processes_and_hard_owner_exit(self):
        ctx = multiprocessing.get_context('spawn')
        with TemporaryDirectory() as root:
            def start():
                receive, send = ctx.Pipe(duplex=False)
                self.addCleanup(receive.close)
                self.addCleanup(send.close)
                child = ctx.Process(target=_hold_profile_lease, args=(root, send))
                child.start()
                def stop():
                    if child.is_alive():
                        child.kill()
                    child.join(3)
                    child.close()
                self.addCleanup(stop)
                self.assertTrue(receive.poll(4))
                return child, receive.recv()

            owner, held = start()
            self.assertTrue(held)
            self.assertFalse(start()[1])
            self.assertFalse(start()[1])
            killed_at = monotonic()
            owner.kill()
            owner.join(3)
            self.assertFalse(owner.is_alive())
            sleep(LEASE_SECONDS)
            self.assertTrue(start()[1])
            self.assertLess(monotonic() - killed_at, 30)

    def test_request_is_idempotent_and_backoff_is_scoped(self):
        with TemporaryDirectory() as root:
            state = WakeState(root)
            run = {'run_id': 'run', 'revision': 7}
            state.enqueue(run, 'delivery', 'gateway')
            state.enqueue({**run, 'revision': 8}, 'delivery', 'gateway')
            self.assertEqual(WakeState(root).requests(), [('run', 'delivery', 'gateway')])
            for scope, deadline in [('gateway', 200), ('tui', 100)]:
                state.record('run', 'delivery', scope, {'next_retry_at': deadline})
            self.assertEqual(state.clear_stale(150), 1)
            self.assertEqual(state.attempt('run', 'delivery', 'gateway'), {'next_retry_at': 200})
            self.assertEqual(state.attempt('run', 'delivery', 'tui'), {})


class DashboardWakeTests(unittest.TestCase):
    def test_native_refusal_does_not_resume_live_tui_when_peer_is_available(self):
        from evolis.adapters.hermes.external_await import ExternalAwait
        self.fixture()
        owner = ExternalAwait(self.binding, self.deliver, self.available, resume=self.resume)
        with owner.wake_state.connect() as db:
            db.execute('INSERT INTO wake_peers VALUES (?, ?, ?, 0)', ('peer', os.getpid() + 1, monotonic()))
        before = self.read()
        self.assertTrue(owner.retry_clarify(self.wake, before))
        self.assertEqual(owner.wake_state.handoff(), ('peer', os.getpid() + 1))
        self.assertEqual(owner.wake_state.attempts(self.run_id)[0]['channel'], 'native')
        self.resume.assert_not_called()
        did = self.offer['delivery_id']
        binding = before['control']['binding']
        self.assertEqual(owner._deliver_external(before, binding, did, self.message, lambda _: True),
                         (False, 'native', 'native_refused'))
        self.resume.assert_not_called()

    def fixture(self, route='agent:main:local:dm:private-route'):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        AssetManager(root).mutate('add', 'math-paper')
        self.binding = SessionBinding(root)
        self.store = self.binding.store
        self.caller = Caller('private-session', route)
        workspace = {'worktree': str(root), 'repo_dir': str(root), 'base_sha': 'a' * 40}
        with patch('evolis.run_store.create_workspace', return_value=workspace):
            run = self.binding.run(self.caller, {'workflow_name': 'math-paper'}, CAPABILITIES)
        self.run_id = run['run_id']
        self.assertTrue(Checkout(self.binding, BUILTIN_ACCEPTANCE).submit(self.caller, 'intake', 'claim')['accepted'])
        clarify = HistoricalClarify(self.binding)
        normalized = [{'qid': 'q0', 'question': 'private-prompt', 'choices_offered': None, 'multi_select': False}]
        contract = question_contract(normalized)
        owner = clarify.capture(self.caller, 'origin-turn')
        clarify.register(self.caller, 'origin-turn', 'form-call', 'form-request', owner, contract, retry_form(normalized))
        self.assertEqual(self.read()['task_states']['intake'], 'B')
        clarify.resolved(self.caller, 'origin-turn', 'form-call', 'form-request', 'submitted')
        clarify.result(self.caller, 'origin-turn', 'form-call', json.dumps({'outcome': 'submitted', 'responses': [
            {'question': 'private-prompt', 'choices_offered': None, 'status': 'answered',
             'user_response': 'private-answer'}]}), contract)
        result = self.read()['decisions'][-1]
        self.assertEqual(result['reason'], 'sufficient')
        self.offer = {'delivery_id': uuid4().hex, 'origin_turn_id': result['turn_id'], 'session_id': self.caller.session_id,
                      'candidate': {k: result[k] for k in ('task_name', 'binding_id', 'claim_id', 'stop_revision')}}
        # Represents the parent application's committed receipt; no HTTP inputs
        # may supply the resolver's return value or its contents.
        self.commit({'kind': 'fixture_clarify_offer', 'offer': self.offer})
        self.deliver = Mock(return_value=False)
        self.resume = Mock(return_value={'status': 'disabled', 'reason': 'disabled'})
        self.available = Mock(return_value=True)
        self.now = 1000
        self.wake = WakeRetry(self.binding, pending=self.pending, deliver=self.deliver, available=self.available,
                              resume=self.resume, clock=lambda: self.now)

    @staticmethod
    def pending(snapshot, _observed):
        return next((d['offer'] for d in reversed(snapshot['decisions']) if d['kind'] == 'fixture_clarify_offer'), None)

    def read(self):
        return self.store.read(self.run_id)

    def commit(self, decision, **kw):
        return self.store.commit(self.run_id, expected_revision=self.read()['revision'],
                                 task_states={}, decision=decision, **kw)

    def retry(self):
        return self.wake.retry(self.run_id, expected_revision=self.read()['revision'])

    def consume(self):
        self.assertTrue(record_delivery(self.store, self.read(), self.offer, 'delivery_consumed', 'wake-turn'))

    @property
    def message(self):
        return '[Evolis continuation:' + self.offer['delivery_id'] + ']'

    def test_native_is_bound_to_original_route_and_acceptance_is_not_consumption(self):
        self.fixture()
        before = self.read()
        self.deliver.return_value = True
        self.assertTrue(self.wake.diagnostics(self.run_id)['retry_eligible'])
        self.assertEqual(self.retry(), {'status': 'scheduled', 'channel': 'native', 'reason': None})
        self.deliver.assert_called_once_with(self.message, session_key=self.caller.session_key)
        self.resume.assert_not_called()
        diag = self.wake.diagnostics(self.run_id)
        self.assertTrue(diag['pending'])
        self.assertFalse(diag['retry_eligible'])
        self.assertTrue(diag['attempts'][0]['accepted'])
        self.assertFalse(diag['attempts'][0]['consumed'])
        self.assertEqual(self.retry()['status'], 'cooldown')
        self.consume()
        self.assertTrue(self.wake.diagnostics(self.run_id)['attempts'][0]['consumed'])
        self.assertEqual(self.retry()['status'], 'not_pending')
        self.assertEqual(self.read()['task_states'], before['task_states'])
        self.assertEqual(self.read()['control'], before['control'])
        self.deliver.assert_called_once()

    def test_cli_zero_exit_is_not_delivery_and_same_intent_can_retry_after_backoff(self):
        self.fixture()
        self.resume.return_value = {'status': 'scheduled', 'reason': 'cli_zero_exit'}
        self.assertEqual(self.retry(), {'status': 'refused', 'channel': 'cli_resume', 'reason': 'cli_zero_exit'})
        self.resume.assert_called_once_with(self.binding.profile_root, self.caller.session_id, self.message)
        self.assertEqual(self.retry(), {'status': 'cooldown', 'retry_at': self.now + WAKE_RETRY_SECONDS})
        self.now += WAKE_RETRY_SECONDS

        def cli_resume(*_args):
            self.consume()
            self.commit({'kind': 'fixture_synchronous_turn_progress'})
            return {'status': 'scheduled', 'reason': 'cli_zero_exit'}

        self.resume.side_effect = cli_resume
        self.assertEqual(self.retry(), {'status': 'consumed', 'channel': 'cli_resume', 'reason': None})
        self.assertEqual(self.deliver.call_args_list[0], self.deliver.call_args_list[1])
        self.assertEqual(self.resume.call_args_list[0], self.resume.call_args_list[1])
        self.assertEqual(self.read()['decisions'][-2]['kind'], 'fixture_synchronous_turn_progress')
        self.assertEqual(self.retry()['status'], 'not_pending')

    def test_backoff_persists_across_host_restart_and_caps(self):
        self.fixture('agent:main:telegram:dm:private-route')
        for delay in (120, 240, 480, 960, 1920, WAKE_MAX_SECONDS, WAKE_MAX_SECONDS):
            restarted = WakeRetry(self.binding, pending=self.pending, deliver=self.deliver,
                                  available=self.available, resume=self.resume, clock=lambda: self.now)
            self.assertEqual(restarted.retry(self.run_id, expected_revision=self.read()['revision'])['status'], 'refused')
            self.assertEqual(restarted.diagnostics(self.run_id)['retry_at'], self.now + delay)
            self.now += delay - 1
            self.assertEqual(restarted.retry(self.run_id, expected_revision=self.read()['revision'])['status'], 'cooldown')
            self.now += 1
        self.resume.assert_not_called()

    def test_detached_local_route_uses_only_the_opt_in_resumer(self):
        self.fixture('agent:evolis:local:dm:private-route')
        self.binding.finalize_session(self.caller.session_id, reason='ws_orphan_reap')
        control = self.read()['control']
        self.assertTrue(control['session_ended']['local_wake'])
        self.assertTrue(detached_local(control))
        diagnostics = self.wake.diagnostics(self.run_id)
        self.assertTrue(diagnostics['current_pending'])
        self.assertTrue(diagnostics['retry_eligible'])
        self.assertEqual(self.retry(), {'status': 'refused', 'channel': 'cli_resume', 'reason': 'disabled'})
        self.resume.assert_called_once_with(self.binding.profile_root, self.caller.session_id, self.message)
        self.deliver.assert_not_called()

    def test_dashboard_only_registers_detached_retry_and_owner_reads_profile_yaml(self):
        from evolis.adapters.hermes.external_await import ExternalAwait
        from evolis.dashboard_wake import detached_retry
        self.fixture('agent:evolis:local:dm:private-route')
        self.binding.finalize_session(self.caller.session_id, reason='ws_orphan_reap')
        root = self.binding.profile_root
        (root / 'evolis.yaml').write_text('allow_local_cli_wake: true\n', encoding='utf-8')
        with (patch.dict('os.environ', {}, clear=True),
              patch('evolis.dashboard_wake.pending_clarify_wake', side_effect=self.pending),
              patch('evolis.external_wake_cli.resume_local_session',
                    return_value={'status': 'failed', 'reason': 'cli_io_error'}) as resume):
            before = self.read()
            detached_retry(root, self.run_id, before['revision'])
            detached_retry(root, self.run_id, before['revision'])
            self.assertEqual(self.read(), before)
            resume.assert_not_called()
            self.binding.config.reload()
            owner = ExternalAwait(self.binding, self.deliver, self.available)
            self.assertEqual(owner.wake_state.requests(), [(self.run_id, self.offer['delivery_id'], 'cli_resume')])
            retry = WakeRetry(self.binding, pending=self.pending, deliver=self.deliver, available=self.available,
                              resume=owner.resume)
            owner.register_wake_handler('clarify', lambda snapshot, did: owner.retry_clarify(retry, snapshot, did))
            owner.sweep()
            self.assertEqual(self.read(), before)
        resume.assert_called_once_with(root, self.caller.session_id, self.message, enabled=True, legacy_override=False)

    def test_invalid_routes_never_get_local_wake_or_cli_fallback(self):
        self.assertFalse(is_local_route(''))
        with self.assertRaisesRegex(ControlDenied, 'confirmed host session and delivery route'):
            self.fixture('')
        for route in ('agent:evolis:telegram:dm:x', 'agent:main:telegram:dm:x',
                      'agent:evolis:discord:dm:x', 'agent:a:b:local:dm:x',
                      'agent::local:dm:x', 'agent:evolis:local:dm:',
                      'agent:e volis:local:dm:x', 'agent:main:local:dm:x\n'):
            with self.subTest(route=route):
                self.fixture(route)
                self.retry()
                self.resume.assert_not_called()
                self.binding.finalize_session(self.caller.session_id, reason='ws_orphan_reap')
                control = self.read()['control']
                self.assertNotIn('local_wake', control['session_ended'])
                self.assertFalse(detached_local(control))
                self.retry()
                self.resume.assert_not_called()

    def test_default_local_resumer_requires_explicit_opt_in(self):
        self.fixture()
        with patch.dict('os.environ', {'EVOLIS_ALLOW_LOCAL_CLI_WAKE': '0'}):
            retry = WakeRetry(self.binding, pending=self.pending, deliver=self.deliver,
                              available=self.available, clock=lambda: self.now)
            result = retry.retry(self.run_id, expected_revision=self.read()['revision'])
        self.assertEqual(result, {'status': 'refused', 'channel': 'cli_resume', 'reason': 'disabled'})
        attempt = retry.diagnostics(self.run_id)['current_attempt']
        self.assertEqual((attempt['native_reason'], attempt['reason']), ('native_refused', 'disabled'))
        self.deliver.assert_called_once_with(self.message, session_key=self.caller.session_key)

    def test_stale_revision_and_unavailable_host_do_not_write_or_deliver(self):
        self.fixture()
        start = self.read()['revision']
        self.commit({'kind': 'newer_revision'})
        self.assertEqual(self.wake.retry(self.run_id, expected_revision=start)['status'], 'stale')
        self.available.return_value = False
        self.assertEqual(self.retry()['status'], 'host_unavailable')
        self.assertEqual(self.read()['revision'], start + 1)
        self.deliver.assert_not_called()
        self.resume.assert_not_called()

    def test_unrelated_session_claim_and_stop_generation_cannot_retry(self):
        for mutation in ('binding', 'claim', 'stop', 'ended_remote', 'rejected'):
            with self.subTest(mutation=mutation):
                self.fixture('agent:main:telegram:dm:private-route')
                control = self.read()['control']
                if mutation == 'binding':
                    control['binding']['session_id'] = 'different-session'
                    self.commit({'kind': 'fixture_new_owner'}, control=control)
                elif mutation == 'claim':
                    control['claims']['intake']['claim_id'] = uuid4().hex
                    self.commit({'kind': 'fixture_new_claim'}, control=control)
                elif mutation == 'stop':
                    self.store.set_execution(self.run_id, allowed=False)
                    self.store.set_execution(self.run_id, allowed=True)
                elif mutation == 'ended_remote':
                    self.binding.finalize_session(self.caller.session_id, reason='exit')
                else:
                    record_delivery(self.store, self.read(), self.offer, 'delivery_rejected', 'wake-turn')
                self.assertEqual(self.retry()['status'], 'not_pending')
                self.deliver.assert_not_called()
                self.resume.assert_not_called()

    def test_consumption_after_reservation_prevents_sending(self):
        self.fixture()
        checks = iter((False, True))

        def available():
            if next(checks):
                self.consume()  # No snapshot revision change.
            return True

        self.available.side_effect = available
        result = self.retry()
        self.assertEqual(result['status'], 'consumed')
        self.deliver.assert_not_called()
        self.resume.assert_not_called()

    def test_reservation_blocks_a_competing_request_and_stop_blocks_cli_fallback(self):
        self.fixture()

        def deliver(*_args, **_kwargs):
            self.assertEqual(self.read()['decisions'][-1]['kind'], RESERVED)
            self.assertEqual(self.retry()['status'], 'cooldown')
            self.store.set_execution(self.run_id, allowed=False)
            return False

        self.deliver.side_effect = deliver
        self.assertEqual(self.retry()['status'], 'refused')
        self.deliver.assert_called_once()
        self.resume.assert_not_called()
        self.assertFalse(self.read()['control']['execution_allowed'])

    def test_native_exception_does_not_risk_duplicate_cli_delivery(self):
        self.fixture()
        self.deliver.side_effect = RuntimeError('private transport exception')
        self.assertEqual(self.retry(), {'status': 'refused', 'channel': 'native', 'reason': 'native_injection_error'})
        self.resume.assert_not_called()
        self.assertNotIn('private transport exception', str(self.read()['decisions'][-1]))

    def test_read_model_redacts_raw_fields_and_exposes_external_history(self):
        self.fixture()
        self.commit({'kind': 'external_wake_attempt', 'delivery_id': 'private-token', 'task_name': 'intake',
                     'status': 'private-status', 'channel': 'private-channel', 'reason': 'private-error',
                     'at': 'private-time', 'transport_scope': 'private-host', 'session_id': 'private-session',
                     'result': {'payload': 'private-payload'}})
        before = self.read()
        projection = wake_diagnostics(before, read_observations(self.store, before), now=self.now)
        self.assertEqual(projection['attempts'][0]['source'], 'external')
        self.assertEqual(projection['attempts'][0]['status'], 'unknown')
        self.assertEqual(projection['attempts'][0]['reason'], 'unknown')
        self.assertNotIn('private-', json.dumps(projection))
        self.assertNotIn(self.offer['delivery_id'], json.dumps(projection))
        self.assertEqual(self.read(), before)
        self.assertFalse(any(d['kind'] == ATTEMPT for d in before['decisions']))

    def test_current_intent_wins_and_external_backoff_is_read_only(self):
        self.fixture()
        candidate = self.offer['candidate']
        external_id = uuid4().hex
        self.commit(dict(candidate, kind='await_operation', status='finished', delivery_id=external_id,
                         session_id=self.caller.session_id))
        self.commit(dict(kind='external_wake_attempt', delivery_id=external_id, task_name='intake',
                         session_id=self.caller.session_id, status='refused', channel='native',
                         reason='native_refused', next_retry_at=self.now + 30))
        snapshot = self.read()
        external = wake_diagnostics(snapshot, (), now=self.now)
        self.assertEqual(external['retry_at'], self.now + 30)
        self.assertEqual(external['current_attempt']['source'], 'external')
        self.assertFalse(external['retry_eligible'])
        old = [{'kind': 'delivery_consumed', 'delivery_id': external_id}]
        current = wake_diagnostics(snapshot, old, offer=self.offer, now=self.now)
        self.assertTrue(current['current_pending'])
        self.assertIsNone(current['current_attempt'])
        self.assertIsNone(current['retry_at'])
        self.assertTrue(current['attempts'][0]['consumed'])
