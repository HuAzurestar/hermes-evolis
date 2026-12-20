"""Diagnostics and host-side delivery of a committed clarify wake."""

from functools import partial
import math
import re
from time import time
from uuid import uuid4

from ...core.continuation import _message, detached_local, in_place_takeover
from .external_wake_cli import wake_guard
from .external_await import WAKE_MAX_SECONDS, WAKE_RETRY_SECONDS, _owns, external_candidate, resume_profile_session
from ...core.run_events import read_observations, record_delivery
from ...core.session_binding import is_local_route
from ...core.run_store import RunConflictError


ATTEMPT = 'clarify_wake_attempt'
RESERVED = 'clarify_wake_reserved'
_WAKE_KINDS = (ATTEMPT, RESERVED, 'external_wake_attempt')
_REASONS = frozenset((
    'native_refused', 'native_injection_error', 'detached_local_session',
    'disabled', 'session_not_local', 'unsupported_platform', 'invalid_session_id',
    'invalid_wake_token', 'invalid_profile', 'cli_unavailable', 'local_state_unavailable',
    'unsafe_lock_directory', 'unsafe_lock_file', 'busy', 'invalid_cooldown', 'cooldown',
    'cooldown_write_failed', 'cli_timeout', 'cli_io_error', 'cli_nonzero_exit',
    'cli_zero_exit', 'cli_resume_refused', 'superseded', 'host_unavailable',
    'gateway_admitted', 'session_closed', 'session_not_found', 'gateway_absent', 'gateway_draining',
    'gateway_not_ready', 'attach_unavailable', 'unsupported_gateway', 'gateway_connect_failed',
    'websocket_client_unavailable', 'gateway_rpc_unavailable', 'gateway_write_unconfirmed',
    'gateway_admission_unconfirmed', 'session_identity_changed', 'runtime_draining',
    'desktop_origin_mismatch', 'profile_mismatch', 'gateway_rpc_refused', 'invalid_gateway_response',
))


def _code(value, allowed, default):
    return value if isinstance(value, str) and value in allowed else default


def _reason(value, default=None):
    return _code(value, _REASONS, default)


def _number(value):
    return value if type(value) is int or (type(value) is float and math.isfinite(value)) else None


def _active(snapshot, observed, offer):
    if not offer:
        return None
    # The resolver must also validate the actual clarify receipt and select
    # only the current intent, never fall back to an older consumed intent.
    binding = (snapshot.get('control') or {}).get('binding') or {}
    candidate = offer['candidate']
    did = offer['delivery_id']
    if (not isinstance(did, str) or not re.fullmatch(r'[0-9a-f]{32}', did)
            or not offer.get('origin_turn_id') or not binding.get('session_id')
            or 'F' in snapshot['task_states'].values()
            or not all(candidate.get(k) for k in ('task_name', 'claim_id', 'binding_id'))
            or not _owns(snapshot, {**candidate, 'session_id': offer['session_id']}, 'R')
            or any(event.get('delivery_id') == did and event['kind'] in ('delivery_consumed', 'delivery_rejected')
                   for event in observed)):
        return None
    control = snapshot['control']
    if detached_local(control):
        return offer, binding, True
    if control.get('session_ended') or not binding.get('session_key'):
        return None
    return offer, binding, False


def _latest(snapshot, did):
    return next((row for row in reversed(snapshot['decisions'])
                 if row['kind'] in (ATTEMPT, RESERVED) and row.get('delivery_id') == did), None)


def _retry_at(last, now):
    deadline = _number((last or {}).get('next_retry_at'))
    return deadline if deadline is not None and now < deadline <= now + WAKE_MAX_SECONDS else None


def _failure_stage(attempt):
    if attempt.get('status') != 'refused':
        return None
    reason = attempt.get('reason')
    if reason in ('session_identity_changed', 'profile_mismatch', 'desktop_origin_mismatch', 'session_not_local'):
        return 'identity'
    if reason in ('gateway_write_unconfirmed', 'gateway_admission_unconfirmed'):
        return 'admission'
    if reason in ('session_not_found', 'session_closed', 'gateway_rpc_refused'):
        return 'resume'
    if reason in ('gateway_absent', 'gateway_not_ready', 'gateway_connect_failed', 'attach_unavailable'):
        return 'attach'
    return 'native' if attempt.get('channel') == 'native' else 'transport'


