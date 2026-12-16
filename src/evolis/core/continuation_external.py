"""Read-only correlation of release Await, delivery and subsequent tool readback."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import cast

__all__ = ['ReleaseResult', 'current_completion', 'pending_release']

_Row = Mapping[str, object]
_RELEASE = 'promotion-release'
_PROVIDERS = {'land-promote': _RELEASE, 'landing': 'development-ready-ci'}
_IDENTITY = ('task_name', 'binding_id', 'claim_id', 'session_id', 'provider', 'operation_id', 'started_at', 'target')


@dataclass(frozen=True)
class ReleaseResult:
    run_id: str
    snapshot_revision: int
    revision: int
    delivery_id: str
    binding_id: str
    task: str

    def consumed(self, receipts: Sequence[_Row]) -> bool:
        return any(row.get('kind') == 'delivery_consumed' and row.get('delivery_id') == self.delivery_id
                   and row.get('binding_id') == self.binding_id and row.get('task_name') == self.task
                   for row in receipts)


def _read_back(rows: Sequence[_Row], finish: _Row) -> bool:
    # An old dispatch can arrive late. Require a new, matching admission *after* the completion.
    tool = 'evolis_development_confirm_landing' if finish.get('task_name') == 'landing' else 'evolis_land_promote'
    started: set[str] = set()
    for row in rows:
        if row.get('tool_name') != tool or any(
                row.get(k) != finish.get(k) for k in ('task_name', 'binding_id', 'claim_id')):
            continue
        call = row.get('call_id')
        if not isinstance(call, str) or not call:
            continue
        if row.get('kind') == 'task_tool_started':
            started.add(call)
        elif (row.get('kind') == 'task_tool_finished' and call in started and row.get('status') == 'ok'
              and row.get('stop_revision') == finish.get('stop_revision')
              and not row.get('late_after_stop') and not row.get('late_after_takeover')):
            return True
    return False


def _current_start(rows: Sequence[_Row], owner: _Row) -> int | None:
    # A replay of an earlier start cannot supersede a newer operation on the same claim.
    seen: set[str] = set()
    latest = None
    for index, row in enumerate(rows):
        if row.get('kind') != 'external_operation_started' or any(row.get(k) != v for k, v in owner.items()):
            continue
        operation = row.get('operation_id')
        if isinstance(operation, str) and operation and operation not in seen:
            seen.add(operation)
            latest = index
    return latest


def _pending(rows: Sequence[_Row], index: int, stop: object, run_id: str, revision: int) -> ReleaseResult | None:
    start = rows[index]
    for pos in range(index + 1, len(rows)):
        row = rows[pos]
        if row.get('operation_id') != start['operation_id']:
            continue
        if row.get('kind') == 'run_abort_wait':
            return None
        if (row.get('kind') != 'external_operation_finished' or row.get('status') != 'finished'
                or row.get('stop_revision') != stop or any(row.get(k) != start.get(k) for k in _IDENTITY)):
            continue
        # Use the first completion, not a later copy appended after a successful readback.
        did = row.get('delivery_id')
        if not isinstance(did, str) or not re.fullmatch(r'[0-9a-f]{32}', did):
            return None
        if _read_back(rows[pos + 1:], row):
            return None
        return ReleaseResult(run_id, revision, pos + 1, did, str(row['binding_id']), str(row['task_name']))
    return None


def pending_release(snapshot: _Row, task: str) -> ReleaseResult | None:
    """Session cleanup and route refresh neither revoke a durable wait nor consume its result."""
    if task not in _PROVIDERS or cast(_Row, snapshot['task_states']).get(task) != 'R':
        return None
    control = cast(_Row, snapshot.get('control') or {})
    binding = cast(_Row, control.get('binding') or {})
    claim = cast(Mapping[str, _Row], control.get('claims') or {}).get(task, {})
    owner = dict(task_name=task, provider=_PROVIDERS[task], binding_id=binding.get('binding_id'),
                 session_id=binding.get('session_id'), claim_id=claim.get('claim_id'))
    if (control.get('execution_allowed') is not True or claim.get('binding_id') != owner['binding_id']
            or not all(isinstance(v, str) and v and v != 'unknown' for v in owner.values())):
        return None
    rows = cast(Sequence[_Row], snapshot['decisions'])
    index = _current_start(rows, owner)
    if index is None or snapshot.get('revision') != len(rows):
        return None
    return _pending(rows, index, control.get('stop_revision'), str(snapshot['run_id']), len(rows))


def current_completion(snapshot: _Row, completion: _Row) -> bool:
    """Additional fencing only: never authorize a wake outside the dispatcher's candidate."""
    if completion.get('provider') not in _PROVIDERS.values():
        return True
    result = pending_release(snapshot, str(completion.get('task_name')))
    return result is not None and cast(Sequence[_Row], snapshot['decisions'])[result.revision - 1] == completion
