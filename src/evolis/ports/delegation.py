"""Delegation to a host subagent or a configured Multica agent or squad."""

from dataclasses import dataclass
from typing import Literal, Protocol, TypeAlias

__all__ = ['DelegationPort', 'DelegationResult', 'DelegationTarget', 'MulticaTarget']


@dataclass(frozen=True)
class MulticaTarget:
    kind: Literal['multica:agent', 'multica:squad']
    id: str


DelegationTarget: TypeAlias = Literal['host_subagent'] | MulticaTarget


@dataclass(frozen=True)
class DelegationResult:
    state: Literal['pending', 'succeeded', 'failed']
    summary: str | None = None


class DelegationPort(Protocol):
    def delegate(self, operation_id: str, target: DelegationTarget, goal: str) -> None:
        """Submit work identified by a caller-owned operation ID.

        Repeating an identical submission must not create another operation.
        An ID already bound to a different target or goal must be rejected.
        """
        ...

    def await_operation(self, operation_id: str) -> DelegationResult:
        """Read back progress or the result without submitting work again."""
        ...
