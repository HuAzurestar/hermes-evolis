"""Operator Dashboard form for terminal Run cancellation."""

import re
from html import escape

from ...core.run_store import RunConflictError, RunStore
from ...core.session_binding import terminal_state


def cancel_form(snapshot, token):
    if not token or terminal_state(snapshot):
        return ''
    run_id = escape(snapshot['run_id'], quote=True)
    return (
        '<details id="run-cancel"><summary>取消运行</summary>'
        '<p>取消后无法恢复运行。已派发的外部任务不会自动停止。</p>'
        f'<form method="post" action="{run_id}/cancel">'
        f'<input type="hidden" name="csrf" value="{escape(token, quote=True)}">'
        f'<input type="hidden" name="run_id" value="{run_id}">'
        f'<input type="hidden" name="revision" value="{snapshot["revision"]}">'
        '<p><label>取消原因（可选） <input name="reason" type="text" maxlength="1000"></label></p>'
        '<p><label><input type="checkbox" name="prune_worktree" value="yes">'
        ' 移除干净的工作树（保留分支）</label></p>'
        '<button type="submit" name="confirm" value="cancel">确认取消运行</button>'
        '</form></details>'
    )


def submit_cancel(profile_root, run_id, fields):
    from ...train.cancellation import cancel_run

    if (set(fields) - {'run_id', 'revision', 'reason', 'prune_worktree', 'confirm'}
            or any(len(values) != 1 for values in fields.values())
            or fields.get('confirm') != ['cancel']
            or fields.get('prune_worktree', ['yes']) != ['yes']):
        raise ValueError('Invalid or unconfirmed cancellation form.')
    revision = fields.get('revision', [''])[0]
    if fields.get('run_id') != [run_id] or not re.fullmatch(r'(?:0|[1-9][0-9]{0,19})', revision, re.ASCII):
        raise RunConflictError('Cancellation must match the displayed Run revision.')
    expected_revision = int(revision)
    snapshot = RunStore(profile_root).read(run_id)
    if snapshot['revision'] != expected_revision or terminal_state(snapshot):
        raise RunConflictError('Cancellation requires the current revision of a nonterminal Run.')
    reason = fields.get('reason', [''])[0].strip()
    if '\0' in reason:
        raise ValueError('Invalid cancellation reason.')
    result = cancel_run(profile_root, run_id, reason=reason or None, prune_worktree='prune_worktree' in fields,
                        source='dashboard_operator_proxy', expected_revision=expected_revision)
    if not result['changed']:
        raise RunConflictError('The Run was cancelled concurrently.')
    return result
