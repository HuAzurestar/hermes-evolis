"""Exercise an extension through real Run creation, dispatch and Checkout."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from evolis.core.checkout import Checkout
from evolis.core.session_binding import Caller, SessionBinding
from evolis.core.task_tools import dispatch_task_tool
from evolis.core.workflow_registry import ContextVerifier, RevisionPlan, WorkflowHooks, WorkflowRegistry


class WorkflowExtensionTest(unittest.TestCase):
    def test_registered_workflow_uses_same_registry_across_engine(self):
        def guide(snapshot, _view):
            return f"Extension guide for {snapshot['summary']}"

        def revise(request):
            request.authorize(allow_blocked=False)
            return RevisionPlan({request.task: 'P'}, request.metadata)

        def verify(snapshot, task, claim, metadata, _files):
            for row in snapshot['decisions']:
                if (row['kind'], row.get('task_name'), row.get('claim_id'), row.get('call_id')) == (
                    'task_tool_finished', task, claim, metadata.get('call_id'),
                ) and row.get('result') == {'value': 7}:
                    return []
            return ['current claim needs an extension tool receipt']

        registry = WorkflowRegistry()
        registry.register('extension', WorkflowHooks(
            entry_binding=lambda plan: replace(plan, summary='extension summary'),
            guide_fragment=guide, revise_policy=revise,
        ), tools={'extension_echo': lambda _cwd, args: {'value': args['value']}},
            verifiers={'extension.receipt': ContextVerifier(verify)})
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'workflow').mkdir()
            (root / 'task').mkdir()
            (root / 'workflow' / 'extension.yaml').write_text(
                'schema: evolis.workflow/v1\nid: extension\ntasks:\n'
                '  - {id: check, uses: check, rely: []}\n', encoding='utf-8',
            )
            (root / 'task' / 'check.yaml').write_text(
                'title: Check\nguide: Base guide\ntools: [{ref: extension_echo}]\n'
                'acceptance: [{method: extension.receipt}]\n', encoding='utf-8',
            )
            caller = Caller('extension-session', 'extension-route')
            session = SessionBinding(root, registry=registry)
            view = session.run(caller, {'workflow_name': 'extension'}, registry.capabilities())
            self.assertEqual(view['summary'], 'extension summary')
            self.assertEqual(view['guide'], 'Base guide\n\nExtension guide for extension summary')
            checkout = Checkout(session, registry.verifiers())
            claimed = checkout.submit(caller, 'check', 'claim')
            self.assertEqual(claimed['current']['guide_version'], view['guide_version'])
            stale = dispatch_task_tool(session, caller, 'check', 'extension_echo', {'value': 7})
            self.assertTrue(checkout.submit(caller, 'check', 'revise', {'reason': 'fresh claim'})['accepted'])
            checkout.submit(caller, 'check', 'claim')
            self.assertFalse(checkout.submit(caller, 'check', 'success', {'call_id': stale['call_id']})['accepted'])
            result = dispatch_task_tool(session, caller, 'check', 'extension_echo', {'value': 7})
            self.assertTrue(checkout.submit(caller, 'check', 'success', {'call_id': result['call_id']})['accepted'])
            self.assertEqual(session.bound_run(caller)['task_states'], {'check': 'S'})
