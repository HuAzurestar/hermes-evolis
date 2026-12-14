"""Read-only reconciliation of committed state and trusted host observations."""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Protocol

from .ci_blocker import current_ci_blocker
from .continuation_alerts import stalled_receipt
from .continuation_external import ReleaseResult, pending_release
from .continuation_recovery import HOST_APPROVAL, exhausted_model_retry
from .session_binding import local_route_profile, terminal_state  # pyright: ignore[reportUnknownVariableType]
from .work_budget import BUDGET_PAUSE, hard_budget_receipt

__all__ = ['ExecutionObservation', 'ExecutionState', 'GatewayObservationPort', 'StateProjection', 'StateReconciler',
           'gateway_observation']

ExecutionState = Literal['active', 'paused_ghost', 'awaiting', 'needs_human', 'stale_degraded', 'terminal']
_ObservationStatus = Literal['leased', 'idle', 'debug_paused', 'degraded', 'dead', 'approval_pending']


@dataclass(frozen=True)
class ExecutionObservation:
    """Trusted adapter observation for the exact snapshot passed to the adapter.

    A lease ID and aware expiry must come from a live main-session lease, not
    a saved binding, Hook timestamp, accepted delivery or CLI reachability.
    Liveness and approval observations never authorize Active.
    The adapter must drop a revoked lease and may return None if unavailable.
    Neither lease identity nor its input scope is exported in the projection.
    """

    run_id: str
    revision: int
    binding_id: str
    status: _ObservationStatus
    lease_id: str | None = None
    expires_at: datetime | None = None
    diagnostic: Literal['session_not_local', 'host_read_unavailable'] | None = None


@dataclass(frozen=True)
class StateProjection:
    state: ExecutionState
    reason: str


class GatewayObservationPort(Protocol):
    """Read-only slice of the GatewayBridge; never mount, resume, or mutate."""

    def session_info(self, session_id: str) -> dict[str, Any]: ...

    def pending_approvals(self, session_id: str) -> dict[str, Any]: ...


def _gateway_status(gateway: GatewayObservationPort, session_id: str,
                    info: dict[str, Any]) -> _ObservationStatus | None:
    status = info.get('status')
    if status == 'dead':
        return 'dead'
    if status == 'refused' and info.get('reason') == 'invalid_session_id':
        return None  # An older/synthetic ID outside this transport is not proof of host failure.
    if status != 'ready':
        return 'degraded'
    pending = gateway.pending_approvals(session_id)
    if pending.get('status') != 'ready':
        return 'dead' if pending.get('status') == 'dead' else 'degraded'
    return 'approval_pending' if pending.get('approvals') else 'leased' if info.get('lease_id') else 'idle'


def gateway_observation(snapshot: dict[str, Any], gateway: GatewayObservationPort) -> ExecutionObservation | None:
    """Translate current bridge readbacks; reachability is not a lease.

    Do not probe terminal, detached, explicitly paused, or already blocked Runs.
    The Gateway validates local session ownership and the exact Profile itself.
    """
    control: dict[str, Any] = snapshot.get('control') or {}
    binding: dict[str, Any] = control.get('binding') or {}
    session_id, binding_id, key = binding.get('session_id'), binding.get('binding_id'), binding.get('session_key')
    states: dict[str, str] = snapshot['task_states']
    if (terminal_state(snapshot) or control.get('execution_allowed') is not True or control.get('session_ended')
            or any(state in ('B', 'Q') for state in states.values()) or not isinstance(key, str)
            or not local_route_profile(key) or not isinstance(session_id, str) or not isinstance(binding_id, str)):
        return None
    info = gateway.session_info(session_id)
    status = _gateway_status(gateway, session_id, info)
    if status is None:
        return None
    expiry = None
    if status == 'leased':
        try:
            expiry = datetime.fromtimestamp(info['lease_expires_at'], timezone.utc)
        except (KeyError, ValueError, TypeError, OSError, OverflowError):
            status = 'degraded'
    diagnostic = None if status != 'degraded' else (
        'session_not_local' if info.get('reason') == 'session_not_local' else 'host_read_unavailable')
    return ExecutionObservation(snapshot['run_id'], snapshot['revision'], binding_id, status,
                                info.get('lease_id') if expiry is not None else None, expiry, diagnostic)


