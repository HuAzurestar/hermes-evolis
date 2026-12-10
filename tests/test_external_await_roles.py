from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import os
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import evolis.github_delivery as github_delivery
import evolis.math_workflow as math_workflow
from evolis.asset_install import AssetManager, CAPABILITIES
from evolis._plugin import _wake_transport_scope
from evolis.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.continuation import Continuation
from evolis.external_await import MATH_ROLES, ExternalAwait, RoleObservation, WAKE_MAX_SECONDS
from evolis.session_binding import Caller, ControlDenied, SessionBinding
from evolis.run_events import read_observations
from evolis.task_tools import dispatch_task_tool


class RoleAwaitTests(unittest.TestCase):
    def test_math_review_uses_frozen_github_credentials_without_ambient_fallback(self):
        service, caller, rid = self.fixture('review')
        real_read = service.bound_run
        ref = 'EVOLIS_GITHUB_TOKEN_FIXTURE'

        def scoped_read(*args, **kwargs):
            snapshot = real_read(*args, **kwargs)
            snapshot.setdefault('execution_scope', {})['project_context'] = {'github_token_ref': ref}
            return snapshot

        def run_review(root, snapshot, cwd, tool, args, authorize):
            return github_delivery._gh(cwd, 'repos/fixture/example')

        with (patch.object(service, 'bound_run', side_effect=scoped_read),
              patch('evolis.task_tools.bound_worktree', return_value=service.profile_root),
              patch.object(math_workflow, 'execute', side_effect=run_review),
              patch.object(github_delivery.subprocess, 'run', return_value=SimpleNamespace(stdout=b'{}')) as run,
              patch.dict(os.environ, {'GH_TOKEN': 'ambient-fixture', ref: 'scoped-fixture'}, clear=True)):
            dispatch_task_tool(service, caller, 'review', math_workflow.REVIEW, {})
            self.assertEqual(run.call_args.kwargs['env']['GH_TOKEN'], 'scoped-fixture')
            self.assertNotIn(ref, run.call_args.kwargs['env'])
            run.reset_mock()
            del os.environ[ref]
            result = dispatch_task_tool(service, caller, 'review', math_workflow.REVIEW, {})
            self.assertIn('credential reference is unavailable', result['error'])
            run.assert_not_called()
        self.assertIsNone(github_delivery._PROJECT_GITHUB_REF.get())

    def fixture(self, role, route='agent:main:local:dm:math'):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        AssetManager(root).mutate('add', 'math-paper')
        service = SessionBinding(root)
        caller = Caller('math-session', route)
        workspace = {'worktree': str(root), 'repo_dir': str(root), 'base_sha': 'a' * 40}
        with patch('evolis.run_store.create_workspace', return_value=workspace):
            run = service.run(caller, {'workflow_name': 'math-paper'}, CAPABILITIES)
        rid = run['run_id']
        order = ('intake', 'plan', *MATH_ROLES, 'review')
        states = {n: 'S' if i < order.index(role) else 'P' if n == role else 'C'
                  for i, n in enumerate(order)}
        service.store.commit(rid, expected_revision=0, task_states=states, decision={'kind': 'fixture'})
        self.assertTrue(Checkout(service, BUILTIN_ACCEPTANCE).submit(caller, role, 'claim')['accepted'])
        return service, caller, rid

    def dispatch_fixture(self, service, caller, role, supervisor):
        provider: dict[str, object] = {name: str(uuid4()) for name in ('workspace_id', 'parent_issue_id', 'child_issue_id', 'agent_id')}
        provider.update(ready=False, role=role, round_number=1, write_key='math-role:1:' + role)
        with (patch('evolis.task_tools.bound_worktree', return_value=service.profile_root),
              patch('evolis.math_workflow.execute', return_value=provider) as execute):
            result = dispatch_task_tool(service, caller, role, MATH_ROLES[role], {},
                                        turn_id='dispatch-turn', external=supervisor)
            self.assertEqual(execute.call_count, 1)
        return result, provider

    def test_all_roles_atomically_wait_then_same_session_reads_original(self):
        for role in MATH_ROLES:
            with self.subTest(role=role):
                service, caller, rid = self.fixture(role)
                deliver = Mock(return_value=True)
                supervisor = ExternalAwait(service, deliver, lambda: True)
                result, provider = self.dispatch_fixture(service, caller, role, supervisor)
                waiting = service.store.read(rid)
                self.assertEqual(result['task_state'], 'Q')
                self.assertEqual(waiting['task_states'][role], 'Q')
                self.assertEqual(waiting['decisions'][-2]['call_id'], result['call_id'])
                self.assertEqual(waiting['decisions'][-1]['target']['child_issue_id'], provider['child_issue_id'])
                with self.assertRaises(ControlDenied):
                    dispatch_task_tool(service, caller, role, MATH_ROLES[role], {}, external=supervisor)
                # Simulate a restart; only persisted records and the read-only provider observer are needed.
                resumed = ExternalAwait(service, deliver, lambda: True)
                status = 'failed' if role == 'writer' else 'completed'
                with patch('evolis.math_workflow.observe_role_await', side_effect=[None, {'status': status}]) as observe:
                    resumed.sweep()
                    self.assertEqual(service.store.read(rid)['revision'], waiting['revision'])
                    resumed.sweep()
                    self.assertEqual(observe.call_args.args[-1]['dispatch_call_id'], result['call_id'])
                self.assertEqual(service.store.read(rid)['task_states'][role], 'R')
                message = deliver.call_args.args[0]
                self.assertEqual(deliver.call_args.kwargs['session_key'], caller.session_key)
                continuation = Continuation(service, deliver)
                guide = continuation.consume(caller, 'wake-turn', message)['context']
                self.assertIn(result['call_id'], guide)
                self.assertIn(MATH_ROLES[role], guide)
                self.assertIn('Do not dispatch again', guide)
                resumed.sweep()
                deliver.assert_called_once()

    def test_recovered_dispatch_does_not_consume_role_wake(self):
        service, caller, rid = self.fixture('lean')
        deliver = Mock(return_value=True)
        worker = ExternalAwait(service, deliver, lambda: True)
        original, provider = self.dispatch_fixture(service, caller, 'lean', worker)
        # Finish without delivering yet, then recover the same dispatch using
        # the old response shape (ready=False and no explicit state).
        with patch('evolis.math_workflow.observe_role_await', return_value={'status': 'done'}):
            worker._reconcile(service.store.read(rid))
        recovered, _ = self.dispatch_fixture_with_provider(service, caller, worker, provider)
        self.assertNotIn('operation_id', recovered)
        worker.sweep()
        deliver.assert_called_once()
        guide = Continuation(service, deliver).consume(caller, 'wake-turn', deliver.call_args.args[0])['context']
        self.assertIn(original['call_id'], guide)
        self.assertNotEqual(original['call_id'], recovered['call_id'])

    def test_actionable_role_events_wake_same_claim_without_accepting(self):
        kinds = ('done', 'blocked', 'help_requested', 'authorization_requested', 'abnormal_terminal')
        for kind in kinds:
            with self.subTest(kind=kind):
                service, caller, rid = self.fixture('lean')
                deliver = Mock(return_value=True)
                worker = ExternalAwait(service, deliver, lambda: True)
                dispatch, _ = self.dispatch_fixture(service, caller, 'lean', worker)
                waiting = service.store.read(rid)
                signal = RoleObservation(kind, 'progress-1', 'Verified test observation', 'event-1')
                with patch('evolis.math_workflow.observe_role_await', return_value=signal):
                    worker.sweep()
                    worker.sweep()
                deliver.assert_called_once()
                snapshot = service.store.read(rid)
                self.assertEqual(snapshot['task_states']['lean'], 'R')
                self.assertEqual(snapshot['task_states']['writer'], 'C')
                self.assertEqual(snapshot['control']['claims'], waiting['control']['claims'])
                finish, = [r for r in snapshot['decisions'] if r['kind'] == 'external_operation_finished']
                self.assertEqual(finish['role_event']['kind'], kind)
                self.assertEqual(finish['operation_id'], dispatch['operation_id'])
                continuation = Continuation(service, deliver)
                message = deliver.call_args.args[0]
                self.assertEqual(continuation.consume(caller, 'dispatch-turn', message), Continuation._blocked())
                guide = continuation.consume(caller, 'wake-turn', message)['context']
                for expected in (dispatch['call_id'], MATH_ROLES['lean'], kind, 'Verified test observation',
                                 'Do not dispatch again', 'not acceptance or authorization'):
                    self.assertIn(expected, guide)
                self.assertEqual(continuation.consume(caller, 'other-turn', message), Continuation._blocked())

    def test_provider_rows_drive_heartbeat_rearm_and_completion(self):
        service, caller, rid = self.fixture('lean')
        deliver, now = Mock(return_value=True), [100.0]
        worker = ExternalAwait(service, deliver, lambda: True, clock=lambda: now[0], role_heartbeat_seconds=60)
        dispatch, facts = self.dispatch_fixture(service, caller, 'lean', worker)
        claim = service.store.read(rid)['control']['claims']['lean']
        child = {'status': 'in_progress'}
        command = github_delivery._MulticaCommand(['multica', 'issue'], None)
        run = {k: facts[k] for k in ('workspace_id', 'agent_id')}
        run.update(id=str(uuid4()), kind='direct', status='running', issue_id=facts['child_issue_id'])
        message = dict(task_id=run['id'], issue_id=run['issue_id'], seq=1, content='private transcript')
        comments = []

        def provider_read(argv, *_args, **_kwargs):
            verb = argv[2]
            if verb == 'runs':
                self.assertEqual(argv[3], child_id)
                return [run]
            if verb == 'run-messages':
                self.assertEqual(argv[3], run['id'])
                return [message]
            self.assertEqual(argv[2:5], ['comment', 'list', child_id])
            return comments

        child_id = facts['child_issue_id']
        args = {'dispatch_call_id': dispatch['call_id']}
        with (patch('evolis.math_role_dispatch.bound_worktree', return_value=service.profile_root),
              patch('evolis.task_tools.bound_worktree', return_value=service.profile_root),
              patch('evolis.math_workflow._verified_plan', return_value={}),
              patch('evolis.math_role_dispatch._read_attempt', return_value=(facts, command, child)),
              patch.object(github_delivery, '_cli', side_effect=provider_read)):
            worker.sweep()
            now[0] = 159.0
            message['seq'] = 2
            worker.sweep()
            now[0] = 160.0
            worker.sweep()
            deliver.assert_not_called()
            now[0] = 219.0
            worker.sweep()
            waiting = service.store.read(rid)
            self.assertEqual(waiting['task_states']['lean'], 'R')
            finish, = [row for row in waiting['decisions'] if row['kind'] == 'external_operation_finished']
            self.assertEqual(finish['role_event']['kind'], 'heartbeat')
            self.assertNotIn(message['content'], repr(waiting))

            rearmed = dispatch_task_tool(service, caller, 'lean', MATH_ROLES['lean'], args,
                                         turn_id='read-turn', external=worker)
            self.assertEqual(rearmed['task_state'], 'Q')
            run['status'] = 'completed'
            child['status'] = 'done'
            comments.append(dict(id=str(uuid4()), issue_id=child_id, author_type='agent',
                                 author_id=run['agent_id'], source_task_id=run['id'],
                                 content='{"head_sha":"' + 'a' * 40 + '","branch":"work-proof",'
                                         '"lake_exit_code":0,"sorry_count":0,"proof_summary":"Checked"}'))
            restarted = ExternalAwait(SessionBinding(service.profile_root), deliver, lambda: True)
            restarted.sweep()
            restarted.sweep()
        finished = service.store.read(rid)
        events = [row['role_event']['kind'] for row in finished['decisions']
                  if row['kind'] == 'external_operation_finished']
        self.assertEqual(events, ['heartbeat', 'done'])
        self.assertEqual(finished['task_states']['lean'], 'R')
        self.assertEqual(finished['task_states']['writer'], 'C')
        self.assertEqual(finished['control']['claims']['lean'], claim)
        self.assertEqual(deliver.call_count, 2)

    def role_readback(self, service, caller, worker, dispatch, provider, state, *, turn_id='read-turn'):
        with (patch('evolis.task_tools.bound_worktree', return_value=service.profile_root),
              patch.object(math_workflow, 'execute', return_value={**provider, 'state': state}) as execute):
            args = {'dispatch_call_id': dispatch['call_id']}
            reply = dispatch_task_tool(service, caller, 'lean', MATH_ROLES['lean'], args,
                                       turn_id=turn_id, external=worker)
            self.assertEqual(execute.call_args.args[-2], args)
            return reply

    def test_interim_event_is_not_replayed_after_rearm_but_new_event_wakes(self):
        service, caller, rid = self.fixture('lean')
        deliver = Mock(return_value=True)
        worker = ExternalAwait(service, deliver, lambda: True)
        dispatch, provider = self.dispatch_fixture(service, caller, 'lean', worker)
        help_event = RoleObservation('help_requested', 'working', 'Worker needs input', 'comment-1')
        with patch('evolis.math_workflow.observe_role_await', return_value=help_event):
            worker.sweep()
        first_token = deliver.call_args.args[0]
        self.assertNotIn('operation_id', self.role_readback(service, caller, worker, dispatch, provider,
                                                            'help_requested'))
        rearmed = self.role_readback(service, caller, worker, dispatch, provider, 'pending', turn_id='resolved-turn')
        self.assertEqual(rearmed['task_state'], 'Q')
        self.assertNotEqual(rearmed['operation_id'], dispatch['operation_id'])
        restarted = ExternalAwait(SessionBinding(service.profile_root), deliver, lambda: True)
        with patch('evolis.math_workflow.observe_role_await', return_value=help_event):
            restarted.sweep()
        deliver.assert_called_once()
        self.assertEqual(service.store.read(rid)['task_states']['lean'], 'Q')
        with patch('evolis.math_workflow.observe_role_await', return_value=RoleObservation(
                'help_requested', 'working', 'Worker needs different input', 'comment-2')):
            restarted.sweep()
        self.assertEqual(deliver.call_count, 2)
        self.assertNotEqual(deliver.call_args.args[0], first_token)
        guide = Continuation(service, deliver).consume(caller, 'next-wake-turn', deliver.call_args.args[0])['context']
        self.assertIn(dispatch['call_id'], guide)
        self.assertIn('different input', guide)

    def test_heartbeat_uses_durable_no_progress_baseline_and_deduplicates(self):
        service, caller, rid = self.fixture('lean')
        now = [100.0]
        deliver = Mock(return_value=True)

        def worker():
            return ExternalAwait(SessionBinding(service.profile_root), deliver, lambda: True,
                                 clock=lambda: now[0], role_heartbeat_seconds=60)

        dispatch, provider = self.dispatch_fixture(service, caller, 'lean', worker())
        with patch('evolis.math_workflow.observe_role_await', return_value=RoleObservation(
                'pending', 'progress-1', 'First progress')):
            worker().sweep()
            revision = service.store.read(rid)['revision']
            now[0] = 150
            worker().sweep()
            self.assertEqual(service.store.read(rid)['revision'], revision)
        signal = RoleObservation('pending', 'progress-2', 'Still building after 2 steps')
        with patch('evolis.math_workflow.observe_role_await', return_value=signal):
            worker().sweep()
            now[0] = 209
            worker().sweep()
            deliver.assert_not_called()
            now[0] = 210
            worker().sweep()  # Deadline survives restart; a no-progress wake is not failure.
            self.assertEqual(service.store.read(rid)['task_states']['lean'], 'R')
            guide = Continuation(service, deliver).consume(caller, 'heartbeat-turn', deliver.call_args.args[0])['context']
            self.assertIn('heartbeat', guide)
            self.assertIn(signal.summary, guide)
            self.assertEqual(self.role_readback(service, caller, worker(), dispatch, provider, 'pending')['task_state'], 'Q')
            worker().sweep()
            now[0] = 300
            worker().sweep()
            deliver.assert_called_once()
            self.assertEqual(service.store.read(rid)['task_states']['lean'], 'Q')
        now[0] = 1000
        with patch('evolis.math_workflow.observe_role_await', return_value=None):
            worker().sweep()
        deliver.assert_called_once()

    def test_heartbeat_disabled_does_not_disable_actionable_events(self):
        service, caller, rid = self.fixture('lean')
        deliver, now = Mock(return_value=True), [100.0]
        with patch.dict(os.environ, {'EVOLIS_ROLE_HEARTBEAT_SECONDS': '0'}):
            worker = ExternalAwait(service, deliver, lambda: True, clock=lambda: now[0])
        self.dispatch_fixture(service, caller, 'lean', worker)
        with patch('evolis.math_workflow.observe_role_await', side_effect=[
                RoleObservation('pending', 'p1', 'Running'), RoleObservation('pending', 'p1', 'Running'),
                RoleObservation('blocked', 'p2', 'Blocked', 'event-2')]):
            worker.sweep()
            now[0] += 10_000
            worker.sweep()
            deliver.assert_not_called()
            self.assertEqual(service.store.read(rid)['task_states']['lean'], 'Q')
            worker.sweep()
        deliver.assert_called_once()

    def test_operator_abort_wins_against_inflight_provider_result_and_restart(self):
        service, caller, rid = self.fixture('lean')
        deliver, resume = Mock(), Mock()
        worker = ExternalAwait(service, deliver, lambda: True, resume=resume)
        self.dispatch_fixture(service, caller, 'lean', worker)
        waiting = service.store.read(rid)
        operation_id = waiting['control']['await']['operation_id']

        def finish_after_abort(*_):
            service.store.abort_wait(rid, 'lean', operation_id, expected_revision=waiting['revision'],
                                     reason='Provider unavailable during review window')
            return RoleObservation('done', 'finished', 'Not authorized for readback', 'completion')

        with patch('evolis.math_workflow.observe_role_await', side_effect=finish_after_abort) as observe:
            worker.sweep()
            ExternalAwait(service, deliver, lambda: True, resume=resume).sweep()
        Continuation(service, deliver).finish(caller, 'dispatch-turn')
        observe.assert_called_once()
        deliver.assert_not_called()
        resume.assert_not_called()
        snapshot = service.store.read(rid)
        self.assertEqual(snapshot['revision'], waiting['revision'] + 1)
        self.assertEqual(snapshot['task_states']['lean'], 'R')
        self.assertEqual(snapshot['task_states']['writer'], 'C')
        self.assertEqual(snapshot['control']['claims'], waiting['control']['claims'])
        self.assertEqual(snapshot['decisions'][-1]['provider'], 'math-role')
        self.assertNotIn('target', snapshot['decisions'][-1])
        self.assertFalse(any(row.get('delivery_id') or row['kind'] == 'external_operation_finished'
                             for row in snapshot['decisions']))
        receipt = service.operation(caller, operation_id)
        self.assertEqual((receipt['outcome'], receipt['receipt']['remote_outcome']), ('aborted', 'unknown'))

    def dispatch_fixture_with_provider(self, service, caller, supervisor, provider):
        with (patch('evolis.task_tools.bound_worktree', return_value=service.profile_root),
              patch('evolis.math_workflow.execute', return_value=provider)):
            return dispatch_task_tool(service, caller, 'lean', MATH_ROLES['lean'], {},
                                      turn_id='recover-turn', external=supervisor), provider

    def test_refused_exponential_backoff_and_capped_dedup(self):
        service, caller, rid = self.fixture('lean', route='agent:main:telegram:dm:1')
        deliver = Mock(return_value=False)
        resume = Mock()
        now = [100.0]
        manager = SimpleNamespace(has_gateway_message_injector=True)
        with patch.dict(os.environ, {'EVOLIS_WAKE_HOST_ID': ''}):
            scope = _wake_transport_scope(manager)
        self.assertIsNone(scope)
        worker = ExternalAwait(service, deliver, lambda: True, resume=resume, clock=lambda: now[0],
                               transport_scope=lambda: scope)
        self.dispatch_fixture(service, caller, 'lean', worker)
        with patch('evolis.math_workflow.observe_role_await', return_value={'status': 'failed'}):
            worker.sweep()
        self.assertEqual(deliver.call_count, 1)
        for delay in [120, 240, 480, 960, 1920, WAKE_MAX_SECONDS, WAKE_MAX_SECONDS]:
            self.assertEqual(worker.wake_state.attempts(rid)[0]['backoff_seconds'], delay)
            now[0] += delay - 1
            worker.sweep()
            before = deliver.call_count
            now[0] += 1
            worker.sweep()
            self.assertEqual(deliver.call_count, before + 1)
        attempt, = worker.wake_state.attempts(rid)  # Only the latest deadline is stored per transport.
        self.assertEqual((attempt['backoff_seconds'], attempt['session_id'], attempt['reason']),
                         (WAKE_MAX_SECONDS, caller.session_id, 'native_refused'))
        resume.assert_not_called()

    def test_restart_honors_persisted_refusal_deadline(self):
        service, caller, rid = self.fixture('lean', route='agent:main:telegram:dm:1')
        deliver = Mock(return_value=False)
        now = [100.0]
        worker = ExternalAwait(service, deliver, lambda: True, clock=lambda: now[0],
                               transport_scope=lambda: 'gateway')
        self.dispatch_fixture(service, caller, 'lean', worker)
        with patch('evolis.math_workflow.observe_role_await', return_value={'status': 'failed'}):
            worker.sweep()
        first = service.store.read(rid)
        self.assertEqual(worker.wake_state.attempts(rid)[0]['next_retry_at'], 220.0)
        restarted = ExternalAwait(SessionBinding(service.profile_root), deliver, lambda: True,
                                  clock=lambda: now[0], transport_scope=lambda: 'gateway')
        for timestamp in (101.0, 219.0):
            now[0] = timestamp
            restarted.sweep()
            deliver.assert_called_once()
            self.assertEqual(service.store.read(rid)['revision'], first['revision'])
        now[0] = 220.0
        restarted.sweep()
        self.assertEqual(deliver.call_count, 2)
        self.assertEqual((restarted.wake_state.attempts(rid)[0]['next_retry_at'], service.store.read(rid)['revision']),
                         (460.0, first['revision']))
        alternate = Mock(return_value=True)
        ExternalAwait(service, alternate, lambda: True, clock=lambda: now[0], transport_scope=lambda: 'tui').sweep()
        alternate.assert_called_once()

    def test_same_type_tui_hosts_do_not_share_refusal(self):
        service, caller, rid = self.fixture('lean')
        manager = SimpleNamespace(has_tui_message_injector=True)
        with patch.dict(os.environ, {'EVOLIS_WAKE_HOST_ID': ''}):
            scope = _wake_transport_scope(manager)
        self.assertIsNone(scope)
        refuse, accept = Mock(return_value=False), Mock(return_value=True)
        first = ExternalAwait(service, refuse, lambda: True, clock=lambda: 100,
                              transport_scope=lambda: scope, resume=lambda *a: {'status': 'disabled'})
        self.dispatch_fixture(service, caller, 'lean', first)
        with patch('evolis.math_workflow.observe_role_await', return_value={'status': 'done'}):
            first.sweep()
        self.assertEqual(first.wake_state.attempts(rid)[0]['next_retry_at'], 220)
        ExternalAwait(service, accept, lambda: True, clock=lambda: 101,
                      transport_scope=lambda: scope).sweep()
        accept.assert_called_once()

    def test_configured_host_scope_survives_process_restart_without_exposing_id(self):
        manager = SimpleNamespace(has_tui_message_injector=True)
        with patch.dict(os.environ, {'EVOLIS_WAKE_HOST_ID': 'desktop-owner-a'}):
            with patch('os.getpid', return_value=1):
                first = _wake_transport_scope(manager)
            with patch('os.getpid', return_value=2):
                self.assertEqual(first, _wake_transport_scope(manager))
        assert first is not None
        self.assertNotIn('desktop-owner-a', first)
        with patch.dict(os.environ, {'EVOLIS_WAKE_HOST_ID': 'desktop-owner-b'}):
            self.assertNotEqual(first, _wake_transport_scope(manager))

    def test_detached_local_wait_wakes_original_session_once_without_native_injection(self):
        service, caller, rid = self.fixture('pdf-builder', route='agent:evolis-test:local:dm:math')
        deliver = Mock(return_value=False)
        resumed = Caller(caller.session_id, 'agent:evolis-test:local:dm:resumed')
        continuation = Continuation(service, deliver)

        def cli_resume(root, session_id, message):
            self.assertEqual((root, session_id), (service.profile_root, caller.session_id))
            snapshot = service.store.read(rid)
            self.assertEqual(snapshot['control']['binding']['session_key'], '')
            self.assertEqual(continuation.consume(resumed, 'invalid-turn', '[Evolis continuation:' + '0' * 32 + ']'),
                             Continuation._blocked())
            self.assertEqual(continuation.consume(Caller('wrong-session', resumed.session_key), 'wrong-turn', message),
                             Continuation._blocked())
            self.assertEqual(continuation.consume(Caller(session_id, 'agent:main:local:dm:math'), 'wrong-profile', message),
                             Continuation._blocked())
            self.assertEqual(service.store.read(rid)['revision'], snapshot['revision'])
            self.assertIn('accepted continuation', continuation.consume(resumed, 'wake-turn', message)['context'])
            self.assertEqual(continuation.consume(resumed, 'replay-turn', message), Continuation._blocked())
            return {'status': 'scheduled'}

        resume = Mock(side_effect=cli_resume)
        worker = ExternalAwait(service, deliver, lambda: True, resume=resume)
        self.dispatch_fixture(service, caller, 'pdf-builder', worker)
        service.finalize_session(caller.session_id, reason='tui_close')
        waiting = service.store.read(rid)
        with self.assertRaisesRegex(ControlDenied, 'cannot transfer'):
            service.takeover(rid, 'different-session', expected_revision=waiting['revision'])
        self.assertEqual(service.store.read(rid), waiting)
        with patch('evolis.math_workflow.observe_role_await', return_value={'status': 'done'}) as observe:
            worker.sweep()
            worker.sweep()
        observe.assert_called_once()
        resume.assert_called_once()
        deliver.assert_not_called()
        snapshot = service.store.read(rid)
        completion, = [d for d in snapshot['decisions'] if d['kind'] == 'external_operation_finished']
        consumed, = [e for e in read_observations(service.store, snapshot) if e['kind'] == 'delivery_consumed']
        self.assertEqual(consumed['delivery_id'], completion['delivery_id'])
        self.assertEqual(completion['operation_id'], waiting['control']['await']['operation_id'])
        self.assertEqual(snapshot['task_states']['pdf-builder'], 'R')
        self.assertNotIn('session_ended', snapshot['control'])
        self.assertEqual(snapshot['control']['binding']['binding_id'], waiting['control']['binding']['binding_id'])

    def test_operator_resume_reconciles_same_provider_wait_under_new_fence(self):
        service, caller, rid = self.fixture('writer')
        deliver = Mock(return_value=True)
        worker = ExternalAwait(service, deliver, lambda: True)
        original, _ = self.dispatch_fixture(service, caller, 'writer', worker)
        stopped = service.store.set_execution(rid, allowed=False)
        with patch('evolis.math_workflow.observe_role_await', return_value={'status': 'done'}) as observe:
            worker.sweep()
            observe.assert_not_called()
            deliver.assert_not_called()
            self.assertEqual(service.store.read(rid)['task_states']['writer'], 'Q')
            service.store.set_execution(rid, allowed=True)
            worker.sweep()
            observe.assert_called_once()
        snapshot = service.store.read(rid)
        started, = [d for d in snapshot['decisions'] if d['kind'] == 'external_operation_started']
        finished, = [d for d in snapshot['decisions'] if d['kind'] == 'external_operation_finished']
        self.assertEqual(finished['operation_id'], started['operation_id'])
        self.assertEqual(finished['target']['dispatch_call_id'], original['call_id'])
        self.assertEqual(finished['stop_revision'], stopped['revision'])
        self.assertEqual(snapshot['task_states']['writer'], 'R')
        continuation = Continuation(service, deliver)
        message = deliver.call_args.args[0]
        self.assertIn('Do not dispatch again', continuation.consume(caller, 'wake-turn', message)['context'])
        self.assertEqual(continuation.consume(caller, 'replay-turn', message), Continuation._blocked())
        worker.sweep()
        deliver.assert_called_once()

    def test_local_refusal_uses_reloaded_wake_setting(self):
        service, caller, _ = self.fixture('pdf-builder')
        worker = ExternalAwait(service, Mock(return_value=False), lambda: True)
        self.dispatch_fixture(service, caller, 'pdf-builder', worker)
        (service.profile_root / 'evolis.yaml').write_text('allow_local_cli_wake: true\n', encoding='utf-8')
        with (patch.dict(os.environ, clear=True), patch('evolis.external_wake_cli.resume_local_session', return_value={}) as resume,
              patch('evolis.math_workflow.observe_role_await', return_value={'status': 'done'})):
            service.config.reload()
            worker.sweep()
        self.assertEqual(resume.call_args.kwargs, {'enabled': True, 'legacy_override': False})
