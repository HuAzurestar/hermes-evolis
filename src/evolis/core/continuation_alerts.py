"""Scoped stalled-alert receipts shared by writers and projections."""

from typing import Any, cast

__all__ = ['HOST_APPROVAL', 'STALLED_EVENTS', 'stalled_clear', 'stalled_event', 'stalled_receipt']

HOST_APPROVAL = 'hermes_host_approval_blocked'
STALLED_EVENTS = frozenset(('stalled_alert', 'stalled_alert_cleared'))
_SCOPE = ('claim_id', 'binding_id', 'stop_revision')
_BOUNDARY = frozenset(('logout', 'run_takeover', 'run_stop', 'run_resume', 'session_ended', 'run_cancel'))


def stalled_event(row: dict[str, Any]) -> dict[str, Any] | None:
    """Unpack a logical alert or clear only from its matching authoritative result."""
    if row.get('kind') in STALLED_EVENTS:
        return row
    if row.get('kind') == 'interaction_result' and (row.get('from'), row.get('to')) == ('B', 'R'):
        for field, kind in (('stalled_alert_cleared', 'stalled_alert_cleared'),
                            ('host_approval_wait_retained', 'stalled_alert')):
            embedded = row.get(field)
            if isinstance(embedded, dict):
                event = cast('dict[str, Any]', embedded)
                if event.get('kind') == kind and all(
                        key in event and event[key] == row.get(key) for key in ('task_name', *_SCOPE)):
                    return event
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
    Session end alone retires live requests, not the exact claim's terminal host block.
    """
    ended = False
    for index in range((len(decisions) if through is None else through) - 1, -1, -1):
        row = decisions[index]
        event = stalled_event(row)
        if event is not None and not any(key in event and event[key] != scope.get(key) for key in _SCOPE):
            alert: dict[str, Any] = event.get('stalled_alert') or {}
            event_task = alert.get('task_name', event.get('task_name'))
            if event['kind'] == 'stalled_alert_cleared' and event_task in (None, task):
                return None
            if event['kind'] == 'stalled_alert' and event_task == task:
                return (index + 1, event) if not ended or alert.get('reason') == HOST_APPROVAL else None
        if _ends_scope(row, task):
            if row['kind'] == 'session_ended':
                ended = True
                continue
            break
    return None


def stalled_clear(scope: dict[str, Any], *, source: str, observed_at: str) -> dict[str, Any]:
    """An audit fact, not a grant of execution or a budget replenishment."""
    return dict(kind='stalled_alert_cleared', source=source, observed_at=observed_at,
                **{key: scope.get(key) for key in ('task_name', *_SCOPE)})
