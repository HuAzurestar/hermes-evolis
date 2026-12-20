"""Same-session recovery for a consumed continuation; it never resumes a detached Run."""

from collections.abc import Callable
from datetime import datetime, timezone
from hashlib import sha256
from time import time
from typing import Any, NamedTuple, TypedDict, cast
from uuid import uuid4

from .continuation_alerts import HOST_APPROVAL, stalled_receipt
from .run_events import read_observations, record_delivery  # pyright: ignore[reportUnknownVariableType]
from .session_binding import Caller, ControlDenied

__all__ = ['ContinuationRecovery', 'HOST_APPROVAL', 'HOST_APPROVAL_LABELS', 'exhausted_model_retry', 'latest_offer',
           'offer_scope_current', 'retry_input', 'same_scope']

HOST_APPROVAL_LABELS = {'timeout': '宿主审批已过期：工具未执行，重试需重新许可',
                        'cancelled': '宿主审批已撤回：工具未执行，重试需重新许可',
                        'interrupted': '宿主审批已中断：工具未执行，重试需重新许可',
                        'denied': '宿主审批已拒绝：工具未执行，重试需重新许可',
                        'notify_failed': '宿主审批未能送达：工具未执行，需人工恢复'}
_EXTERNAL_ACTIONS = frozenset(('external_review', 'external_role', 'external_release',
                               'external_development', 'child_result'))
_SUSPENDED = 'continuation_suspended'
_RECOVERED = 'continuation_model_recovered'
_DELAYS = (15, 45, 120)


class ApprovalScope(NamedTuple):
    host: str
    run: str
    task: str
    binding: str
    claim: str
    stop: int | None
    session_epoch: int
    hold_revision: int


class ApprovalSnapshot(TypedDict):
    run_id: str
    revision: int
    decisions: list[dict[str, object]]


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


def same_scope(row: dict[str, Any], candidate: dict[str, Any]) -> bool:
    return all(row.get(key) == candidate.get(key) for key in ('task_name', 'binding_id', 'claim_id', 'stop_revision'))


def _invalidates_offer(row: dict[str, Any], offer: dict[str, Any]) -> bool:
    kind, task = row['kind'], offer['task_name']
    return (kind in ('route_refresh', 'session_ended', 'logout', 'run_takeover',
                     'run_stop', 'run_resume', 'run_cancel', 'human_reply_resumed', 'run_unblock')
            or (kind in ('stalled_alert', 'budget_reset') and same_scope(row, offer['candidate']))
            or (row.get('task_name') == task and row.get('from') is not None
                and row.get('to') is not None and row['from'] != row['to'])
            or (kind == 'checkout' and row.get('action') == 'revise' and task in row.get('task_states', {})))


def offer_scope_current(snapshot: dict[str, Any], offer: dict[str, Any]) -> bool:
    # Re-entering a claim or Pending state does not revive a pre-transition offer.
    decisions: list[dict[str, Any]] = snapshot['decisions']
    for row in reversed(decisions):
        if row.get('delivery_id') == offer['delivery_id'] and row['kind'] == 'continuation_offer':
            return True
        if _invalidates_offer(row, offer):
            return False
    return False


def exhausted_model_retry(snapshot: dict[str, Any], scope: dict[str, Any]) -> dict[str, Any] | None:
    """Read the current exhausted suspension without consulting or waking the host."""
    offer = latest_offer(snapshot)
    if not offer or not same_scope(offer['candidate'], scope) or not offer_scope_current(snapshot, offer):
        return None
    suspended: dict[str, Any] | None = _suspension(snapshot, offer)
    if suspended and same_scope(suspended, scope) and suspended['next_retry_at'] is None:
        return suspended
    return None


class ContinuationRecovery:
    def __init__(self, store: Any, candidate: Any, message: Any,
                 automatic_allowed: Callable[[dict[str, Any], dict[str, Any]], bool]) -> None:
        self.store = store
        self.candidate = candidate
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

    def approval_scope(self, snapshot: ApprovalSnapshot, caller: Caller) -> ApprovalScope | None:
        # Ordinary tools need no event log scan. Only a possible external completion needs readback.
        candidate = cast('dict[str, Any] | None', self.candidate(snapshot, caller)[0])
        if candidate and candidate['action'] in _EXTERNAL_ACTIONS:
            candidate = self.candidate(snapshot, caller, self._observations(snapshot))[0]
        if not candidate or not candidate['claim_id'] or candidate['action'] in _EXTERNAL_ACTIONS:
            return None
        rows = snapshot['decisions']
        epoch = next((i for i in range(len(rows), 0, -1) if rows[i - 1]['kind'] == 'session_ended'), 0)
        hold = stalled_receipt(rows, candidate['task_name'], candidate)
        return ApprovalScope(self.host, snapshot['run_id'], candidate['task_name'], candidate['binding_id'],
                             candidate['claim_id'], candidate.get('stop_revision'), epoch, hold[0] if hold else 0)

    def approval_block(self, snapshot: ApprovalSnapshot, caller: Caller, ids: tuple[str, str],
                       receipt: tuple[str, str | None], *, scope: ApprovalScope) -> bool:
        outcome, operation_digest = receipt
        turn_id, call_id = ids
        if self.approval_scope(snapshot, caller) != scope or outcome not in HOST_APPROVAL_LABELS:
            return False
        call = sha256(f'{scope.host}\0{turn_id}\0{call_id}'.encode('utf-8', errors='surrogatepass')).hexdigest()
        if any(row.get('approval_call') == call for row in snapshot['decisions']):
            return False
        alert = {'task_name': scope.task, 'reason': HOST_APPROVAL, 'outcome': outcome,
                 'timestamp': datetime.now(timezone.utc).isoformat()}
        self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'], task_states={},
                          decision={'kind': 'stalled_alert', 'task_name': scope.task, 'binding_id': scope.binding,
                                    'claim_id': scope.claim, 'stop_revision': scope.stop, 'origin_turn_id': turn_id,
                                    'stalled_alert': alert, 'approval_operation_digest': operation_digest,
                                    'approval_call': call})
        return True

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
        if not offer_scope_current(snapshot, offer):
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
