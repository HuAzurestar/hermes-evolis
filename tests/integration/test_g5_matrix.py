"""First-gate golden traces: real assets, local Git, store, routes and verifiers.

Only replace external issue I/O, repository selection and the remote origin check.
Admission failures are read-only. A rejected verifier *does* commit a receipt.
"""

import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import test_release_promotion as local_git

from evolis.connectors.git.workspace import WorkspaceError
from evolis.connectors.multica import multica_intake
from evolis.core import session_binding, task_tools
from evolis.core.assets.asset_install import CAPABILITIES
from evolis.core.checkout import BUILTIN_ACCEPTANCE, Checkout
from evolis.core.run_store import RunConflictError
from evolis.core.session_binding import Caller, ControlDenied, SessionBinding
from evolis.core.session_entry import EntryPlan
from evolis.core.task_tool_registry import TaskToolRegistry
from evolis.core.workflow_registry import ContextVerifier
from evolis.workflows.release_promote import release_promotion

from .g5_cases import FLOWS, copy_bundle


class HeartMatrix(unittest.TestCase):
    def setUp(self):
        # The promotion fixture has a local bare origin and pinned heat tag.
        self.git = local_git.ReleasePromotionTests()
        self.addCleanup(self.git.doCleanups)
        self.git.setUp()
        root = self.git.work.parent / 'profile'
        root.mkdir()
        copy_bundle(root)
        (root / '.env').write_text('TEST_REPO_DIR=../work\nWORKSPACE_ROOT=../trees\n', encoding='utf-8')
        self.caller = Caller('g5', 'route')
        self.service = SessionBinding(root, entry_planner=self.plan)
        self.checkout = Checkout(self.service, BUILTIN_ACCEPTANCE)

    @staticmethod
    def plan(args, summary, *, expected_issue):
        flow = args['workflow_name']
        if flow == 'evolis-release-promote':
            issue = {'issue_id': str(uuid4()), 'workspace_id': str(uuid4()),
                     'roles': {'reviewer': {'agent_id': str(uuid4())}}}
            return EntryPlan(flow, summary, scope={'tracker': 'multica', 'issue': issue})
        return EntryPlan(flow, summary)

    def read(self):
        return self.service.bound_run(self.caller)

    def denied(self, message, operation, *args, error=ControlDenied):
        before = self.read()
        with self.assertRaises(error) as raised:
            operation(*args)
        self.assertIs(type(raised.exception), error)
        self.assertEqual(str(raised.exception), message)
        self.assertEqual(self.read(), before)

    def submit(self, action, metadata=None):
        return self.checkout.submit(self.caller, self.task, action, metadata)

    def tool(self, name, args):
        return task_tools.dispatch_task_tool(self.service, self.caller, self.task, name, args)

    def open_flow(self, flow):
        self.task, self.successor = FLOWS[flow]
        start = {'workflow_name': flow}
        with patch.object(session_binding, 'multica_binding', wraps=multica_intake.binding) as audit:
            view = self.service.run(self.caller, start, CAPABILITIES)
            self.assertEqual(audit.call_count, 1)
        self.assertEqual((view['task_name'], view['state'], self.read()['revision']), (self.task, 'P', 0))
        self.denied('This session already controls a Run. Log out before creating another.',
                    self.service.run, self.caller, start, CAPABILITIES)
        self.denied('An effective claim is required.', self.submit, 'success')
        claim = self.submit('claim')['receipt']
        self.assertEqual((claim['from'], claim['to'], claim['revision']), ('P', 'R', 1))
        reasons = {
            'evolis-release-promote': (ControlDenied,
                                       'Promotion revision requires a current review or land-promote claim and a reason only.'),
            'math-paper': (WorkspaceError, 'Only the math-paper review task can confirm a PDF decision.'),
        }
        exception, message = reasons.get(flow, (ControlDenied,
                                               'Revision requires a current review, acceptance or landing claim and a reason only.'))
        self.denied(message, self.submit, 'revise', {'reason': 'premature'}, error=exception)
        self.denied('Tool is not authorized for the current task/worktree.', self.tool, 'undeclared', {})
        authorized = 'evolis_prepare_promote' if self.task == 'prepare-promote' else 'evolis_multica_issue_bind'
        self.stale = self.read()
        self.authorized = authorized
        with patch.object(task_tools, '_ROUTES', TaskToolRegistry()):
            self.denied('Tool is not authorized for the current task/worktree.', self.tool, authorized, {})

    def reject_receipt(self, method, reason):
        self.verify = Mock(wraps=BUILTIN_ACCEPTANCE[method])
        self.checkout = Checkout(self.service, {**BUILTIN_ACCEPTANCE, method: ContextVerifier(self.verify)})
        result = self.submit('success', {'work_content': 'fixture', 'call_id': 'stale'})
        self.verify.assert_called_once()
        self.assertFalse(result['accepted'])
        row = result['receipt']
        self.assertEqual((row['from'], row['to'], row['missing'], row['revision']),
                         ('R', 'R', [f'{method}: {reason}'], 2))
        self.assertEqual(self.read()['task_states'][self.successor], 'C')
        current = self.read()
        with (patch.object(self.service, 'bound_run', return_value=self.stale),
              self.assertRaises(RunConflictError) as conflict):
            self.tool(self.authorized, {})
        self.assertIs(type(conflict.exception), RunConflictError)
        self.assertEqual(str(conflict.exception), f"Run {current['run_id']}: expected revision 1, found 2")
        self.assertEqual(self.read(), current)

    def advance(self, result, revision):
        metadata = {'call_id': result['call_id']}
        if self.task == 'intake':
            metadata['work_content'] = 'fixture'
        accepted = self.submit('success', metadata)
        self.assertTrue(accepted['accepted'], accepted)
        self.assertEqual(self.verify.call_count, 2)
        row = accepted['receipt']
        self.assertEqual((row['from'], row['to'], row['missing'], row['revision']), ('R', 'S', [], revision))
        snapshot = self.read()
        self.assertEqual((snapshot['revision'], snapshot['task_states'][self.successor]), (revision, 'P'))
        trace = [(d['kind'], d.get('status')) for d in snapshot['decisions']]
        pair = [('task_tool_started', None), ('task_tool_finished', 'ok')]
        self.assertEqual(trace, [('checkout', None)] * 2 + pair * (2 if self.task == 'intake' else 1)
                         + [('checkout', None)])

    def test_multica_intake(self):
        for flow in ('evolis-development', 'generic-pr-development', 'math-paper'):
            with self.subTest(flow=flow):
                self.caller = Caller(flow, 'route')
                self.open_flow(flow)
                self.reject_receipt('evolis.development_intake', 'Do not supply a Multica receipt for direct work content.')
                ids = {'workspace_id': str(uuid4()), 'issue_id': str(uuid4())}
                issue = dict(ids, project_id=str(uuid4()), repository='fixture/repo', identifier='TEST-1')
                with (patch.object(multica_intake, '_fetch', return_value=issue),
                      patch.object(multica_intake, 'resolve_issue', return_value=issue),
                      patch.object(task_tools, 'execute_multica', wraps=multica_intake.execute) as audit):
                    self.tool('evolis_multica_issue_bind', ids)
                    result = self.tool('evolis_multica_issue_details', {})
                    self.assertEqual(audit.call_count, 2)
                self.assertEqual(result['issue_id'], ids['issue_id'])
                self.advance(result, 7)

    def test_promotion(self):
        self.open_flow('evolis-release-promote')
        self.reject_receipt('evolis.release_prepare_promote',
                            'A current ready receipt from the declared stage tool is required.')
        with (patch.object(release_promotion, '_origin', return_value=release_promotion.EVOLIS_REPO),
              patch.object(release_promotion, 'execute', wraps=release_promotion.execute) as audit):
            result = self.tool('evolis_prepare_promote', {'source_branch': self.git.source, 'target': 'develop'})
            self.assertEqual(audit.call_count, 1)
        self.assertTrue(result.get('ready'), result)
        self.assertEqual(result['source_sha'], self.git.heat)
        self.advance(result, 5)

    def test_default_checkout_policy_hooks(self):
        for flow in FLOWS:
            with self.subTest(flow=flow):
                hooks = self.checkout.registry.hooks(flow)
                self.assertTrue(callable(hooks.revise_policy))
                self.assertEqual(callable(hooks.self_test), flow in ('evolis-development', 'generic-pr-development'))
                self.assertEqual(callable(hooks.success_gate), flow == 'math-paper')
                if hooks.self_test:
                    head = self.git.heat
                    receipt = dict(kind='checkout', task_name='develop', action='success', to='S',
                                   metadata={'head_sha': head})
                    snapshot = {'task_states': {'develop': 'S'}, 'decisions': [receipt]}
                    self.assertEqual(hooks.self_test(snapshot, {'head_sha': head}), [])
                    self.assertEqual(hooks.self_test(snapshot, {'head_sha': self.git.base}),
                                     ['Self-test must report the exact frozen candidate head_sha.'])
                if hooks.success_gate:
                    snapshot = {'definition': {'id': flow}, 'decisions': []}
                    self.assertEqual(hooks.success_gate(self.service.profile_root, snapshot, 'review', 'claim', {}),
                                     ['Current human PDF decision: Use the current verified human PDF decision receipt.'])

    def test_missing_frozen_verifier_is_an_error_not_success(self):
        for flow, (task, successor) in FLOWS.items():
            with self.subTest(flow=flow):
                caller = Caller(flow, 'route')
                self.service.run(caller, {'workflow_name': flow}, CAPABILITIES)
                gate = Checkout(self.service, {})
                gate.submit(caller, task, 'claim')
                result = gate.submit(caller, task, 'success', {'work_content': 'fixture', 'call_id': 'test'})
                name = 'evolis.development_intake' if task == 'intake' else 'evolis.release_prepare_promote'
                self.assertFalse(result['accepted'])
                self.assertEqual(result['receipt']['error'],
                                 f'Acceptance method {name} could not run or returned an invalid result.')
                snapshot = self.service.bound_run(caller)
                states = snapshot['task_states']
                self.assertEqual((snapshot['revision'], states[task], states[successor]), (2, 'E', 'C'))