def wake_diagnostics(snapshot, observations, *, offer=None, now=None):
    """Return redacted diagnostics; ``offer`` is an optional server-side clarify offer.

    The result is safe to render: never includes session routes, host IDs,
    delivery tokens, approval data, provider payloads or raw errors. Pending
    is independent of host availability; an HTTP caller must check both.
    """
    now = time() if now is None else now
    active = _active(snapshot, observations, offer)
    last = _latest(snapshot, active[0]['delivery_id']) if active else None
    retry_at = _retry_at(last, now)
    observation_keys = {(e.get('delivery_id'), e['kind']) for e in observations}
    current_delivery = active[0]['delivery_id'] if active else None
    if not active:
        for task, state in snapshot['task_states'].items():
            finish = external_candidate(snapshot, task) if state == 'R' else None
            if finish and finish.get('delivery_id') and not any(
                    (finish['delivery_id'], kind) in observation_keys for kind in ('delivery_consumed', 'delivery_rejected')):
                current_delivery = finish['delivery_id']
                break
    taken_over = {row.get('delivery_id') for row in snapshot['decisions'] if in_place_takeover(row)}
    completed = set()
    attempts = []
    current_attempt = None
    for row in reversed(snapshot['decisions']):
        kind = row['kind']
        if kind not in _WAKE_KINDS:
            continue
        if kind == ATTEMPT:
            completed.add(row['attempt_id'])
        elif kind == RESERVED and row['attempt_id'] in completed:
            continue
        did = row.get('delivery_id')
        item = {
            'source': 'external' if kind == 'external_wake_attempt' else 'clarify',
            'task_name': row.get('task_name') if row.get('task_name') in snapshot['task_states'] else None,
            'at': _number(row.get('at')),
            'channel': _code(row.get('channel'), ('native', 'cli_resume'), None),
            'status': ('reserved' if kind == RESERVED else
                       _code(row.get('status'), ('scheduled', 'refused', 'skipped'), 'unknown')),
            'reason': _reason(row.get('reason'), 'unknown' if row.get('reason') is not None else None),
            **({'native_reason': 'native_refused'} if row.get('native_reason') == 'native_refused' else {}),
            'backoff_seconds': _number(row.get('backoff_seconds')),
            'next_retry_at': _number(row.get('next_retry_at')),
            'accepted': bool(did and (did, 'delivery_accepted') in observation_keys),
            'consumed': bool(did and (did, 'delivery_consumed') in observation_keys),
        }
        item['failure_stage'] = _failure_stage(item)
        if did in taken_over:
            item['status'] = 'superseded_in_place'
        elif (did, 'delivery_rejected') in observation_keys and not item['consumed']:
            item['status'] = 'rejected'
        elif did != current_delivery and not item['consumed'] and item['status'] in ('scheduled', 'reserved'):
            item['status'] = 'stale'
        if did and did == current_delivery and current_attempt is None:
            current_attempt = item
            if not active and item['status'] == 'refused':
                retry_at = _retry_at(row, now)
        if len(attempts) < 20:
            attempts.append(item)
    return {'revision': snapshot['revision'], 'pending': active is not None,
            'retry_eligible': active is not None and retry_at is None, 'retry_at': retry_at,
            'current_pending': current_delivery is not None, 'current_attempt': current_attempt, 'attempts': attempts}


def _accepted(observed, offer):
    return any(row['kind'] == 'delivery_accepted' and row.get('delivery_id') == offer['delivery_id']
               and row.get('binding_id') == offer['candidate']['binding_id'] for row in observed)


