import unittest

from evolis import development_delivery as development
from evolis import github_delivery as github
from evolis.core.task_tool_registry import TaskToolRegistry, TaskToolRoute, TaskToolScope
from evolis.task_tools import TASK_TOOL_REGISTRY, preflight_task_tool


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