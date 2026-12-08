"""Durable no-progress budget evaluated at Hermes turn boundaries."""

from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from .continuation_motion import FinishState
from .continuation_recovery import same_scope

__all__ = ['BUDGET_EVENT', 'BUDGET_PAUSE', 'BUDGET_RECORDS', 'apply_budget', 'budget_guidance', 'sample_budget']

BUDGET_EVENT = 'budget_guard_triggered'
BUDGET_PAUSE = 'work_budget_exhausted'
_SAMPLE = 'work_budget_sample'
BUDGET_RECORDS = frozenset((_SAMPLE, BUDGET_EVENT))
_RESET = frozenset(('logout', 'run_takeover', 'run_stop', 'run_resume', 'run_unblock', 'session_ended'))
_BOOKKEEPING = frozenset((_SAMPLE, BUDGET_EVENT, 'continuation_offer', 'continuation_suspended',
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
