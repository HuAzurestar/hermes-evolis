"""Registration contracts shared by the engine and its composition roots."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .workflow import CapabilityRegistry

__all__ = ['ContextVerifier', 'RevisionPlan', 'WorkflowHooks', 'WorkflowRegistry']

Hook = Callable[..., Any]


@dataclass(frozen=True)
class ContextVerifier:
    """Mark verifiers that take Run and claim context before the payload."""

    verify: Hook

    def __call__(self, *args: Any) -> Any:
        return self.verify(*args)


@dataclass(frozen=True)
class RevisionPlan:
    states: dict[str, str]
    metadata: dict[str, Any]
    facts: dict[str, Any] | None = None


@dataclass(frozen=True)
class WorkflowHooks:
    """Optional behavior selected by the ID in the frozen Run definition."""

    revise_policy: Hook | None = None
    guide_fragment: Hook | None = None
    entry_binding: Hook | None = None
    success_gate: Hook | None = None
    self_test: Hook | None = None


class WorkflowRegistry:
    """Hold explicit registrations without importing workflow implementations.

    Tool and verifier keys are global because frozen Task definitions refer to
    them by name. Policy hooks instead belong to a specific workflow ID.
    """

    def __init__(self) -> None:
        self._workflows: dict[str, WorkflowHooks] = {}
        self._tools: dict[str, Hook] = {}
        self._verifiers: dict[str, Hook] = {}

    def register(
        self,
        workflow_id: str,
        hooks: WorkflowHooks,
        *,
        tools: Mapping[str, Hook] | None = None,
        verifiers: Mapping[str, Hook] | None = None,
    ) -> None:
        if not workflow_id.strip() or workflow_id in self._workflows:
            raise ValueError(f'Invalid or duplicate workflow registration: {workflow_id!r}')
        tools = {} if tools is None else tools
        verifiers = {} if verifiers is None else verifiers
        self._check_names(self._tools, tools)
        self._check_names(self._verifiers, verifiers)
        self._workflows[workflow_id] = hooks
        self._tools.update(tools)
        self._verifiers.update(verifiers)

    @staticmethod
    def _check_names(existing: Mapping[str, Hook], added: Mapping[str, Hook]) -> None:
        for name in added:
            if not name.strip() or name in existing:
                raise ValueError(f'Invalid or duplicate capability registration: {name!r}')

    def hooks(self, workflow_id: str) -> WorkflowHooks:
        return self._workflows.get(workflow_id, WorkflowHooks())

    def tools(self) -> dict[str, Hook]:
        return dict(self._tools)

    def verifiers(self) -> dict[str, Hook]:
        return dict(self._verifiers)

    def capabilities(self) -> CapabilityRegistry:
        """Snapshot capability names for validating Workflow and Task definitions."""
        return CapabilityRegistry(self.tools(), self.verifiers())