def _has_identity(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value != 'unknown'


def _host_state(binding: dict[str, Any], observation: ExecutionObservation | None,
                now: datetime) -> StateProjection:
    if not (_has_identity(binding.get('binding_id')) and _has_identity(binding.get('session_id'))
            and _has_identity(binding.get('session_key'))):
        return StateProjection('stale_degraded', 'unverified_binding')
    if observation is None or observation.status == 'idle':
        return StateProjection('paused_ghost', 'no_execution_lease')
    if observation.status == 'debug_paused':
        return StateProjection('paused_ghost', 'debug_paused')
    if observation.status == 'degraded':
        return StateProjection('stale_degraded', 'host_degraded')
    expires = observation.expires_at
    if (observation.status == 'leased' and _has_identity(observation.lease_id)
            and expires is not None and expires.utcoffset() is not None and now.utcoffset() is not None
            and now < expires):
        return StateProjection('active', 'execution_lease')
    return StateProjection('paused_ghost', 'no_execution_lease')


def _observed_block(observation: ExecutionObservation | None) -> StateProjection | None:
    if observation is not None and observation.status == 'dead':
        return StateProjection('stale_degraded', 'host_dead')
    if observation is not None and observation.status == 'approval_pending':
        return StateProjection('needs_human', 'host_approval_pending')
    return None


def _committed_wait(snapshot: dict[str, Any], task: str, control: dict[str, Any]) -> StateProjection | None:
    state = snapshot['task_states'][task]
    if state == 'B':
        return StateProjection('needs_human', 'blocked')
    if state == 'Q':
        wait: dict[str, Any] = control.get('await') or {}
        return _operation_state(snapshot['decisions'], task, wait.get('operation_id'))
    if state not in ('P', 'R'):
        return StateProjection('stale_degraded', 'no_executable_task')
    return None


def _operation_state(decisions: list[dict[str, Any]], task: str, operation: Any) -> StateProjection:
    if _has_identity(operation):
        kinds = ('await_operation', 'external_operation_started', 'external_operation_finished', 'run_abort_wait')
        latest = next((row for row in reversed(decisions) if row['kind'] in kinds
                       and row.get('task_name') == task and row.get('operation_id') == operation), None)
        if latest and latest.get('status') in ('launching', 'waiting'):
            return StateProjection('awaiting', 'outstanding_operation')
    return StateProjection('stale_degraded', 'unverified_wait')


def _diagnostic(snapshot: dict[str, Any], scope: dict[str, Any]) -> StateProjection | None:
    task: str = scope['task_name']
    current = stalled_receipt(snapshot['decisions'], task, scope)
    alert: dict[str, Any] = (current[1].get('stalled_alert') or {}) if current else {}
    reason = alert.get('reason')
    if reason in (HOST_APPROVAL, 'heat_approval_not_requested', 'host_approval_timeout'):
        return StateProjection('needs_human', reason)
    if hard_budget_receipt(snapshot, scope) or reason == BUDGET_PAUSE:
        return StateProjection('paused_ghost', BUDGET_PAUSE)
    if blocker := current_ci_blocker(snapshot, task):
        return StateProjection('stale_degraded', blocker)
    if current or exhausted_model_retry(snapshot, scope):
        return StateProjection('stale_degraded', 'stalled' if current else 'model_retry_exhausted')
    return None


def _release_wait(result: ReleaseResult | None, delivery: tuple[ReleaseResult, bool] | None) -> StateProjection | None:
    if result is None:
        return None
    if delivery is None or delivery[0] != result:
        return StateProjection('paused_ghost', 'external_result_pending_readback')
    if not delivery[1]:
        return StateProjection('paused_ghost', 'external_result_unconsumed')
    return None  # Consumption removes a wait, never grants a lease.


class StateReconciler:
    """One canonical execution state; never reinterprets it as authorization."""

    @staticmethod
    def project(snapshot: dict[str, Any], observation: ExecutionObservation | None = None, *,
                now: datetime | None = None, delivery: tuple[ReleaseResult, bool] | None = None) -> StateProjection:
        """Reconcile a single committed snapshot; no I/O and no inferred lease."""
        if terminal := terminal_state(snapshot):
            return StateProjection('terminal', terminal)
        control: dict[str, Any] = snapshot.get('control') or {}
        if control.get('execution_allowed') is False and control.get('binding'):
            return StateProjection('paused_ghost', 'operator_paused')
        states: dict[str, str] = snapshot['task_states']
        nodes: list[dict[str, Any]] = snapshot['definition']['tasks']
        task = next((node['id'] for node in nodes if states[node['id']] not in ('C', 'S')), None)
        if task is None:
            return StateProjection('stale_degraded', 'no_executable_task')
        if wait := _committed_wait(snapshot, task, control):
            return wait
        return StateReconciler._runnable(snapshot, task, observation, now or datetime.now(timezone.utc), delivery)

    @staticmethod
    def _runnable(snapshot: dict[str, Any], task: str, observation: ExecutionObservation | None,
                  now: datetime, delivery: tuple[ReleaseResult, bool] | None) -> StateProjection:
        control: dict[str, Any] = snapshot.get('control') or {}
        binding: dict[str, Any] = control.get('binding') or {}
        claims: dict[str, dict[str, Any]] = control.get('claims') or {}
        claim = claims.get(task) or {}
        binding_id = binding.get('binding_id')
        if observation is not None and (observation.run_id, observation.revision, observation.binding_id) != (
                snapshot['run_id'], snapshot['revision'], binding_id):
            observation = None  # Stale evidence never becomes a positive lease.
        release = _release_wait(pending_release(snapshot, task), delivery)
        scope = dict(task_name=task, claim_id=claim.get('claim_id'), binding_id=binding_id,
                     stop_revision=control.get('stop_revision'))
        diagnostic = _diagnostic(snapshot, scope)
        # Cleanup retires a live prompt, not a committed failure or an unread external result.
        if control.get('session_ended'):
            observation = None
            if release is None and (not diagnostic or diagnostic.reason != HOST_APPROVAL):
                return StateProjection('stale_degraded', 'session_ended')
        if blocked := _observed_block(observation) or diagnostic or release:
            return blocked
        if not binding or control.get('execution_allowed') is not True:
            return (StateProjection('paused_ghost', 'logged_out') if not binding else
                    StateProjection('stale_degraded', 'execution_unverified'))
        if snapshot['task_states'][task] != 'R':
            return StateProjection('paused_ghost', 'task_not_claimed')
        if not _has_identity(claim.get('claim_id')) or claim.get('binding_id') != binding_id:
            return StateProjection('stale_degraded', 'unverified_claim')
        return _host_state(binding, observation, now)
