from contextvars import ContextVar
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest

from evolis.await_tool import AwaitTool, TOOL
from evolis.checkout import Checkout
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