class WakeRetry:
    """Run one delivery attempt using the current trusted Hermes host.

    ``pending(snapshot, observations)`` returns None or an offer with the
    existing continuation envelope (delivery_id, origin_turn_id, candidate)
    plus the original session_id. The candidate must contain task_name,
    binding_id, claim_id and (when set) stop_revision. The resolver must
    require a committed, still-current clarify wake receipt. Its token must
    already be understood by the host's fenced continuation consumer.
    ``available()`` is the host transport/consent gate, not a request flag.
    """

    def __init__(self, binding, *, pending, deliver, available, resume=None, clock=time):
        self.binding = binding
        self.store = binding.store
        self.pending = pending
        self.deliver = deliver
        self.available = available
        self.resume = resume or partial(resume_profile_session, config_store=binding.config)
        self.clock = clock

    def diagnostics(self, run_id):
        snapshot = self.store.read(run_id)
        observed = read_observations(self.store, snapshot)
        return wake_diagnostics(snapshot, observed, offer=self.pending(snapshot, observed), now=self.clock())

    def _target(self, snapshot):
        observed = read_observations(self.store, snapshot)
        return _active(snapshot, observed, self.pending(snapshot, observed))

    def _still_current(self, reservation, target):
        if self.available() is not True:
            return 'host_unavailable'
        current = self.store.read(reservation['run_id'])
        if (current['revision'] != reservation['revision'] or self._target(current) != target
                or _accepted(read_observations(self.store, current), target[0])):
            return 'superseded'
        return None

    def retry(self, run_id, *, expected_revision):
        """Attempt the existing delivery once, respecting cooldown and consent.

        Also usable for initial host delivery after the clarify commit. The
        same token is retried; no task state or binding is changed here. A
        CAS reservation fences concurrent requests and backs off a crashed
        sender. ``scheduled`` is not a continuation consumption receipt.
        """
        snapshot = self.store.read(run_id)
        if type(expected_revision) is not int or snapshot['revision'] != expected_revision:
            return {'status': 'stale'}
        target = self._target(snapshot)
        if not target:
            return {'status': 'not_pending'}
        if self.available() is not True:
            return {'status': 'host_unavailable'}
        offer = target[0]
        did = offer['delivery_id']
        now = self.clock()
        last = _latest(snapshot, did)
        if (retry_at := _retry_at(last, now)) is not None:
            return {'status': 'cooldown', 'retry_at': retry_at}
        before = (last or {}).get('backoff_seconds', 0)
        delay = max(WAKE_RETRY_SECONDS, min(WAKE_MAX_SECONDS, before * 2 if type(before) is int else 0))
        fields = {'attempt_id': uuid4().hex, 'delivery_id': did,
                  'task_name': offer['candidate']['task_name']}
        try:
            reservation = self.store.commit(run_id, expected_revision=expected_revision, task_states={},
                                            decision=dict(fields, kind=RESERVED, at=now,
                                                          backoff_seconds=delay, next_retry_at=now + delay))
        except RunConflictError:
            return {'status': 'stale'}

        message = _message(did)
        outcome = self._deliver_wake(reservation, target, message)
        return self._persist_attempt(run_id, offer, fields, delay, outcome)

    def _persist_attempt(self, run_id, offer, fields, delay, delivery):
        status, channel, reason, native_reason = delivery
        # A native callback or the CLI can consume synchronously and advance
        # the Run. Persist diagnostics on the latest revision, not stale control.
        for _ in range(4):
            current = self.store.read(run_id)
            latest = _latest(current, fields['delivery_id'])
            if not latest or latest.get('attempt_id') != fields['attempt_id'] or latest['kind'] != RESERVED:
                break
            consumed = any(e.get('delivery_id') == fields['delivery_id'] and e['kind'] == 'delivery_consumed'
                           for e in read_observations(self.store, current))
            outcome = 'consumed' if consumed else status
            if consumed and channel == 'cli_resume':
                status, reason = 'scheduled', None
            backoff = WAKE_RETRY_SECONDS if status == 'scheduled' else delay
            at = self.clock()
            try:
                committed = self.store.commit(run_id, expected_revision=current['revision'], task_states={},
                                              decision=dict(fields, kind=ATTEMPT, at=at, status=status,
                                                            reason=reason, channel=channel, native_reason=native_reason,
                                                            backoff_seconds=backoff, next_retry_at=at + backoff))
            except RunConflictError:
                continue
            if status == 'scheduled' and (channel == 'native' or reason == 'gateway_admitted'):
                record_delivery(self.store, committed, offer, 'delivery_accepted', offer['origin_turn_id'])
            return {'status': outcome, 'channel': channel, 'reason': reason}
        return {'status': 'uncertain'}

    def _deliver_wake(self, reservation, target, message):
        _, binding, offline = target
        channel = 'cli_resume' if offline else 'native'
        if reason := self._still_current(reservation, target):
            return 'skipped', channel, reason, None
        if not offline:
            try:
                if self.deliver(message, session_key=binding['session_key']) is True:
                    return 'scheduled', channel, None, None
            except Exception:
                # A transport that raises might already have enqueued it.
                return 'refused', channel, 'native_injection_error', None
        reason = 'detached_local_session' if offline else 'native_refused'
        if not (offline or is_local_route(binding['session_key'])) or self._still_current(reservation, target):
            return 'refused', channel, reason, None
        try:
            with wake_guard(lambda: self._still_current(reservation, target) is None):
                fallback = self.resume(self.binding.profile_root, binding['session_id'], message)
            if fallback.get('status') == 'scheduled' and fallback.get('reason') == 'gateway_admitted':
                return 'scheduled', 'cli_resume', 'gateway_admitted', None if offline else reason
            fallback_reason = _reason(fallback.get('reason'), 'cli_resume_refused')
        except Exception:
            fallback_reason = 'cli_resume_refused'
        return 'refused', 'cli_resume', fallback_reason, None if offline else reason
