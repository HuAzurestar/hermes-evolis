"""Static route metadata and late handler resolution for claimed Task tools."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

__all__ = ['TaskToolRegistry', 'TaskToolRoute', 'TaskToolScope']


@dataclass(frozen=True)
class TaskToolScope:
    workflows: tuple[str, ...]
    task: str | None
    error: str
    after_workspace: bool = False

    def check(self, workflow: str, task: str) -> str | None:
        return None if workflow in self.workflows and task == self.task else self.error


@dataclass(frozen=True)
class TaskToolRoute:
    resolve_handler: Callable[[], Callable[..., Any]]
    scope: TaskToolScope | None = None
    needs_git: bool = True

    def preflight(self, workflow: str, task: str, workspace: str | None) -> str | None:
        if self.scope and not self.scope.after_workspace and (error := self.scope.check(workflow, task)):
            return error
        if self.needs_git and workspace != 'git':
            return 'Workflow 缺少 workspace: git'
        return self.scope.check(workflow, task) if self.scope and self.scope.after_workspace else None


class TaskToolRegistry:
    """Reject duplicate registration; allow explicit workflow-specific overrides."""

    def __init__(self) -> None:
        self._routes: dict[str, TaskToolRoute] = {}
        self._overrides: dict[tuple[str, str], TaskToolRoute] = {}

    def register(self, name: str, route: TaskToolRoute) -> None:
        if name in self._routes:
            raise ValueError(f'Task tool already registered: {name}')
        self._routes[name] = route

    def override(self, workflow: str, name: str, route: TaskToolRoute) -> None:
        key = (workflow, name)
        if name not in self._routes or key in self._overrides:
            raise ValueError(f'Invalid Task tool override: {workflow}/{name}')
        self._overrides[key] = route

    def route(self, workflow: str, name: str) -> TaskToolRoute | None:
        return self._overrides.get((workflow, name), self._routes.get(name))

    def handler(self, workflow: str, name: str) -> Callable[..., Any]:
        route = self.route(workflow, name)
        if route is None:
            raise KeyError(name)
        return route.resolve_handler()

    def capabilities(self) -> dict[str, Callable[..., Any]]:
        return {name: route.resolve_handler() for name, route in self._routes.items()}

    def preflight(self, workflow: str, task: str, name: str, workspace: str | None) -> str | None:
        route = self.route(workflow, name)
        return route.preflight(workflow, task, workspace) if route else None
