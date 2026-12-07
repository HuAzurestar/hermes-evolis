"""Same-session recovery for a consumed continuation; it never resumes a detached Run."""

from collections.abc import Callable
from datetime import datetime, timezone
from time import time
from typing import Any, cast
from uuid import uuid4

from .run_events import read_observations, record_delivery  # pyright: ignore[reportUnknownVariableType]
from .session_binding import Caller, ControlDenied

__all__ = ['ContinuationRecovery', 'HOST_APPROVAL', 'latest_offer', 'retry_input']

HOST_APPROVAL = 'hermes_host_approval_blocked'
_SUSPENDED = 'continuation_suspended'
_RECOVERED = 'continuation_model_recovered'
_DELAYS = (15, 45, 120)


def latest_offer(snapshot: Any) -> Any:
    return next((row for row in reversed(snapshot['decisions']) if row['kind'] == 'continuation_offer'), None)


def retry_input(offer: Any, token: str) -> bool:
    return token == offer['delivery_id'] or token == offer.get('manual_retry_of')


def _suspension(snapshot: Any, offer: Any) -> Any:
    for row in reversed(snapshot['decisions']):
        if row.get('delivery_id') != offer['delivery_id']:
            continue
        if row['kind'] == _SUSPENDED:
            return row
        if row['kind'] in ('continuation_offer', _RECOVERED):
            return None
    return None


def _scope(candidate: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in candidate.items()
            if key in ('task_name', 'binding_id', 'claim_id', 'stop_revision')}


class ContinuationRecovery:
    def __init__(self, store: Any, candidate: Any, scope_current: Any, message: Any,
                 automatic_allowed: Callable[[dict[str, Any], dict[str, Any]], bool]) -> None:
        self.store = store
        self.candidate = candidate
        self.scope_current = scope_current
        self.message = message
        self.automatic_allowed = automatic_allowed
        self.host = uuid4().hex  # Never give a restarted or peer host an automatic retry reservation.

    def suspend(self, snapshot: Any, caller: Caller, turn_id: str) -> None:
        if not (offer := latest_offer(snapshot)) or _suspension(snapshot, offer):
            return
        observed = self._observations(snapshot)
        if not any(row['kind'] == 'delivery_consumed' and row['delivery_id'] == offer['delivery_id']
                   and row['turn_id'] == turn_id for row in observed):
            return
        if not self._current(snapshot, caller, offer, observed):
            return
        attempt = offer.get('model_retry_attempt', 0)
        self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'], task_states={},
                          decision={'kind': _SUSPENDED, **_scope(offer['candidate']), 'source': 'hermes',
                                    'delivery_id': offer['delivery_id'], 'origin_turn_id': turn_id,
                                    'host': self.host, 'attempt': attempt,
                                    'next_retry_at': time() + _DELAYS[attempt] if attempt < len(_DELAYS) else None})

    def approval_block(self, snapshot: Any, caller: Caller, turn_id: str,
                       receipt: tuple[str, str | None]) -> Any:
        outcome, operation_digest = receipt
        candidate, _ = self.candidate(snapshot, caller, self._observations(snapshot))
        if (not candidate or not candidate['claim_id']
                or candidate['action'] in ('external_review', 'external_role', 'child_result')):
            return None
        last = next((row for row in reversed(snapshot['decisions']) if row['kind'] in (
            'stalled_alert', 'stalled_alert_cleared') and _scope(candidate).items() <= row.items()), None)
        if last and last.get('origin_turn_id') == turn_id:
            return None
        alert = {'task_name': candidate['task_name'], 'reason': HOST_APPROVAL, 'outcome': outcome,
                 'timestamp': datetime.now(timezone.utc).isoformat()}
        self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'], task_states={},
                          decision={'kind': 'stalled_alert', **_scope(candidate), 'origin_turn_id': turn_id,
                                    'stalled_alert': alert, 'approval_operation_digest': operation_digest})
        return alert

    def manual(self, snapshot: Any, caller: Caller, offer: Any, attempt: tuple[str, str],
               observed: Any) -> tuple[Any, Any]:
        turn_id, token = attempt
        suspended = _suspension(snapshot, offer)
        if not suspended or turn_id == suspended['origin_turn_id'] or not retry_input(offer, token):
            return snapshot, offer
        if not self._current(snapshot, caller, offer, observed):
            return snapshot, offer
        return self._reserve(snapshot, offer, suspended, token=token)

    def settle(self, snapshot: Any, turn_id: str) -> None:
        offer = latest_offer(snapshot)
        suspended = _suspension(snapshot, offer) if offer else None
        if suspended and suspended['origin_turn_id'] == turn_id:
            self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'], task_states={},
                              decision={'kind': _RECOVERED, **_scope(offer['candidate']),
                                        'delivery_id': offer['delivery_id'], 'origin_turn_id': turn_id})

    def wake(self, snapshot: Any, ready: Callable[[Caller], bool], inject: Any) -> bool:
        """Reserve before injecting; readiness belongs to the same live Hermes host."""
        offer = latest_offer(snapshot)
        suspended = _suspension(snapshot, offer) if offer else None
        if not offer or not suspended or suspended['host'] != self.host:
            return False
        binding = snapshot['control']['binding']
        caller = Caller(binding['session_id'], binding['session_key'])
        observed = self._observations(snapshot)
        if not self._current(snapshot, caller, offer, observed):
            return False
        if not self.automatic_allowed(snapshot, offer['candidate']):
            return True  # A resumed model must respect the same CI gate and reservation cap.
        due = suspended['next_retry_at']
        if not callable(inject) or due is None or time() < due or not ready(caller):
            return True
        committed, reserved = self._reserve(snapshot, offer, suspended)
        latest = self.store.read(snapshot['run_id'])
        if self._current(latest, caller, reserved, self._observations(latest)):
            accepted = inject(self.message(reserved['delivery_id']), session_key=caller.session_key) is True
            record_delivery(self.store, committed, reserved, 'delivery_accepted' if accepted else 'delivery_rejected',
                            suspended['origin_turn_id'])
        return True

    def _observations(self, snapshot: Any) -> list[dict[str, Any]]:
        return cast('list[dict[str, Any]]', read_observations(self.store, snapshot))

    def _current(self, snapshot: Any, caller: Caller, offer: Any, observed: Any) -> bool:
        if not self.scope_current(snapshot, offer):
            return False
        try:
            return self.candidate(snapshot, caller, observed)[0] == offer['candidate']
        except ControlDenied:
            return False

    def _reserve(self, snapshot: Any, offer: Any, suspended: Any, *, token: str | None = None) -> tuple[Any, Any]:
        reserved = {**offer, 'delivery_id': uuid4().hex, 'origin_turn_id': suspended['origin_turn_id'],
                    'model_retry_attempt': suspended['attempt'] + (token is None)}
        reserved.pop('manual_retry_of', None)
        if token is not None:
            reserved['manual_retry_of'] = token
        committed = self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'],
                                      task_states={}, decision=reserved)
        return committed, reserved
