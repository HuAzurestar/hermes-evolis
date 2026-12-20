"""Bounded Run workbench fields; no Gateway attach on the indexed list path."""
from collections.abc import Mapping
from datetime import datetime, timezone

from evolis.adapters.hermes.gateway_bridge import GatewayBridge
from evolis.contracts.dashboard import RunSummary
from evolis.core.continuation_alerts import HOST_APPROVAL
from evolis.core.continuation_state import ExecutionObservation, StateReconciler
from evolis.core.query import QueryNotFound
from evolis.core.session_binding import local_route_profile
from evolis.surfaces.dashboard.dashboard_clarify import pending_clarify

from .read_common import aware_time, is_preview, safe_identifier
from .read_run_wake import run_wake_status

__all__ = ['execution_fields', 'workbench_item']


def execution_fields(state, reason, diagnostic=None):
    if reason == 'no_execution_lease':
        # A failed or skipped observation and an absent lease are not proof of a stopped host.
        diagnostic = 'lease_unverified'
    return dict(execution_state=state, execution_reason=safe_identifier(reason), observation_reason=diagnostic)


def _local_evidence(views, snapshot, session):
    binding = (snapshot.get('control') or {}).get('binding') or {}
    key = binding.get('session_key')
    if (not session or not isinstance(key, str) or local_route_profile(key) != session[0]
            or not binding.get('session_id') or not binding.get('binding_id')):
        return None
    result = GatewayBridge(views.queries.root).session_info(binding['session_id'], attach=False)
    identity = (snapshot['run_id'], snapshot['revision'], binding['binding_id'])
    if result.get('status') == 'dead':
        return ExecutionObservation(*identity, 'dead')
    if result.get('status') != 'ready':
        cause = 'session_not_local' if result.get('reason') == 'session_not_local' else 'host_read_unavailable'
        return ExecutionObservation(*identity, 'degraded', diagnostic=cause)
    return _lease_evidence(identity, result)


def _lease_evidence(identity: tuple[str, int, str], result: Mapping[str, object]):
    lease = result.get('lease_id')
    if not isinstance(lease, str) or not lease:
        return None
    stamp = result.get('lease_expires_at')
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
        return ExecutionObservation(*identity, 'degraded', diagnostic='host_read_unavailable')
    try:
        expiry = datetime.fromtimestamp(stamp, timezone.utc)
    except (ValueError, OSError, OverflowError):
        return ExecutionObservation(*identity, 'degraded', diagnostic='host_read_unavailable')
    return ExecutionObservation(*identity, 'leased', lease, expiry)


def workbench_item(views, row, session, identity_fields, interaction_for):
    base = RunSummary(run_id=row['run_id'], workflow_id=row['workflow'], revision=row['revision'],
                      state=row['state'], control_state=row['control_state'], activity=row['activity'],
                      current_task=row['current_task'], created_at=aware_time(row['created_at']),
                      updated_at=aware_time(row['updated_at']))
    try:
        snapshot = views.queries.run_snapshot(base.run_id)
    except QueryNotFound:
        return base
    if snapshot['revision'] != base.revision:
        return base  # An index refresh must advance identity, state and action evidence together.
    execution = StateReconciler.project(snapshot)
    evidence = None
    if execution.reason == 'no_execution_lease':
        evidence = _local_evidence(views, snapshot, session)
        if evidence:
            execution = StateReconciler.project(snapshot, evidence, now=datetime.now(timezone.utc))
    pending = pending_clarify(snapshot) if session and base.state == 'B' else None
    interaction = interaction_for(snapshot, base.current_task, pending=pending) if pending else None
    return RunSummary.model_validate(base.model_dump() | identity_fields(views, base, snapshot, session) | {
        **execution_fields(execution.state, execution.reason, evidence.diagnostic if evidence else None),
        'status_label': row['status_label'] if execution.reason == HOST_APPROVAL else base.status_label,
        'execution_observed_until': evidence.expires_at if evidence and execution.reason == 'execution_lease' else None,
        'interaction_kind': interaction.kind if interaction else None,
        'wake_delivery': None if is_preview(views) else run_wake_status(views.queries.root, snapshot),
        'answerable': interaction is not None,
        'waiting_since': aware_time(pending[0].get('observed_at')) if interaction and pending else None,
    })
