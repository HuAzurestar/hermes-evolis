"""Durable no-progress budget evaluated at Hermes turn boundaries."""

from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, cast

from .continuation_alerts import stalled_clear, stalled_receipt
from .continuation_motion import FinishState
from .continuation_recovery import same_scope
from .run_store import RunConflictError, RunStore
from .session_binding import terminal_state  # pyright: ignore[reportUnknownVariableType]

__all__ = ['BUDGET_EVENT', 'BUDGET_PAUSE', 'BUDGET_RECORDS', 'BUDGET_RESET', 'apply_budget', 'budget_guidance',
           'hard_budget_receipt', 'reset_budget', 'sample_budget']

BUDGET_EVENT = 'budget_guard_triggered'
BUDGET_PAUSE = 'work_budget_exhausted'
_SAMPLE = 'work_budget_sample'
BUDGET_RESET = 'budget_reset'
BUDGET_RECORDS = frozenset((_SAMPLE, BUDGET_EVENT, BUDGET_RESET))
_RESET = frozenset(('logout', 'run_takeover', 'run_stop', 'run_resume', 'run_unblock', 'session_ended'))
_BOOKKEEPING = BUDGET_RECORDS | frozenset(('continuation_offer', 'continuation_suspended',
                                       'continuation_model_recovered', 'stalled_alert', 'stalled_alert_cleared'))
_LIMITS = {'terminal_errors': 10, 'events': 120, 'revisions': 3, 'seconds': 1800}


