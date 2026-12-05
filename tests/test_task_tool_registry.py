from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from evolis import development_delivery as development
from evolis import github_delivery as github
from evolis.core.checkout import Checkout
from evolis.core.run_store import RunConflictError
from evolis.core.session_binding import Caller, ControlDenied, SessionBinding
from evolis.core.task_tool_registry import TaskToolRegistry, TaskToolRoute, TaskToolScope
from evolis.core.workflow_registry import WorkflowHooks, WorkflowRegistry
from evolis.task_tools import TASK_TOOL_REGISTRY, dispatch_task_tool, preflight_task_tool
from evolis.workspace import WorkspaceError


class TaskToolRegistryTest(unittest.TestCase):
    def test_override_is_explicit_and_cannot_add_or_replace_a_route(self):
        registry = TaskToolRegistry()
        default = TaskToolRoute(lambda: str, needs_git=False)
        special = TaskToolRoute(lambda: int, TaskToolScope(('strict',), 'review', 'wrong Task'))

        with self.assertRaises(ValueError):
            registry.override('strict', 'example', special)
        registry.register('example', default)
        registry.override('strict', 'example', special)
        with self.assertRaises(ValueError):
            registry.register('example', special)
        with self.assertRaises(ValueError):
            registry.override('strict', 'example', default)

        self.assertEqual(registry.capabilities(), {'example': str})
        self.assertIs(registry.handler('other', 'example'), str)
        self.assertIs(registry.handler('strict', 'example'), int)
        self.assertIsNone(registry.preflight('other', 'anything', 'example', None))
        self.assertEqual(registry.preflight('strict', 'wrong', 'example', None), 'wrong Task')
        self.assertIsNotNone(registry.preflight('strict', 'review', 'example', None))
        self.assertIsNone(registry.preflight('strict', 'review', 'example', 'git'))

    def test_preflight_does_not_resolve_handlers_and_invocation_is_late_bound(self):
        provider = []
        registry = TaskToolRegistry()
        registry.register('example', TaskToolRoute(lambda: provider[-1]))
        self.assertIsNone(registry.preflight('workflow', 'task', 'example', 'git'))
        provider.append(str)
        self.assertIs(registry.handler('workflow', 'example'), str)
        provider.append(int)
        self.assertIs(registry.handler('workflow', 'example'), int)

    def test_bundled_preflight_preserves_delivery_and_experiment_scope(self):
        self.assertIs(TASK_TOOL_REGISTRY[github.CANDIDATE], github.execute)
        self.assertIsNone(preflight_task_tool(development.WORKFLOW, 'develop', github.CANDIDATE, 'git'))
        self.assertIsNotNone(preflight_task_tool(development.WORKFLOW, 'review', github.CANDIDATE, 'git'))
        self.assertIsNone(preflight_task_tool('other', 'review', github.CANDIDATE, 'git'))
        self.assertIsNotNone(preflight_task_tool(development.WORKFLOW, 'develop', github.PUSH, 'git'))

        publish = 'evolis_experiment_publish'
        self.assertEqual(preflight_task_tool('other', 'B', publish, None), 'Workflow 缺少 workspace: git')
        self.assertEqual(preflight_task_tool('github-experiment', 'B', publish, 'git'), '仅可用于 github-experiment 的节点 A')
        self.assertIsNone(preflight_task_tool('github-experiment', 'A', publish, 'git'))
        self.assertIsNone(preflight_task_tool('other', 'task', 'evolis_await_tool', None))


class CustomTaskToolDispatchTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / 'workflow').mkdir()
        (root / 'task').mkdir()
        (root / 'workflow' / 'extension.yaml').write_text(
            'schema: evolis.workflow/v1\nid: extension\ntasks:\n'
            '  - {id: first, uses: first, rely: []}\n'
            '  - {id: second, uses: second, rely: [first]}\n', encoding='utf-8',
        )
        for task, tool in [('first', 'extension_echo'), ('second', 'extension_other')]:
            (root / 'task' / f'{task}.yaml').write_text(
                f'title: {task}\nguide: Test\ntools: [{{ref: {tool}}}]\nacceptance: []\n', encoding='utf-8',
            )
        self.echo = Mock(return_value={'answer': 7, 'call_id': 'not-a-receipt'})
        self.other_tool = Mock()
        registry = WorkflowRegistry()
        registry.register('extension', WorkflowHooks(), tools={
            'extension_echo': self.echo, 'extension_other': self.other_tool,
        })
        self.service = SessionBinding(root, registry=registry)
        self.caller = Caller('owner', 'route')
        self.run_id = self.service.run(self.caller, {'workflow_name': 'extension'}, registry.capabilities())['run_id']
        self.checkout = Checkout(self.service, {}, registry=registry)

    def dispatch(self, *, caller=None, task='first', tool='extension_echo', args=None):
        return dispatch_task_tool(self.service, caller or self.caller, task, tool, args or {}, turn_id='tool-turn')

    def test_runtime_receipt_is_tied_to_real_claim_and_binding(self):
        claim = self.checkout.submit(self.caller, 'first', 'claim')['receipt']['claim_id']
        reply = self.dispatch(args={'input': 7})
        self.echo.assert_called_once_with(None, {'input': 7})
        snapshot = self.service.store.read(self.run_id)
        self.assertEqual(snapshot['task_states'], {'first': 'R', 'second': 'C'})
        started, finished = snapshot['decisions'][-2:]
        self.assertEqual([row['kind'] for row in (started, finished)], ['task_tool_started', 'task_tool_finished'])
        for row in (started, finished):
            self.assertEqual(row['call_id'], reply['call_id'])
            self.assertEqual(row['claim_id'], claim)
            self.assertEqual(row['binding_id'], snapshot['control']['binding']['binding_id'])
            self.assertEqual(row['turn_id'], 'tool-turn')
        self.assertEqual(finished['result'], {'answer': 7})
        self.assertEqual(reply['answer'], 7)

    def test_denials_do_not_execute_or_record_a_tool_call(self):
        with self.assertRaisesRegex(ControlDenied, 'no current claim'):
            self.dispatch()
        self.checkout.submit(self.caller, 'first', 'claim')
        with self.assertRaises(ControlDenied):
            self.dispatch(caller=Caller('intruder', 'route'))
        with self.assertRaisesRegex(ControlDenied, 'not authorized'):
            self.dispatch(tool='extension_other')
        with self.assertRaises(WorkspaceError):
            self.dispatch(args={'cwd': str(self.service.profile_root.resolve())})
        self.assertTrue(self.checkout.submit(self.caller, 'first', 'success')['accepted'])
        with self.assertRaises(ControlDenied):
            self.dispatch()
        self.echo.assert_not_called()
        self.other_tool.assert_not_called()
        self.assertFalse(any(row['kind'].startswith('task_tool_')
                             for row in self.service.store.read(self.run_id)['decisions']))

    def test_admission_conflict_does_not_execute_handler(self):
        self.checkout.submit(self.caller, 'first', 'claim')
        stale = self.service.bound_run(self.caller)
        self.assertTrue(self.checkout.submit(self.caller, 'first', 'success')['accepted'])
        self.service.bound_run = Mock(return_value=stale)
        with self.assertRaises(RunConflictError):
            self.dispatch()
        self.echo.assert_not_called()

    def test_frozen_tool_name_is_not_enough_without_a_runtime_registration(self):
        self.checkout.submit(self.caller, 'first', 'claim')
        self.service = SessionBinding(self.service.profile_root)
        with self.assertRaisesRegex(ControlDenied, 'not authorized'):
            self.dispatch()
        self.echo.assert_not_called()

    def test_late_result_keeps_its_original_claim_and_does_not_advance_workflow(self):
        def advance_during_call(_cwd, _args):
            self.assertTrue(self.checkout.submit(self.caller, 'first', 'success')['accepted'])
            return {'answer': 7}

        self.echo.side_effect = advance_during_call
        claim = self.checkout.submit(self.caller, 'first', 'claim')['receipt']['claim_id']
        reply = self.dispatch()
        snapshot = self.service.store.read(self.run_id)
        self.assertEqual(snapshot['task_states'], {'first': 'S', 'second': 'P'})
        self.assertEqual(snapshot['decisions'][-1]['claim_id'], claim)
        self.assertEqual(snapshot['decisions'][-1]['call_id'], reply['call_id'])