"""Read-only status for the Run's current, claim-scoped clarify delivery."""
from datetime import datetime, timezone

from evolis.adapters.hermes.clarify_wake import wake_diagnostics
from evolis.adapters.hermes.wake_state import WakeState
from evolis.contracts.dashboard_rollups import RunWakeStatus
from evolis.core.continuation import pending_clarify_wake
from evolis.core.run_events import read_delivery_observations

__all__ = ['current_wake_diagnostics', 'run_wake_status']

_MAX_DISPLAY_BACKOFF = 86400
_OPERATOR_REFUSALS = frozenset(('session_not_local', 'session_closed', 'session_not_found',
                                'session_identity_changed', 'invalid_session_id', 'invalid_profile',
                                'desktop_origin_mismatch', 'profile_mismatch'))


def _receipt_status(observations, offer):
    scope = offer['candidate']
    matching = {row['kind'] for row in observations if row.get('delivery_id') == offer['delivery_id']
                and row.get('binding_id') == scope['binding_id']
                and row.get('task_name') in (None, scope['task_name'])}
    if 'delivery_consumed' in matching:
        return 'consumed'
    if 'delivery_rejected' in matching:
        return 'rejected'
    return 'scheduled' if 'delivery_accepted' in matching else None


def _classify(attempt, retry):
    if attempt.get('status') == 'refused':
        if attempt.get('reason') in _OPERATOR_REFUSALS or attempt.get('next_retry_at') is None:
            return 'rejected'
        return 'backoff' if retry is not None else 'pending'
    if attempt.get('status') == 'scheduled':
        return 'scheduled'
    return 'backoff' if retry is not None else 'pending'


def current_wake_diagnostics(root, snapshot):
    """POLA-230 backend projection: redacted stage, timestamp, reason and retry for this intent."""
    offer = pending_clarify_wake(snapshot, ())
    if not offer:
        return None
    if attempt := WakeState(root).current_attempt(snapshot, offer):
        snapshot = {**snapshot, 'decisions': [*snapshot['decisions'], attempt]}
    diagnostics = wake_diagnostics(snapshot, (), offer=offer)
    return diagnostics if diagnostics['pending'] else None


def run_wake_status(root, snapshot):
    # Check current ownership and generation before reading the observation directory.
    # Resolve without observations only to find the exact delivery to read back; this grants no write authority.
    offer = pending_clarify_wake(snapshot, ())
    if offer is None:
        return None
    rows = read_delivery_observations(root, snapshot['run_id'], snapshot['revision'], offer['delivery_id'])
    state = _receipt_status(rows, offer)
    if state == 'consumed':
        return RunWakeStatus(state=state)
    diagnostics = current_wake_diagnostics(root, snapshot)
    if diagnostics is None:
        return None
    attempt = diagnostics['current_attempt'] or {}
    retry = diagnostics['retry_at']
    delay = attempt.get('backoff_seconds')
    if state == 'scheduled' and attempt.get('status') != 'scheduled':
        return RunWakeStatus(state=state)
    if state is None:
        state = _classify(attempt, retry)
    return RunWakeStatus(
        state=state, reason=attempt.get('reason'),
        retry_at=datetime.fromtimestamp(retry, timezone.utc) if retry is not None else None,
        backoff_seconds=delay if type(delay) is int and 0 < delay <= _MAX_DISPLAY_BACKOFF else None,
    )
