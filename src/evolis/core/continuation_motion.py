"""Classify confirmed motion for an ordinary Hermes continuation."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .continuation_recovery import HOST_APPROVAL, latest_offer, same_scope

__all__ = ['FinishSignals', 'FinishState', 'Motion', 'finish_state', 'measure_motion']


@dataclass(frozen=True)
class FinishSignals:
    turn: str
    user_message: str | None = None
    native_async_active: bool = False
    tool_progress: tuple[str, ...] = ()
    tool_failures: tuple[str, ...] = ()
    on_stalled: Callable[[dict[str, Any]], None] | None = None
    on_recovered: Callable[[], None] | None = None
    approved_operations: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class FinishState:
    snapshot: dict[str, Any]
    candidate: dict[str, Any]
    observed: list[dict[str, Any]]
    signals: FinishSignals
    previous: dict[str, Any]
    consumed: dict[str, Any] | None
    alert: dict[str, Any]

    @property
    def scope(self) -> dict[str, Any]:
        return {key: self.candidate[key] for key in ('task_name', 'binding_id', 'claim_id', 'stop_revision')
                if key in self.candidate}

    @property
    def active_alert(self) -> bool:
        return self.alert.get('kind') == 'stalled_alert' and same_scope(self.alert, self.candidate)

    @property
    def approval_recovered(self) -> bool:
        digest = self.alert.get('approval_operation_digest')
        # Even a matching operation must have been approved against this exact hold.
        rows: list[dict[str, object]] = self.snapshot['decisions']
        return bool(digest and self.alert.get('origin_turn_id') != self.signals.turn and any(
            digest == approved and 0 < revision <= len(rows) and rows[revision - 1] is self.alert
            for revision, approved in self.signals.approved_operations))

    @property
    def message(self) -> str:
        return self.signals.user_message.strip() if isinstance(self.signals.user_message, str) else ''


@dataclass(frozen=True)
class Motion:
    revision: int
    worktree: str | None
    seen_tools: set[str]
    new_tools: set[str]
    failures: set[str]
    idle: int

    def receipt(self) -> dict[str, Any]:
        return {'revision': self.revision, 'worktree': self.worktree,
                'tool_signals': sorted(self.seen_tools | self.new_tools), 'consecutive_idle_turns': self.idle,
                **({'tool_failures': sorted(self.failures)} if self.failures else {})}


def finish_state(scope: tuple[dict[str, Any], dict[str, Any]], observed: list[dict[str, Any]],
                 signals: FinishSignals, alert: dict[str, Any]) -> FinishState:
    snapshot, candidate = scope
    consumed = next((row for row in observed if row['kind'] == 'delivery_consumed'
                     and row['turn_id'] == signals.turn and row['binding_id'] == candidate['binding_id']), None)
    return FinishState(snapshot, candidate, observed, signals, latest_offer(snapshot) or {}, consumed, alert)


def _failures(state: FinishState, fingerprint: Callable[[Any], str]) -> set[str]:
    candidate = state.candidate
    turn = state.signals.turn
    failures = set(state.signals.tool_failures)
    if turn and candidate['claim_id']:
        decisions: list[dict[str, Any]] = state.snapshot['decisions']
        failures.update(fingerprint(['task_tool', d['tool_name']]) for d in decisions
                        if d['kind'] == 'task_tool_finished' and d.get('turn_id') == turn
                        and d.get('status') == 'error' and d.get('error_kind') == 'tool_exec_error'
                        and same_scope(d, candidate) and not (d.get('late_after_stop') or d.get('late_after_takeover')))
    return failures


def _pending(state: FinishState, dedup: tuple[bool, bool, bool], prefix: str) -> bool:
    current, automatic, changed = dedup
    if not current or state.previous['candidate'] != state.candidate:
        return False
    outcomes = {row['kind'] for row in state.observed if row.get('delivery_id') == state.previous['delivery_id']}
    if not outcomes.intersection(('delivery_consumed', 'delivery_rejected')):
        return True
    fresh_input = not automatic and (state.consumed or (state.message and prefix not in state.message))
    return not changed and not fresh_input and 'delivery_rejected' in outcomes


def measure_motion(state: FinishState, progress: tuple[int, str | None], *, previous_current: bool,
                   rules: tuple[str, Callable[[Any], str]]) -> Motion | None:
    prefix, fingerprint = rules
    baseline: dict[str, Any] = state.previous.get('motion') or {}
    revision, worktree = progress
    worktree = worktree if worktree is not None else baseline.get('worktree')
    automatic = bool(state.consumed and previous_current and baseline
                     and state.consumed['delivery_id'] == state.previous['delivery_id']
                     and same_scope(state.previous['candidate'], state.candidate))
    new = set(state.signals.tool_progress)
    seen: set[str] = set(baseline.get('tool_signals', ()))
    changed = revision != baseline.get('revision') or worktree != baseline.get('worktree') or bool(new - seen)
    if _pending(state, (previous_current, automatic, changed), prefix):
        return None
    host_wait = state.active_alert and state.alert['stalled_alert'].get('reason') == HOST_APPROVAL
    if (host_wait and not state.approval_recovered) or (state.active_alert and not (changed or host_wait)):
        return None
    idle = 0 if not automatic or changed or host_wait else baseline['consecutive_idle_turns'] + 1
    failures = _failures(state, fingerprint)
    if idle:
        failures.update(baseline.get('tool_failures', ()))
    return Motion(revision, worktree, seen if automatic else set(), new, failures, idle)