def _epoch(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.timestamp() if parsed.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _window(decisions: list[dict[str, Any]], scope: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    window: list[dict[str, Any]] = []
    unfenced = {**scope, 'stop_revision': None}
    revisions = 0
    collecting = True
    for row in reversed(decisions):
        kind = row['kind']
        if kind in _RESET:
            break
        if kind == BUDGET_RESET and same_scope(row, scope):
            if collecting:
                window.append(row)  # Start the elapsed-time window at the explicit reset.
            break
        if kind == 'checkout' and row.get('action') == 'revise' and row.get('task_name') == scope['task_name']:
            revisions += 1
        if not collecting or row.get('task_name') != scope['task_name']:
            continue
        # Older receipts omit the fence. The reset above and the late flags
        # below still keep pre-stop operations out of the resumed window.
        matched = same_scope(row, scope if 'stop_revision' in row else unfenced)
        if matched and not (row.get('late_after_stop') or row.get('late_after_takeover')):
            window.append(row)
        if row.get('from') in ('B', 'Q') or row.get('action') == 'claim':
            collecting = False
    return window, revisions


def hard_budget_receipt(snapshot: dict[str, Any], scope: dict[str, Any]) -> dict[str, Any] | None:
    """Return the current hard guard, independent of the presentation alert."""
    if not scope.get('claim_id'):
        return None
    window, _ = _window(snapshot['decisions'], scope)
    return next((row for row in window if row['kind'] == BUDGET_EVENT and row.get('severity') == 'hard'), None)


def _reset_scope(snapshot: dict[str, Any]) -> dict[str, Any]:
    control: dict[str, Any] = snapshot.get('control') or {}
    binding: dict[str, Any] = control.get('binding') or {}
    states: dict[str, str] = snapshot['task_states']
    tasks: list[dict[str, Any]] = snapshot['definition']['tasks']
    task = next((node['id'] for node in tasks if states[node['id']] not in ('C', 'S')), None)
    claims: dict[str, dict[str, Any]] = control.get('claims') or {}
    claim = (claims.get(task) or {}) if isinstance(task, str) else {}
    if (terminal_state(snapshot) or not isinstance(task, str) or states[task] != 'R'
            or control.get('execution_allowed') is not True
            or not binding.get('binding_id') or not claim.get('claim_id')
            or claim.get('binding_id') != binding.get('binding_id')):
        raise ValueError('Budget reset requires an execution-enabled Run and its current Running claim.')
    return dict(task_name=task, claim_id=claim['claim_id'], binding_id=binding['binding_id'],
                stop_revision=control.get('stop_revision'))


def reset_budget(store: RunStore, run_id: str, *, expected_revision: int) -> dict[str, Any]:
    """Trusted operator action: reset a triggered budget without granting execution or waking the host."""
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError('expected_revision must be a non-negative integer')
    snapshot = cast('dict[str, Any]', store.read(run_id))  # pyright: ignore[reportUnknownMemberType]
    if snapshot['revision'] != expected_revision:
        raise RunConflictError('Run changed; inspect the current work budget before resetting it.')
    scope = _reset_scope(snapshot)
    task: str = scope['task_name']
    decisions: list[dict[str, Any]] = snapshot['decisions']
    window, _ = _window(decisions, scope)
    if not any(row['kind'] == BUDGET_EVENT for row in window):
        raise ValueError('No triggered work budget for the current claim.')
    now = datetime.now(timezone.utc).isoformat()
    current = stalled_receipt(decisions, task, scope)
    alert: dict[str, Any] = (current[1].get('stalled_alert') or {}) if current else {}
    clear = stalled_clear(scope, source='operator', observed_at=now) if alert.get('reason') == BUDGET_PAUSE else None
    store_port: Any = store
    committed: dict[str, Any] = store_port.commit(
        run_id, expected_revision=expected_revision, task_states={}, followup=clear,
        decision=dict(scope, kind=BUDGET_RESET, source='operator', observed_at=now))
    return dict(run_id=run_id, revision=committed['revision'], task_name=task, changed=True,
                execution_allowed=True, session_connection='unverified')


def sample_budget(snapshot: dict[str, Any], scope: dict[str, Any], *, turn: str, now: datetime,
                  terminal_errors: int) -> tuple[bool, dict[str, Any] | None]:
    if not scope.get('claim_id'):
        return False, None
    window, revisions = _window(snapshot['decisions'], scope)
    elapsed = now.timestamp() - next((at for row in reversed(window)
                                      if (at := _epoch(row.get('timestamp') or row.get('created_at')
                                                       or row.get('observed_at'))) is not None),
                                     now.timestamp())
    existing = [row for row in window if row['kind'] in (_SAMPLE, BUDGET_EVENT)]
    if any(row.get('severity') == 'hard' for row in existing):
        return True, None
    if any(row.get('origin_turn_id') == turn for row in existing):
        return False, None
    total = terminal_errors + sum(int(row.get('terminal_errors', 0)) for row in existing)
    counts = {'terminal_errors': total, 'events': sum(row['kind'] not in _BOOKKEEPING for row in window),
              'revisions': revisions, 'seconds': int(max(0, elapsed))}
    hard = [key for key, limit in _LIMITS.items() if counts[key] >= 2 * limit]
    soft = [key for key, limit in _LIMITS.items() if counts[key] >= limit]
    triggers = hard or (soft if not any(row['kind'] == BUDGET_EVENT for row in existing) else [])
    entry = dict(scope, origin_turn_id=turn, timestamp=now.isoformat(), terminal_errors=terminal_errors)
    if triggers:
        return bool(hard), dict(entry, kind=BUDGET_EVENT, severity='hard' if hard else 'soft', triggers=triggers,
                                counts=counts)
    return False, dict(entry, kind=_SAMPLE) if terminal_errors or not existing else None


def apply_budget(store: Any, state: FinishState) -> FinishState | None:
    snapshot = state.snapshot
    errors = sum(signal.startswith('terminal:') for signal in state.signals.tool_failures)
    hard, entry = sample_budget(snapshot, state.scope, turn=state.signals.turn,
                                now=datetime.now(timezone.utc), terminal_errors=errors)
    if entry is None:
        return None if hard else state
    alert = dict(task_name=state.scope.get('task_name'), reason=BUDGET_PAUSE, timestamp=entry['timestamp'])
    followup = (dict(state.scope, kind='stalled_alert', origin_turn_id=state.signals.turn, stalled_alert=alert)
                if hard else None)
    committed = store.commit(snapshot['run_id'], expected_revision=snapshot['revision'], task_states={},
                             decision=entry, followup=followup)
    if hard and state.signals.on_stalled:
        state.signals.on_stalled(alert)
    return None if hard else replace(state, snapshot=committed)


def budget_guidance(snapshot: dict[str, Any], candidate: dict[str, Any]) -> str:
    if not candidate.get('claim_id'):
        return ''
    window, _ = _window(snapshot['decisions'], candidate)
    if any(row['kind'] == BUDGET_EVENT and row.get('severity') == 'soft' for row in window):
        return (' The Task hit its soft no-progress budget. Make a concrete verified advance, or register the exact '
                'blocker with the current Task rather than repeating failed work.')
    return ''
