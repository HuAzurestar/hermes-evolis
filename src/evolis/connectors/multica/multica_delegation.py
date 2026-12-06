"""Multica delegation on an already verified route and durable write slot.

A workflow reconstructs the adapter from the Run's reservation, exact request
and verified comment/child identity. An unresolved reservation is a fence,
not permission to submit again. Provider execution and deliverable acceptance
are separate: even a successful execution still needs workflow verification.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Generic, TypeVar

from ...ports.delegation import (  # noqa: TID252 - relocatable Hermes payload
    DelegationPort,
    DelegationResult,
    DelegationTarget,
    MulticaTarget,
)
from .multica_integration import WorkspaceError, is_uuid

__all__ = ['ExecutionObservation', 'MulticaDelegation', 'direct_execution', 'execution_timestamp']


def execution_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        value = value[:-1] + '+00:00' if value.endswith('Z') else value
        # Multica emits RFC3339Nano; Python 3.10 expects 3 or 6 fractional digits.
        value = re.sub(r'(?<=\d{2}:\d{2}:\d{2})\.(\d+)(?=[+-])',
                       lambda match: '.' + match[1][:6].ljust(6, '0'), value)
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def direct_execution(rows: object, issue_id: str, workspace_id: str, agent_id: str) -> ExecutionObservation:
    """Find the original direct run and scoped candidate continuations."""
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise WorkspaceError('Invalid Multica role runs.')
    direct = [row for row in rows if row.get('kind') == 'direct']
    if not direct:
        return ExecutionObservation()
    if len(direct) != 1:
        raise WorkspaceError('Expected one unambiguous direct run for the dispatched child.')

    def matches(row):
        return is_uuid(row.get('id')) and (row.get('issue_id'), row.get('workspace_id'), row.get('agent_id')) == (
            issue_id, workspace_id, agent_id)

    run = direct[0]
    if not matches(run) or run.get('trigger_comment_id') is not None:
        raise WorkspaceError('The dispatched Agent has not completed its original direct run.')
    followups = tuple(row for row in rows if row.get('kind') == 'comment'
                      and matches(row) and is_uuid(row.get('trigger_comment_id')))
    return ExecutionObservation(run, followups)

_EOF = re.compile(r'\bEOF\b|\bend of (?:file|stream)\b', re.IGNORECASE)


@dataclass(frozen=True)
class ExecutionObservation:
    """Scoped provider rows; only project allowlisted facts into receipts."""

    run: dict[str, Any] | None = None
    followups: tuple[dict[str, Any], ...] = ()
    pending_reason: str | None = None

    def result(self) -> DelegationResult:
        status = self.run and self.run.get('status')
        if status == 'completed':
            return DelegationResult('succeeded')
        if isinstance(status, str) and status in _FAILED:
            return DelegationResult('failed', 'provider_eof' if _provider_eof(self.run) else 'provider_' + status)
        return DelegationResult('pending', self.pending_reason)


_FAILED = frozenset(('failed', 'cancelled', 'canceled', 'interrupted', 'timed_out', 'timeout', 'terminated'))


def _provider_eof(run: Mapping[str, Any] | None) -> bool:
    # Look only at provider error fields on an identified terminal execution,
    # never at a transport exception, comment, output, or transcript.
    if run is None:
        return False
    error = run.get('error')
    detail = (error.get('code'), error.get('message')) if isinstance(error, dict) else (error,)
    return any(isinstance(value, str) and _EOF.search(value[:4096])
               for value in (*detail, run.get('error_code'), run.get('error_message')))


_Anchor = TypeVar('_Anchor')


class MulticaDelegation(DelegationPort, Generic[_Anchor]):
    """One bound Multica operation with a comment or a staged child as anchor.

    `resolve` verifies the exact anchor on the original route. It can submit
    only when passed True, after atomically reserving the existing live Run
    write key; reconstruction from a newer Run must honor that reservation.
    Watchers always pass False. `observe` only reads executions attributable
    to that anchor, leaving verdicts and deliverables to the workflow.
    """

    def __init__(self, operation_id: str, target: MulticaTarget, goal: str, *,
                 resolve: Callable[[bool], _Anchor], observe: Callable[[_Anchor], ExecutionObservation]):
        if not operation_id or target.kind != 'multica:agent' or not is_uuid(target.id) or not goal:
            raise WorkspaceError('Expected one bound Multica Agent delegation and goal.')
        self._binding = (operation_id, target, goal)
        self._resolve = resolve
        self._observe = observe
        self._submitted = False
        self._anchor: _Anchor | None = None
        self.observation = ExecutionObservation()

    @property
    def anchor(self) -> _Anchor:
        if self._anchor is None:
            raise WorkspaceError('The Multica delegation anchor has not been verified.')
        return self._anchor

    def delegate(self, operation_id: str, target: DelegationTarget, goal: str) -> None:
        if (operation_id, target, goal) != self._binding:
            raise WorkspaceError('Delegation operation is bound to a different ID, target or goal.')
        if self._anchor is None:
            first = not self._submitted
            self._submitted = True  # A lost response can only be reconciled by reading.
            self._anchor = self._resolve(first)

    def await_operation(self, operation_id: str) -> DelegationResult:
        if operation_id != self._binding[0]:
            raise WorkspaceError('Unknown Multica delegation operation ID.')
        if self._anchor is None:
            self._anchor = self._resolve(False)
        self.observation = self._observe(self._anchor)
        return self.observation.result()
