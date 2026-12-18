"""Workflow lookup and execution of individual workflow nodes."""

from dataclasses import dataclass, field
from typing import Literal, Protocol

from .payloads import JsonObject

__all__ = ['NodeContext', 'NodeDefinition', 'NodeExecutor', 'NodeKind', 'NodeResult',
           'WorkflowDefinition', 'WorkflowProvider']

NodeKind = Literal['agent', 'deterministic', 'gate', 'external_await']


@dataclass(frozen=True)
class NodeDefinition:
    id: str
    kind: NodeKind
    depends_on: tuple[str, ...] = ()
    config: JsonObject = field(default_factory=dict)


@dataclass(frozen=True)
class WorkflowDefinition:
    id: str
    nodes: tuple[NodeDefinition, ...]


@dataclass(frozen=True)
class NodeContext:
    run_id: str
    operation_id: str
    inputs: JsonObject = field(default_factory=dict)


@dataclass(frozen=True)
class NodeResult:
    state: Literal['pending', 'succeeded', 'failed']
    output: JsonObject = field(default_factory=dict)


class WorkflowProvider(Protocol):
    def get_workflow(self, workflow_id: str) -> WorkflowDefinition | None: ...


class NodeExecutor(Protocol):
    """Execute a single node of the advertised kind, not an entire workflow."""

    @property
    def kind(self) -> NodeKind: ...

    def execute(self, node: NodeDefinition, context: NodeContext) -> NodeResult: ...
