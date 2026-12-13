"""Scoped stalled-alert receipts shared by writers and projections."""

from collections.abc import Sequence
from typing import Any, cast

__all__ = ['STALLED_EVENTS', 'crosses_boundary', 'stalled_clear', 'stalled_event', 'stalled_receipt']

STALLED_EVENTS = frozenset(('stalled_alert', 'stalled_alert_cleared'))
_SCOPE = ('claim_id', 'binding_id', 'stop_revision')
_BOUNDARY = frozenset(('logout', 'run_takeover', 'run_stop', 'run_resume', 'session_ended', 'run_cancel'))


def crosses_boundary(decisions: Sequence[dict[str, object]], start: int, end: int) -> bool:
    """Never carry a hold across a session or authority boundary."""
    return any(decisions[i]['kind'] in _BOUNDARY for i in range(start, end))


def stalled_event(row: dict[str, Any]) -> dict[str, Any] | None:
    """Unpack a logical clear only from its matching authoritative B -> R result."""
    if row.get('kind') in STALLED_EVENTS:
        return row
    embedded = row.get('stalled_alert_cleared')
    if (row.get('kind') == 'interaction_result' and (row.get('from'), row.get('to')) == ('B', 'R')
            and isinstance(embedded, dict)):
        clear = cast('dict[str, Any]', embedded)
        if clear.get('kind') == 'stalled_alert_cleared' and all(
                key in clear and clear[key] == row.get(key) for key in ('task_name', *_SCOPE)):
            return clear
    return None


def _ends_scope(row: dict[str, Any], task: str) -> bool:
    return row['kind'] in _BOUNDARY or (row.get('task_name') == task and (
        (row['kind'] == 'checkout' and row.get('action') == 'claim')
        or (row.get('from') is not None and row.get('to') is not None and row['from'] != row['to'])))


def stalled_receipt(decisions: list[dict[str, Any]], task: str, scope: dict[str, Any], *,
                    through: int | None = None) -> tuple[int, dict[str, Any]] | None:
    """Latest scoped alert before a transition, or None after a clear.

    ``through`` is the inclusive one-based upper bound. Use the revision before
    a validated wait to inspect an alert that was current on entry into B.
    Older journals omitted some of the scope keys; preserve their read semantics.
    """
    for index in range((len(decisions) if through is None else through) - 1, -1, -1):
        row = decisions[index]
        # A business answer can retain the original alert across R -> B -> R.
        # Resolve the existing receipt, without counting a second host request.
        revision = index + 1
        retained = row.get('retained_host_alert_revision')
        if row['kind'] == 'interaction_result' and row.get('task_name') == task and type(retained) is int:
            if (not 0 < retained <= index or any(row.get(key) != scope.get(key) for key in _SCOPE)
                    or crosses_boundary(decisions, retained, index)):
                break
            revision = retained
        event = stalled_event(decisions[revision - 1])
        if event is not None and not any(key in event and event[key] != scope.get(key) for key in _SCOPE):
            alert: dict[str, Any] = event.get('stalled_alert') or {}
            event_task = alert.get('task_name', event.get('task_name'))
            if event['kind'] == 'stalled_alert_cleared' and event_task in (None, task):
                return None
            if event['kind'] == 'stalled_alert' and event_task == task:
                return revision, event
        if _ends_scope(row, task):
            break
    return None


def stalled_clear(scope: dict[str, Any], *, source: str, observed_at: str) -> dict[str, Any]:
    """An audit fact, not a grant of execution or a budget replenishment."""
    return dict(kind='stalled_alert_cleared', source=source, observed_at=observed_at,
                **{key: scope.get(key) for key in ('task_name', *_SCOPE)})
