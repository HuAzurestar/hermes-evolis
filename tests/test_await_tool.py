from contextlib import redirect_stderr, redirect_stdout
from legacy_block_fixture import seed_historical
from contextvars import ContextVar
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from evolis.await_tool import AwaitTool, TOOL
from evolis.checkout import Checkout
from evolis.cli import main
from evolis.continuation import Continuation
from evolis.ports.delegation import DelegationResult, MulticaTarget
from evolis.query import Queries
from evolis.run_store import RunConflictError
from evolis.session_binding import Caller, ControlDenied, SessionBinding
from evolis.workflow import CapabilityRegistry


class Lifecycle:
    def __init__(self):
        self.launches = 0
        self.mode = 'pending'
        self.before_return = lambda: None
        self.before_result = lambda: None

    def launch(self, request):
        self.launches += 1
        self.request = request
        self.before_return()
        if self.mode == 'launch_error':
            raise RuntimeError('lost response after host side effect')
        return {'parent_session_id': request['parent_session_id'], 'correlation_id': request['correlation_id'],
                'subagent_id': 'child', 'capability': 'opaque handle'}

    def wait(self, handle, *, timeout_seconds):
        if timeout_seconds is None:
            return {'completed': False}
        assert timeout_seconds == 1
        return {'timed_out': True}

    def result(self, handle):
        self.before_result()
        if self.mode == 'unknown':
            return {'ready': False, 'terminal_state': 'UNKNOWN'}
        if self.mode == 'pending':
            return {'ready': False, 'terminal_state': 'RUNNING'}
        if self.mode == 'mismatch':
            handle = {**handle, 'correlation_id': 'other'}
        return {'ready': True, 'terminal_state': 'FAILED' if self.mode == 'failed' else 'SUCCEEDED',
                'handle': handle, 'summary': 'child output', 'result_hash': 'a' * 64}


class AwaitTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name)
        (root / 'workflow').mkdir()
        (root / 'task').mkdir()
        (root / 'workflow/demo.yaml').write_text('schema: evolis.workflow/v1\nid: demo\ntasks:\n'
                                                '  - {id: A, uses: a, rely: []}\n'
                                                '  - {id: B, uses: b, rely: [A]}\n')
        for task, tools in (('a', '[{ref: evolis_await_tool}]'), ('b', '[]')):
            (root / f'task/{task}.yaml').write_text(f'title: Task {task}\nguide: guide\n'
                                                   f'tools: {tools}\nacceptance: []\n')
        self.main = Caller('main', 'route')
        self.binding = SessionBinding(root)
        self.checkout = Checkout(self.binding, {})
        self.host = Lifecycle()
        self.await_tool = AwaitTool(self.binding, self.host)
        self.run_id = self.binding.run(self.main, {'workflow_name': 'demo'},
                                    CapabilityRegistry({TOOL: self.await_tool.call}, {}))['run_id']
        self.checkout.submit(self.main, 'A', 'claim')

    def read(self):
        return self.binding.store.read(self.run_id)

    def launch(self, op='op-1'):
        return self.await_tool.call(self.main, 'A', op, 'Review supplied materials')

    def poll(self, op='op-1'):
        return self.await_tool.call(self.main, 'A', op)

    def abort(self, *, op='op-1', task='A', revision=None, reason='Child host no longer reachable'):
        return self.binding.store.abort_wait(
            self.run_id, task, op, expected_revision=self.read()['revision'] if revision is None else revision,
            reason=reason)

    def test_cli_aborts_exact_wait_with_audit_and_no_remote_receipt(self):
        self.launch()
        waiting = self.read()
        query = Queries(self.root)
        self.assertEqual(query.run_show(self.run_id)['waiting_operation_id'], 'op-1')
        args = ['run', 'abort-wait', self.run_id, 'A', '--profile-root', str(self.root), '--operation-id', 'op-1',
                '--reason', 'Child host no longer reachable', '--json', '--expected-revision']
        with redirect_stderr(StringIO()) as err:
            self.assertEqual(main([*args, str(waiting['revision'] - 1)]), 1)
        self.assertIn('Run changed', err.getvalue())
        self.assertEqual(self.read(), waiting)
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main([*args, str(waiting['revision'])]), 0)
        receipt = json.loads(out.getvalue())
        snapshot = self.read()
        self.assertEqual(receipt['revision'], waiting['revision'] + 1)
        self.assertEqual((receipt['state'], receipt['status'], receipt['remote_outcome']), ('R', 'aborted', 'unknown'))
        self.assertEqual(snapshot['task_states'], {'A': 'R', 'B': 'C'})
        self.assertEqual(snapshot['control']['claims'], waiting['control']['claims'])
        self.assertEqual(snapshot['control']['binding'], waiting['control']['binding'])
        self.assertEqual(snapshot['control']['stop_revision'], receipt['revision'])
        self.assertNotIn('await', snapshot['control'])
        self.assertNotIn('waiting_operation_id', query.run_show(self.run_id))
        self.assertEqual(snapshot['decisions'][:-1], waiting['decisions'])
        audit = snapshot['decisions'][-1]
        self.assertEqual((audit['kind'], audit['source'], audit['from'], audit['to']), ('run_abort_wait', 'local_cli', 'Q', 'R'))
        self.assertEqual(audit['claim_id'], waiting['control']['claims']['A']['claim_id'])
        event = query.events(self.run_id, 'A')['events'][-1]
        self.assertEqual(event['decision']['reason'], 'Child host no longer reachable')
        self.assertNotIn('opaque handle', str(event))
        original = self.binding.operation(self.main, 'op-1')
        self.assertEqual(original['outcome'], 'aborted')
        self.assertEqual(original['receipt']['remote_outcome'], 'unknown')
        self.assertNotIn('result', original['receipt'])
        for action in (self.poll, self.launch, self.abort):
            with self.assertRaises(ValueError):
                action()
        self.assertEqual(self.read(), snapshot)
        self.assertEqual(self.host.launches, 1)

    def test_abort_rejects_wrong_task_operation_reason_and_completed_wait(self):
        with self.assertRaises(ValueError):
            self.abort()  # Running, not Q.
        self.launch()
        waiting = self.read()
        for action in (lambda: self.abort(task='B'), lambda: self.abort(op='other'),
                       lambda: self.abort(reason='  '), lambda: self.abort(revision=True)):
            with self.assertRaises(ValueError):
                action()
        self.assertEqual(self.read(), waiting)
        self.host.mode = 'ready'
        self.assertEqual(self.poll()['status'], 'finished')
        finished = self.read()
        with self.assertRaises(RunConflictError):
            self.abort(revision=waiting['revision'])
        with self.assertRaises(ValueError):
            self.abort()
        self.assertEqual(self.read(), finished)
        self.assertEqual(self.binding.operation(self.main, 'op-1')['outcome'], 'recorded')

    def test_abort_can_recover_child_wait_after_takeover_without_transferring_handle(self):
        self.launch()
        waiting = self.read()
        replacement = Caller('replacement', 'new-route')
        self.binding.takeover(self.run_id, replacement.session_id, expected_revision=waiting['revision'])
        self.abort()
        recovered = self.read()
        self.assertNotIn('await', recovered['control'])
        self.assertEqual(recovered['control']['binding']['session_key'], '')
        claim = recovered['control']['claims']['A']
        self.assertNotEqual(claim['claim_id'], waiting['control']['claims']['A']['claim_id'])
        self.assertEqual(claim['binding_id'], recovered['control']['binding']['binding_id'])
        audit = recovered['decisions'][-1]
        self.assertEqual(audit['claim_id'], waiting['control']['claims']['A']['claim_id'])
        self.assertEqual(audit['resumed_claim_id'], claim['claim_id'])
        self.assertEqual(self.host.launches, 1)

    def test_abort_fences_prior_continuation_under_preserved_claim(self):
        messages = []

        def deliver(message, **_):
            messages.append(message)
            return True

        continuation = Continuation(self.binding, deliver)
        continuation.finish(self.main, 'before-wait')
        self.assertEqual(len(messages), 1)
        self.launch()
        self.abort()
        outcome = continuation.consume(self.main, 'stale-delivery', messages[0])
        self.assertEqual(outcome, Continuation._blocked())

    def test_abort_does_not_unlock_native_clarify(self):
        running = self.read()
        store = self.binding.store
        blocked = seed_historical(store, self.run_id, expected_revision=running['revision'], task_states={'A': 'B'},
                               decision={'kind': 'clarify_wait', 'task_name': 'A', 'to': 'B',
                                         **running['control']['claims']['A']})
        with self.assertRaises(ValueError):
            self.abort()
        self.assertEqual(self.read(), blocked)

    def test_abort_while_stopped_does_not_grant_execution_or_break_resume(self):
        self.launch()
        store = self.binding.store
        stopped = store.set_execution(self.run_id, allowed=False)
        self.assertFalse(self.abort()['execution_allowed'])
        self.assertEqual(self.read()['control']['stop_revision'], stopped['revision'])
        with self.assertRaises(ControlDenied):
            self.checkout.submit(self.main, 'A', 'success')
        self.assertTrue(store.set_execution(self.run_id, allowed=True)['changed'])
        self.assertEqual(self.read()['task_states']['A'], 'R')

    def test_aborted_child_poll_cannot_complete_or_replace_a_new_wait(self):
        self.launch()
        self.host.mode = 'ready'

        def in_flight():
            self.host.before_result = lambda: None
            self.abort()
            self.host.mode = 'pending'
            self.assertEqual(self.launch('replacement')['status'], 'waiting')
            self.host.mode = 'ready'

        self.host.before_result = in_flight
        self.assertEqual(self.poll()['status'], 'late')
        snapshot = self.read()
        self.assertEqual(snapshot['task_states']['A'], 'Q')
        self.assertEqual(snapshot['control']['await']['operation_id'], 'replacement')
        self.assertEqual(snapshot['decisions'][-1]['kind'], 'await_late')
        self.assertNotIn('delivery_id', snapshot['decisions'][-1])
        self.assertEqual(self.binding.operation(self.main, 'op-1')['outcome'], 'aborted')

    def test_early_receipt_is_returned_but_does_not_complete_task(self):
        def during_launch():
            snap = self.read()
            self.assertEqual(snap['task_states'], {'A': 'Q', 'B': 'C'})
            self.assertEqual(snap['decisions'][-1]['status'], 'launching')
            self.assertEqual(snap['decisions'][-1]['run_id'], self.run_id)
            self.assertEqual(self.poll()['status'], 'unknown')
            with self.assertRaises(ControlDenied):
                self.launch('competing')

        self.host.before_return = during_launch
        self.host.mode = 'ready'
        finished = self.launch()
        self.assertEqual((finished['status'], finished['summary']), ('finished', 'child output'))
        self.assertEqual(self.host.request['allowed_toolsets'], ['evolis'])
        self.assertEqual(self.read()['task_states'], {'A': 'R', 'B': 'C'})
        revision = self.read()['revision']
        self.assertEqual(self.launch(), finished)
        self.assertEqual(self.read()['revision'], revision)
        self.assertEqual(self.host.launches, 1)
        self.assertNotIn('capability', str(self.read()['decisions']))
        self.checkout.submit(self.main, 'A', 'success')
        self.assertEqual(self.read()['task_states'], {'A': 'S', 'B': 'P'})

    def test_timeout_wrong_handle_and_restart_leave_same_wait(self):
        self.assertEqual(self.launch()['status'], 'waiting')
        self.assertEqual('waiting_operation_id' in (self.binding.guide_context(self.main) or ''), True)
        for actor in (self.main, Caller('child', 'route')):
            with self.assertRaises(ControlDenied):
                self.checkout.submit(actor, 'A', 'success')
        with self.assertRaises(ControlDenied):
            self.binding.logout(self.main)
        self.host.mode = 'mismatch'
        self.assertEqual(self.poll()['status'], 'mismatched')
        self.assertEqual(self.read()['task_states']['A'], 'Q')
        restarted = Lifecycle()
        restarted.mode = 'unknown'
        entry = AwaitTool(SessionBinding(self.root), restarted)
        self.assertEqual(entry.call(self.main, 'A', 'op-1')['status'], 'unknown')
        self.assertEqual(entry.call(self.main, 'A', 'op-1', 'Review supplied materials')['status'], 'unknown')
        self.assertEqual(restarted.launches, 0)
        self.assertEqual(self.read()['task_states'], {'A': 'Q', 'B': 'C'})
        self.host.mode = 'failed'
        self.assertEqual(self.poll()['child_state'], 'FAILED')
        self.assertEqual(self.read()['task_states'], {'A': 'R', 'B': 'C'})

    def test_child_wait_uses_same_supervisor_and_delivery_on_supported_host(self):
        from evolis.continuation import Continuation
        from evolis.external_await import ExternalAwait
        allow_completion = Event()
        self.addCleanup(allow_completion.set)
        timed_wait = self.host.wait
        self.host.wait = lambda handle, *, timeout_seconds: (
            {'completed': allow_completion.wait(2)} if timeout_seconds is None else
            timed_wait(handle, timeout_seconds=timeout_seconds))
        self.await_tool.wake_available = lambda: True
        self.assertEqual(self.await_tool.call(self.main, 'A', 'op-1', 'test', turn_id='started')['status'], 'waiting')
        self.host.mode = 'ready'
        allow_completion.set()
        deadline = monotonic() + 2
        while self.read()['task_states']['A'] == 'Q' and monotonic() < deadline:
            sleep(.01)
        self.assertEqual(self.read()['task_states'], {'A': 'R', 'B': 'C'})
        sent = []
        def deliver(message, *, session_key):
            sent.append((message, session_key))
            return True
        ExternalAwait(self.binding, deliver, lambda: True).sweep()
        self.assertEqual(len(sent), 1)
        message, key = sent[0]
        self.assertEqual(key, 'route')
        completion = Continuation(self.binding, deliver).consume(self.main, 'resumed', message)
        self.assertIn('evolis_await_tool', completion['context'])
        self.assertEqual(self.await_tool.call(self.main, 'A', 'op-1', turn_id='resumed')['status'], 'finished')
        self.assertEqual(self.host.launches, 1)

    def test_launch_outcome_unknown_is_not_replayed(self):
        self.host.mode = 'launch_error'
        self.assertEqual(self.launch()['status'], 'unknown')
        self.assertEqual(self.launch()['status'], 'unknown')
        self.assertEqual(self.host.launches, 1)
        self.assertEqual(self.read()['task_states']['A'], 'Q')

    def test_host_port_and_legacy_tool_share_the_reservation_and_result(self):
        port = self.await_tool.delegation_port(self.main, 'A')
        started_at = 1_800_000_000.25

        def inspect_reservation():
            snapshot = self.read()
            self.assertEqual(snapshot['task_states']['A'], 'Q')
            self.assertEqual(snapshot['decisions'][-1]['status'], 'launching')
            self.assertEqual(snapshot['decisions'][-1]['started_at'], started_at)
            self.assertEqual(snapshot['control']['await'], {'operation_id': 'op-1'})

        self.host.before_return = inspect_reservation
        with patch('evolis.await_tool.time', return_value=started_at):
            port.delegate('op-1', 'host_subagent', 'Review supplied materials')
        self.assertEqual(port.await_operation('op-1'), DelegationResult('pending'))
        self.host.mode = 'ready'
        pending = self.read()
        port.delegate('op-1', 'host_subagent', 'Review supplied materials')
        self.assertEqual(self.read(), pending)  # Submission is not a result read.
        self.assertEqual(self.poll()['status'], 'finished')
        self.assertEqual(port.await_operation('op-1'), DelegationResult('succeeded', 'child output'))
        decisions = [row for row in self.read()['decisions'] if row['kind'] == 'await_operation']
        self.assertEqual({row['started_at'] for row in decisions}, {started_at})
        self.assertNotIn('capability', repr(decisions))
        self.assertEqual(self.host.launches, 1)

    def test_host_port_rejects_rebinding_and_readback_never_launches(self):
        port = self.await_tool.delegation_port(self.main, 'A')
        with self.assertRaises(ValueError):
            port.await_operation('op-1')
        with self.assertRaises(ValueError):
            port.delegate('op-1', MulticaTarget('multica:agent', 'other'), 'test')
        self.assertEqual(self.host.launches, 0)
        self.launch()
        with self.assertRaisesRegex(ControlDenied, 'different delegation'):
            port.delegate('op-1', 'host_subagent', 'Different materials')
        with self.assertRaises(ValueError):
            port.delegate('op-1', MulticaTarget('multica:squad', 'other'), 'Review supplied materials')
        self.host.mode = 'mismatch'
        self.assertEqual(port.await_operation('op-1'), DelegationResult('pending'))
        self.assertEqual(self.read()['task_states']['A'], 'Q')
        self.host.mode = 'failed'
        self.assertEqual(port.await_operation('op-1'), DelegationResult('failed', 'child output'))
        self.assertEqual(self.host.launches, 1)

    def test_host_port_deduplicates_an_indeterminate_launch_after_restart(self):
        port = self.await_tool.delegation_port(self.main, 'A')
        self.host.mode = 'launch_error'
        port.delegate('op-1', 'host_subagent', 'test')
        previous = self.read()
        self.assertEqual(previous['decisions'][-1]['status'], 'unknown')
        restarted = Lifecycle()
        port = AwaitTool(SessionBinding(self.root), restarted).delegation_port(self.main, 'A')
        port.delegate('op-1', 'host_subagent', 'test')
        self.assertEqual(port.await_operation('op-1'), DelegationResult('pending'))
        self.assertEqual(self.read(), previous)
        self.assertEqual((self.host.launches, restarted.launches), (1, 0))

    def test_host_port_reservation_race_only_launches_the_cas_winner(self):
        port = self.await_tool.delegation_port(self.main, 'A')
        store = self.binding.store
        commit = store.commit
        racing_host = Lifecycle()
        rival = AwaitTool(self.binding, racing_host).delegation_port(self.main, 'A')

        def interleave(*args, **kwargs):
            # The competing submit wins after the original admission read but before its CAS.
            with patch.object(store, 'commit', commit):
                rival.delegate('op-1', 'host_subagent', 'test')
                return commit(*args, **kwargs)

        with patch.object(store, 'commit', interleave):
            port.delegate('op-1', 'host_subagent', 'test')
        self.assertEqual((self.host.launches, racing_host.launches), (0, 1))
        self.assertEqual(self.read()['task_states']['A'], 'Q')

    def test_stop_revokes_inflight_result_but_new_poll_can_reconcile(self):
        self.launch()
        self.host.mode = 'ready'
        def stop_and_resume():
            self.binding.store.set_execution(self.run_id, allowed=False)
            self.binding.store.set_execution(self.run_id, allowed=True)
        self.host.before_result = stop_and_resume
        self.assertEqual(self.poll()['status'], 'late')
        self.assertEqual(self.read()['task_states']['A'], 'Q')
        self.assertEqual(self.read()['decisions'][-1]['kind'], 'await_late')
        self.host.before_result = lambda: None
        self.assertEqual(self.poll()['status'], 'finished')

    def test_takeover_keeps_q_and_does_not_transfer_host_handle(self):
        self.launch()
        replacement = Caller('replacement', 'new-route')
        self.host.mode = 'ready'

        def take_over_during_result():
            self.binding.takeover(self.run_id, replacement.session_id,
                                  expected_revision=self.read()['revision'])

        def overlapping_poll():
            self.host.before_result = take_over_during_result
            self.assertEqual(self.poll()['status'], 'late')

        # Both polls entered with the original claim and see the same receipt.
        self.host.before_result = overlapping_poll
        self.assertEqual(self.poll()['status'], 'late')
        self.assertEqual(self.read()['task_states'], {'A': 'Q', 'B': 'C'})
        self.assert_late_terminal()
        with self.assertRaises(ControlDenied):
            self.poll()
        view = self.binding.run(replacement, {'run_id': self.run_id}, CapabilityRegistry({}, {}))
        self.assertEqual((view['state'], view['waiting_operation_id']), ('Q', 'op-1'))
        self.assertEqual(self.read()['control']['await'], {'operation_id': 'op-1'})
        before = self.read()
        lookup = self.binding.operation(replacement, 'op-1')
        self.assertEqual(lookup['outcome'], 'unknown')
        self.assertNotIn('receipt', lookup)
        with self.assertRaises(ControlDenied):
            self.await_tool.call(replacement, 'A', 'op-2', 'No relaunch')
        self.assertEqual(self.read(), before)
        self.assertEqual(self.host.launches, 1)

    def assert_late_terminal(self):
        snapshot = self.read()
        original = next(row for row in snapshot['decisions'] if row['kind'] == 'await_operation')
        entries = [row for row in snapshot['decisions']
                   if (row.get('kind'), row.get('status')) == ('await_late', 'finished')]
        self.assertEqual(len(entries), 1, entries)
        for field in ('run_id', 'task_name', 'operation_id', 'binding_id', 'claim_id', 'correlation_id'):
            self.assertEqual(entries[0][field], original[field])
        self.assertEqual(entries[0]['child_state'], 'SUCCEEDED')
        self.assertEqual(entries[0]['result_hash'], 'a' * 64)
        self.assertEqual(entries[0]['summary'], 'child output')
        self.assertNotIn('capability', repr(entries[0]))

    def test_takeover_then_timeout_audits_terminal_after_await_returns(self):
        replacement = Caller('replacement', 'new-route')
        parent = ContextVar('test_active_parent', default='')
        finished = Event()
        self.addCleanup(finished.set)
        normal_result = self.host.result

        def result(handle):
            self.assertEqual(parent.get(), 'main')
            return normal_result(handle)

        def wait(handle, *, timeout_seconds=None):
            self.assertEqual(parent.get(), 'main')
            if timeout_seconds == 1:
                # The original tool call is in flight when takeover revokes it.
                self.binding.takeover(self.run_id, replacement.session_id,
                                      expected_revision=self.read()['revision'])
                return {'timed_out': True}
            return {'completed': finished.wait(5)}

        self.host.wait = wait
        self.host.result = result
        token = parent.set('main')
        try:
            self.assertEqual(self.launch()['status'], 'late')
        finally:
            parent.reset(token)

        before = self.read()
        self.assertEqual(before['task_states'], {'A': 'Q', 'B': 'C'})
        self.assertEqual(before['control']['await'], {'operation_id': 'op-1'})
        self.assertEqual((before['decisions'][-1]['kind'], before['decisions'][-1]['status']),
                         ('await_late', 'waiting'))
        self.host.mode = 'ready'
        finished.set()
        deadline = monotonic() + 2
        while self.read()['revision'] == before['revision'] and monotonic() < deadline:
            sleep(0.01)
        self.assert_late_terminal()
        after = self.read()
        self.assertEqual(after['revision'], before['revision'] + 1)
        self.assertEqual(after['task_states'], before['task_states'])
        self.assertEqual(after['control'], before['control'])
        self.assertEqual(self.host.launches, 1)

    def test_scope_is_checked_before_host_side_effect(self):
        with self.assertRaises(ControlDenied):
            self.await_tool.call(Caller('child', 'route'), 'A', 'op-1', 'No')
        self.checkout.submit(self.main, 'A', 'success')
        self.checkout.submit(self.main, 'B', 'claim')
        with self.assertRaises(ControlDenied):
            self.await_tool.call(self.main, 'B', 'op-2', 'No')
        self.assertEqual(self.host.launches, 0)
