"""Scoped stalled-alert receipts shared by writers and projections."""

from typing import Any, cast

__all__ = ['HOST_APPROVAL', 'STALLED_EVENTS', 'retain_host_wait', 'stalled_clear', 'stalled_event', 'stalled_receipt']

HOST_APPROVAL = 'hermes_host_approval_blocked'

STALLED_EVENTS = frozenset(('stalled_alert', 'stalled_alert_cleared'))
_SCOPE = ('claim_id', 'binding_id', 'stop_revision')
_BOUNDARY = frozenset(('logout', 'run_takeover', 'run_stop', 'run_resume', 'session_ended', 'run_cancel'))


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


def _uninterrupted(decisions: list[dict[str, object]], start: int, end: int) -> bool:
    return not any(decisions[i]['kind'] in _BOUNDARY for i in range(start, end))


def retain_host_wait(decisions: list[dict[str, object]], prior: tuple[int, dict[str, object]],
                     result: dict[str, object]) -> bool:
    """A form reply acknowledges a question, not a tool. Never duplicate the host event."""
    revision, row = prior
    if cast('dict[str, object]', row['stalled_alert']).get('reason') != HOST_APPROVAL:
        return False
    if _uninterrupted(decisions, revision, len(decisions)):
        result['host_approval_wait_retained'] = {'original_approval_revision': revision}
    return True  # Even an obsolete prompt is not a successful recovery.


def _retained(decisions: list[dict[str, object]], index: int, task: str,
              scope: dict[str, object]) -> tuple[int, dict[str, object]] | None:
    row = decisions[index]
    pointer = row.get('host_approval_wait_retained')
    if (row.get('kind') != 'interaction_result' or (row.get('from'), row.get('to')) != ('B', 'R')
            or not isinstance(pointer, dict)):
        return None
    revision = cast('dict[str, object]', pointer).get('original_approval_revision')
    if type(revision) is not int or not 0 < revision < index:
        return None
    original = decisions[revision - 1]
    expected = {key: scope.get(key) for key in _SCOPE} | {'task_name': task}
    if (original.get('kind') != 'stalled_alert' or not expected.items() <= row.items()
            or not expected.items() <= original.items() or not _uninterrupted(decisions, revision, index)):
        return None
    alert = cast('dict[str, object]', original.get('stalled_alert') or {})
    if alert.get('reason') != HOST_APPROVAL or any(
            stalled_event(item) is not None and item.get('task_name') == task for item in decisions[revision:index]):
        return None
    return revision, original


def stalled_receipt(decisions: list[dict[str, Any]], task: str, scope: dict[str, Any], *,
                    through: int | None = None) -> tuple[int, dict[str, Any]] | None:
    """Latest scoped alert before a transition, or None after a clear.

    ``through`` is the inclusive one-based upper bound. Use the revision before
    a validated wait to inspect an alert that was current on entry into B.
    Older journals omitted some of the scope keys; preserve their read semantics.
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
        if row['kind'] == 'session_ended':
            ended = True
        elif _ends_scope(row, task):
            return _retained(decisions, index, task, scope)
    return None


def stalled_clear(scope: dict[str, Any], *, source: str, observed_at: str) -> dict[str, Any]:
    """An audit fact, not a grant of execution or a budget replenishment."""
    return dict(kind='stalled_alert_cleared', source=source, observed_at=observed_at,
                **{key: scope.get(key) for key in ('task_name', *_SCOPE)})
