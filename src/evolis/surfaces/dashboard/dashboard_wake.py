"""Dashboard read model and host-side delivery of a committed clarify wake.

The clarify/continuation engine owns the offer and its consumption. HTTP must
check operator authority (including its normal POST/CSRF protection) before
calling a trusted, profile-scoped WakeRetry. Never construct a host or an
Offer from HTTP inputs. A wake does not approve, submit, or reopen a form.
"""

import math
import shlex
from html import escape
from threading import Thread
from time import time

from ...adapters.hermes.clarify_wake import ATTEMPT as ATTEMPT, RESERVED as RESERVED, WakeRetry, wake_diagnostics
from ...core.continuation import detached_local
from ...core.run_events import read_observations
from ...core.run_store import RunConflictError


def detached_retry(profile_root, run_id, expected_revision):
    """Dashboard process can wake a detached local session without a live TUI."""
    from ...core.continuation import pending_clarify_wake
    from ...core.session_binding import SessionBinding

    binding = SessionBinding(profile_root)

    def pending(snapshot, observed):
        if detached_local(snapshot.get('control') or {}):
            return pending_clarify_wake(snapshot, observed)
        return None  # A separate process cannot decide native refusal.

    return WakeRetry(binding, pending=pending, deliver=None, available=lambda: True).retry(
        run_id, expected_revision=expected_revision)


def schedule_detached_retry(profile_root, committed):
    """Share the legacy delivery path; a successful answer is not a wake receipt."""
    if detached_local(committed['control']):
        Thread(target=detached_retry, args=(profile_root, committed['run_id'], committed['revision']),
               daemon=True, name='evolis-dashboard-wake').start()


def request_retry(store, run_id, fields):
    """Fence a browser retry to the existing wake, without bypassing backoff."""
    from ...core.continuation import pending_clarify_wake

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
    from ...core.continuation import pending_clarify_wake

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
                  {'scheduled': '已调度，等待会话确认', 'refused': '失败', 'reserved': '正在尝试',
                   'superseded_in_place': '已由原会话原地接管', 'stale': '已失效（任务状态已变更）',
                   'rejected': '已拒收（令牌已失效）'}.get(
                      last['status'], '未完成'))
        reason = f' · <code>{escape(last["reason"])}</code>' if last['reason'] else ''
        if last.get('native_reason'):
            items.append(f'<p>原生注入：失败 · <code>{escape(last["native_reason"])}</code></p>')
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
