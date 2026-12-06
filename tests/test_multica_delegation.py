import unittest
from unittest.mock import Mock
from uuid import UUID

import test_math_role_dispatch as math_fixtures
from evolis.connectors.git.workspace import WorkspaceError
from evolis.connectors.multica.multica_delegation import ExecutionObservation, MulticaDelegation, direct_execution
from evolis.ports.delegation import DelegationResult, MulticaTarget


def uid(n):
    return str(UUID(int=n))


class MulticaDelegationTests(unittest.TestCase):
    def setUp(self):
        self.target = MulticaTarget('multica:agent', uid(1))
        self.anchor = uid(2)
        self.goal = 'Review one head'
        self.delegation_id = 'review-slot'

    def port(self, resolve, observe):
        return MulticaDelegation(self.delegation_id, self.target, self.goal, resolve=resolve, observe=observe)

    def test_same_slot_never_resubmits_and_rejects_changed_input(self):
        resolve = Mock(side_effect=[WorkspaceError('lost write response'), self.anchor])
        observe = Mock(return_value=ExecutionObservation({'status': 'completed'}))
        port = self.port(resolve, observe)
        with self.assertRaisesRegex(WorkspaceError, 'lost write response'):
            port.delegate(self.delegation_id, self.target, self.goal)
        port.delegate(self.delegation_id, self.target, self.goal)
        port.delegate(self.delegation_id, self.target, self.goal)
        with self.assertRaises(WorkspaceError):
            port.delegate(self.delegation_id, self.target, 'different goal')
        with self.assertRaises(WorkspaceError):
            port.delegate(self.delegation_id, MulticaTarget('multica:agent', uid(3)), self.goal)
        self.assertEqual([call.args for call in resolve.call_args_list], [(True,), (False,)])
        self.assertEqual(port.await_operation(self.delegation_id), DelegationResult('succeeded'))
        observe.assert_called_once_with(self.anchor)

    def test_reconstructed_await_does_not_submit(self):
        resolve = Mock(return_value=self.anchor)
        observe = Mock(side_effect=[ExecutionObservation({'status': 'running', 'error': 'EOF'}),
                                    ExecutionObservation({'status': 'failed', 'error_message': 'unexpected EOF'})])
        port = self.port(resolve, observe)
        self.assertEqual(port.await_operation(self.delegation_id), DelegationResult('pending'))
        self.assertEqual(port.await_operation(self.delegation_id), DelegationResult('failed', 'provider_eof'))
        with self.assertRaises(WorkspaceError):
            port.await_operation('other-slot')
        resolve.assert_called_once_with(False)

    def test_direct_read_rejects_foreign_or_duplicate_runs_and_ignores_output_text(self):
        row = dict(id=uid(3), issue_id=self.anchor, workspace_id=uid(4), agent_id=self.target.id,
                   kind='direct', status='failed', output='unexpected EOF from the transcript')
        args = (self.anchor, uid(4), self.target.id)
        self.assertEqual(direct_execution([row], *args).result(), DelegationResult('failed', 'provider_failed'))
        with self.assertRaisesRegex(WorkspaceError, 'unambiguous'):
            direct_execution([row, row], *args)
        with self.assertRaisesRegex(WorkspaceError, 'original direct run'):
            direct_execution([{**row, 'workspace_id': uid(5)}], *args)

    def test_math_provider_eof_uses_audited_retry_without_automatic_dispatch(self):
        fixture = math_fixtures.MathRoleDispatchTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        execute = fixture.exercise_workflow()
        first = execute({})
        fixture.record_role(first, 'dispatch-eof')
        run = fixture.run_row(first, 301, 'running')
        run['error_message'] = 'unexpected EOF: private provider detail'
        fixture.runs.append(run)
        status_args = {'dispatch_call_id': 'dispatch-eof'}
        self.assertNotIn('provider_failure_reason', execute(status_args))
        run['status'] = 'failed'
        receipt = execute(status_args)
        self.assertEqual(receipt['provider_failure_reason'], 'provider_eof')
        self.assertEqual(receipt['state'], 'retryable_failure')
        self.assertNotIn('private provider detail', repr(receipt))
        retry = execute({'retry_dispatch_call_id': 'dispatch-eof'})
        self.assertEqual(retry['state'], 'retry_authorized')
        self.assertEqual(retry['next_attempt_number'], 2)
        self.assertEqual(fixture.events.count('issue create'), 1)
