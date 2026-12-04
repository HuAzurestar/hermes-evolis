"""Operator request for one Ready-only attempt; no provider access from HTTP."""
from html import escape
from uuid import uuid4

from ...workflows.development.landing import ready_wait
from ...core.run_store import RunConflictError


def submit_retry(store, run_id, fields):
    snapshot = store.read(run_id)
    if fields != {'run_id': [run_id], 'revision': [str(snapshot['revision'])]}:
        raise RunConflictError('Stale Ready retry form.')
    waiting, request = ready_wait(snapshot)
    if not waiting or request:
        raise RunConflictError('No Ready retry is eligible.')
    blocker, intent = waiting
    return store.commit(run_id, expected_revision=snapshot['revision'], task_states={}, decision={
        'kind': 'ready_retry_requested', 'source': 'evolis_dashboard', 'request_id': uuid4().hex,
        'blocked_call_id': blocker['call_id'],
        **{key: intent[key] for key in ('task_name', 'tool_name', 'claim_id', 'binding_id', 'ready_scope', 'stop_revision')},
    })


def ready_form(snapshot, token):
    waiting, request = ready_wait(snapshot)
    if not waiting:
        return ''
    blocker, intent = waiting
    if request:
        action = ('<p>已记录一次重试请求。请在控制此 Run 的 Hermes 会话继续该任务；'
                  '会话会先回查 PR，且本次请求不执行合并。</p>')
    else:
        run_id = snapshot['run_id']
        action = (f'<form method="post" action="{run_id}/retry-ready">'
                  f'<input type="hidden" name="csrf" value="{escape(token)}">'
                  f'<input type="hidden" name="run_id" value="{run_id}">'
                  f'<input type="hidden" name="revision" value="{snapshot["revision"]}">'
                  '<button type="submit">请求重试转 Ready</button></form>')
    candidate = intent['ready_scope']['candidate']
    return ('<section aria-label="Ready 重试"><h2>Ready 重试</h2>'
            f'<p>PR #{escape(str(candidate["pr_number"]))} · <code>{escape(candidate["head_sha"])}</code></p>'
            f'<p>{escape(blocker["ready_blocker"])}</p>{action}</section>')
