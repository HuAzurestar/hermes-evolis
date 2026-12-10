"""Dashboard read model and durable registration of a committed wake.

The clarify/continuation engine owns the offer and its consumption. HTTP must
check operator authority (including its normal POST/CSRF protection) before
registering a profile-scoped wake request. Never construct a host or an
Offer from HTTP inputs. A wake does not approve, submit, or reopen a form.
"""

import math
import shlex
from html import escape
from time import time

from ...adapters.hermes.clarify_wake import ATTEMPT as ATTEMPT, RESERVED as RESERVED, wake_diagnostics
from ...adapters.hermes.clarify_wake import WakeRetry
from ...adapters.hermes.wake_state import WakeState, wake_request_scope
from ...core.continuation import pending_clarify_wake
from ...core.run_events import read_observations
from ...core.run_store import RunConflictError

__all__ = ['ATTEMPT', 'RESERVED', 'WakeRetry', 'detached_retry', 'request_retry', 'schedule_detached_retry',
           'wake_diagnostics', 'wake_panel']


def detached_retry(profile_root, run_id, expected_revision):
    """Compatibility entry point: register, never deliver."""
    from ...core.run_store import RunStore
    snapshot = RunStore(profile_root).read(run_id)
    if snapshot['revision'] == expected_revision:
        schedule_detached_retry(profile_root, snapshot)


def schedule_detached_retry(profile_root, committed):
    """Shared POST adapter: the committed answer is recoverable even if enqueue fails."""
    if offer := pending_clarify_wake(committed, ()):
        WakeState(profile_root).enqueue(committed, offer['delivery_id'], wake_request_scope(committed))


def request_retry(store, run_id, fields):
    """Fence to the current offer; transport cooldown is enforced by its owner."""
    snapshot = store.read(run_id)
    if fields != {'run_id': [run_id], 'revision': [str(snapshot['revision'])]}:
        raise RunConflictError('The wake request is stale.')
    observed = read_observations(store, snapshot)
    offer = pending_clarify_wake(snapshot, observed)
    if offer is None or not wake_diagnostics(snapshot, observed, offer=offer)['pending']:
        raise RunConflictError('No retry is eligible in this revision.')
    schedule_detached_retry(store._profile, snapshot)
    return snapshot


def wake_panel(store, snapshot, profile, token):
    observed = read_observations(store, snapshot)
    offer = pending_clarify_wake(snapshot, observed)
    # Preserve historical display, but never derive current transport cooldown
    # from legacy Run decisions or an attempt on an unrelated host.
    history = [{**row, 'next_retry_at': None} if row['kind'] in (ATTEMPT, RESERVED, 'external_wake_attempt') else row
               for row in snapshot['decisions']]
    attempts = WakeState(store._profile).attempts(snapshot['run_id'])
    projected = {**snapshot, 'decisions': history + [{**row, 'next_retry_at': None} for row in attempts]}
    view = wake_diagnostics(projected, observed, offer=offer)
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
