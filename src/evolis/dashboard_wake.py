"""Dashboard read model and host-side delivery of a committed clarify wake.

The clarify/continuation engine owns the offer and its consumption. HTTP must
check operator authority (including its normal POST/CSRF protection) before
calling a trusted, profile-scoped WakeRetry. Never construct a host or an
Offer from HTTP inputs. A wake does not approve, submit, or reopen a form.
"""

import math
import re
import shlex
from html import escape
from time import time
from uuid import uuid4

from .continuation import LOCAL_ROUTE, _message, detached_local
from .external_await import WAKE_MAX_SECONDS, WAKE_RETRY_SECONDS, _owns, external_candidate
from .external_wake_cli import resume_local_session
from .run_events import read_observations, record_delivery
from .run_store import RunConflictError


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
            if finish and finish.get('delivery_id') and (finish['delivery_id'], 'delivery_consumed') not in observation_keys:
                current_delivery = finish['delivery_id']
                break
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
            'backoff_seconds': _number(row.get('backoff_seconds')),
            'next_retry_at': _number(row.get('next_retry_at')),
            'accepted': bool(did and (did, 'delivery_accepted') in observation_keys),
            'consumed': bool(did and (did, 'delivery_consumed') in observation_keys),
        }
        if did and did == current_delivery and current_attempt is None:
            current_attempt = item
            if not active and item['status'] == 'refused':
                retry_at = _retry_at(row, now)
        if len(attempts) < 20:
            attempts.append(item)
    return {'revision': snapshot['revision'], 'pending': active is not None,
            'retry_eligible': active is not None and retry_at is None, 'retry_at': retry_at,
            'current_pending': current_delivery is not None, 'current_attempt': current_attempt, 'attempts': attempts}


def detached_retry(profile_root, run_id, expected_revision):
    """Dashboard process can wake a detached local session without a live TUI."""
    from .continuation import pending_clarify_wake
    from .session_binding import SessionBinding

    binding = SessionBinding(profile_root)

    def pending(snapshot, observed):
        if detached_local(snapshot.get('control') or {}):
            return pending_clarify_wake(snapshot, observed)
        return None  # A separate process cannot decide native refusal.

    return WakeRetry(binding, pending=pending, deliver=None, available=lambda: True).retry(
        run_id, expected_revision=expected_revision)


def request_retry(store, run_id, fields):
    """Fence a browser retry to the existing wake, without bypassing backoff."""
    from .continuation import pending_clarify_wake

    snapshot = store.read(run_id)
    if fields != {'run_id': [run_id], 'revision': [str(snapshot['revision'])]}:
        raise RunConflictError('The wake request is stale.')
    observed = read_observations(store, snapshot)
    offer = pending_clarify_wake(snapshot, observed)
    if not wake_diagnostics(snapshot, observed, offer=offer)['retry_eligible'] or offer is None:
        raise RunConflictError('No retry is eligible in this revision.')
    return store.commit(run_id, expected_revision=snapshot['revision'], task_states={},
                        decision={'kind': 'clarify_wake_requested', 'source': 'evolis_dashboard',
                                  'task_name': offer['task_name'], 'delivery_id': offer['delivery_id']})


