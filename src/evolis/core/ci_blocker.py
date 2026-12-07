"""Read the current CI blocker without converting a diagnosis into authority."""

from typing import Any

__all__ = ['current_ci_blocker']


def current_ci_blocker(snapshot: dict[str, Any], task: str | None) -> str | None:
    """Only an exact current claim's provider observation can block the Run."""
    if snapshot['definition']['id'] != 'evolis-development' or task != 'acceptance':
        return None
    control: dict[str, Any] = snapshot['control']
    current_binding: dict[str, Any] = control.get('binding') or {}
    claims: dict[str, dict[str, Any]] = control.get('claims', {})
    binding = current_binding.get('binding_id')
    claim = claims.get(task, {}).get('claim_id')
    if not binding or not claim or snapshot['task_states'].get(task) != 'R':
        return None
    scope = (task, binding, claim, control.get('stop_revision'))
    decisions: list[dict[str, Any]] = snapshot['decisions']
    for row in reversed(decisions):
        if not _scoped_handoff(row, scope):
            continue
        if row.get('error_kind') == 'ci_not_triggered':
            return 'ci_not_triggered'
        if row.get('error_kind') == 'release_ci_not_passing' or row.get('dashboard_approval') is True:
            return None
    return None


def _scoped_handoff(row: dict[str, Any], scope: tuple[Any, ...]) -> bool:
    return (row.get('kind') == 'task_tool_finished' and row.get('tool_name') == 'evolis_development_handoff'
            and not (row.get('late_after_stop') or row.get('late_after_takeover'))
            and tuple(row.get(k) for k in ('task_name', 'binding_id', 'claim_id', 'stop_revision')) == scope)