def wake_panel(store, snapshot, profile, token):
    from .continuation import pending_clarify_wake

    observed = read_observations(store, snapshot)
    offer = pending_clarify_wake(snapshot, observed)
    view = wake_diagnostics(snapshot, observed, offer=offer)
    if not view['current_pending'] and not view['attempts']:
        return ''
    session = (snapshot.get('control', {}).get('binding') or {}).get('session_id')
    items = []
    last = view['current_attempt'] if view['current_pending'] else next(iter(view['attempts']), None)
    if last:
        channel = {'native': '原生注入', 'cli_resume': 'CLI 恢复'}.get(last['channel'], '唤醒')
        status = ('已恢复原会话' if last['consumed'] else
                  {'scheduled': '已调度，等待会话确认', 'refused': '失败', 'reserved': '正在尝试'}.get(
                      last['status'], '未完成'))
        reason = f' · <code>{escape(last["reason"])}</code>' if last['reason'] else ''
        items.append(f'<p>{channel}：{status}{reason}</p>')
    elif view['current_pending']:
        items.append('<p>待唤醒</p>')
    if view['retry_at']:
        seconds = max(1, math.ceil(view['retry_at'] - time()))
        items.append(f'<p>退避等待中 · 约 {seconds} 秒后可重试，请刷新。</p>')
    if session:
        command = shlex.join(['hermes', '--profile', profile, 'chat', '--resume', session])
        items.append(f'<p>原会话：<code>{escape(session)}</code></p>'
                     f'<label>手动恢复命令<input type="text" readonly value="{escape(command)}"></label>')
    if token and view['retry_eligible']:
        run_id = snapshot['run_id']
        items.append(f'<form method="post" action="{run_id}/wake">'
                     f'<input type="hidden" name="csrf" value="{escape(token)}">'
                     f'<input type="hidden" name="run_id" value="{run_id}">'
                     f'<input type="hidden" name="revision" value="{snapshot["revision"]}">'
                     '<button type="submit">手动重试唤醒</button></form>')
    return '<section aria-label="会话唤醒"><h2>会话唤醒</h2>' + ''.join(items) + '</section>'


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

    def __init__(self, binding, *, pending, deliver, available, resume=resume_local_session, clock=time):
        self.binding = binding
        self.store = binding.store
        self.pending = pending
        self.deliver = deliver
        self.available = available
        self.resume = resume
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
        if current['revision'] != reservation['revision'] or self._target(current) != target:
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
        offer, binding, offline = target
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
        channel = 'cli_resume' if offline else 'native'
        status = 'refused'
        reason = self._still_current(reservation, target)
        if reason:
            status = 'skipped'
        else:
            reason = 'detached_local_session' if offline else 'native_refused'
            if not offline:
                try:
                    if self.deliver(message, session_key=binding['session_key']) is True:
                        status, reason = 'scheduled', None
                except Exception:
                    # A transport that raises might already have enqueued it.
                    reason = 'native_injection_error'
            if (reason in ('native_refused', 'detached_local_session')
                    and (offline or binding['session_key'].startswith(LOCAL_ROUTE))):
                if self._still_current(reservation, target) is None:
                    try:
                        fallback = self.resume(self.binding.profile_root, binding['session_id'], message)
                        if offline or fallback.get('status') not in ('disabled', 'not_local'):
                            channel = 'cli_resume'
                            reason = _reason(fallback.get('reason'), 'cli_resume_refused')
                    except Exception:
                        channel, reason = 'cli_resume', 'cli_resume_refused'

        # A native callback or the CLI can consume synchronously and advance
        # the Run. Persist diagnostics on the latest revision, not stale control.
        for _ in range(4):
            current = self.store.read(run_id)
            latest = _latest(current, did)
            if not latest or latest.get('attempt_id') != fields['attempt_id'] or latest['kind'] != RESERVED:
                break
            consumed = any(e.get('delivery_id') == did and e['kind'] == 'delivery_consumed'
                           for e in read_observations(self.store, current))
            outcome = 'consumed' if consumed else status
            if consumed and channel == 'cli_resume':
                status, reason = 'scheduled', None
            backoff = WAKE_RETRY_SECONDS if status == 'scheduled' else delay
            at = self.clock()
            try:
                committed = self.store.commit(run_id, expected_revision=current['revision'], task_states={},
                                              decision=dict(fields, kind=ATTEMPT, at=at, status=status,
                                                            reason=reason, channel=channel,
                                                            backoff_seconds=backoff, next_retry_at=at + backoff))
            except RunConflictError:
                continue
            if status == 'scheduled' and channel == 'native':
                record_delivery(self.store, committed, offer, 'delivery_accepted', offer['origin_turn_id'])
            return {'status': outcome, 'channel': channel, 'reason': reason}
        return {'status': 'uncertain'}
