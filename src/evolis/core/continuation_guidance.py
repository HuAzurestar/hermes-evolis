"""Render next-turn advice from an already admitted continuation."""

import json
from collections.abc import Callable
from typing import Any

__all__ = ['BRIDGE_GUIDE', 'continuation_exit_guidance', 'external_review_guidance',
           'external_release_guidance', 'development_guidance', 'heat_approval_guidance']

BRIDGE_GUIDE = (
    'If Checkout unlocks a Pending successor, promptly claim it under its Task Guide. '
    'A continuation or claim grants no approval or authority for protected writes, merge or release. '
    'For Evolis development, request the native Acceptance form after review, CI and evidence are ready, '
    'including on continuations, unless execution_scope.review_only is true. A form is not approval.'
)


def heat_approval_guidance(phase: str | None) -> str:
    if phase in ('handoff_missing', 'form_missing'):
        next_step = (
            'Call evolis_development_handoff now through evolis_task_tool with task_name="acceptance" and '
            'tool_args={"request_approval": true} to open the native Dashboard form.'
            if phase == 'handoff_missing' else
            'Reuse the current handoff receipt and relay any native clarify arguments verbatim; do not duplicate it.')
        return (' Once the reviewed candidate, required CI and evidence are ready: ' + next_step +
                ' If handoff already registered a Dashboard wait, use it without calling clarify. '
                'Do not treat the form request, review, CI or this continuation as approval.')
    if phase in ('existing_wait', 'decided'):
        return ' Reconcile the original approval interaction or decision; do not open another form.'
    return ' Keep the reviewed Draft; review-only disables approval.' if phase == 'review_only' else ''


def continuation_exit_guidance(task: str, action: str, *, phase: str | None, last_idle_turn: bool) -> str:
    text = heat_approval_guidance(phase)
    if phase is None and action not in ('claim', 'checkout'):
        text += (' If you can proceed, do the next safe action now. If you cannot proceed, '
                 'call evolis_ask for ' + task + ' if human input is required. '
                 'Do not end with only a text summary. For a real async wait, use the declared Await.')
    if last_idle_turn:
        text += (' This is the last automatic turn without confirmed progress. If a concrete human decision '
                 'is required, register it now with evolis_ask on this claim so the Task enters B; '
                 'do not create a question merely to avoid a stall or duplicate an existing approval request.')
    return text + (' ' + BRIDGE_GUIDE if action != 'checkout' else '')


def external_review_guidance(task: str, draft: dict[str, Any], *, workflow: str, development_workflow: str,
                             smoke_merge: Callable[[], bool]) -> str:
    status = json.dumps({k: draft['result'][k] for k in ('review_run_id', 'review_status', 'head_sha')})
    text = ('The original Multica review reached a terminal provider state: ' + status +
            '. Call evolis_task_tool with task_name=' + json.dumps(task, ensure_ascii=True) +
            ', tool_name=evolis_multica_review_read, tool_args={}. Do not re-dispatch the old head.')
    if workflow == 'evolis-release-promote':
        args: dict[str, Any] = {'task_name': task, 'tool_name': 'evolis_review_promote', 'tool_args': {}}
        return ('Read the exact promotion review with evolis_task_tool: ' + json.dumps(args)
                + '. Follow the frozen Task Guide: accept a verified PASS, revise on a negative verdict, '
                  'or use the native retry for an attributable execution failure. Keep merge approval separate.')
    if 'pr_number' in draft['target']:
        args = {'task_name': task, 'tool_name': 'evolis_development_collaborate',
                'tool_args': {'pr_number': draft['target']['pr_number']}}
        return ('Read the original Multica review with evolis_task_tool: ' + json.dumps(args)
                + '. Do not re-dispatch. Continue according to the actual verdict and frozen Task Guide.')
    if workflow == development_workflow:
        return text + (' Continue according to the frozen Task Guide. Only a verified GitHub merge receipt '
                       'allows review Checkout; on changes_requested fix, test and update the same PR, then await '
                       'the new head. Do not merge yourself. After verified merge continue through native cleanup '
                       'and issue close.')
    if smoke_merge():
        return text + (' After a successful review Checkout, continue merge and cleanup through the native Task '
                       'tools only. Only a ready PASS read receipt can satisfy Checkout. '
                       'The Profile has authorized this specific disposable smoke fixture; never merge via shell.')
    return text + ' Only a ready PASS read receipt can satisfy Checkout. Never merge or publish from this wake turn.'


def development_guidance(draft: dict[str, dict[str, object]]) -> str:
    return ('Development Ready CI returned: ' + json.dumps(draft['result'], ensure_ascii=True)
            + '. This grants no authority. Read the original landing via evolis_task_tool with '
            + '{"task_name":"landing","tool_name":"evolis_development_confirm_landing","tool_args":{}}. '
            + 'Do not repeat Ready, rearm, rerun CI, or retry a write. A failure or drift blocks merge. '
            + 'Recheck exact candidate, approval, permissions and pinned CI before any separately authorized action.')


def external_release_guidance(draft: dict[str, dict[str, object]]) -> str:
    result = draft['result']
    if draft['target']['kind'] == 'pack_actions_ci':
        if 'gate_call_id' in draft['target']:
            args = {'gate_call_id': draft['target']['gate_call_id']}
            if 'probe_id' in draft['target']:
                args['probe_id'] = draft['target']['probe_id']
                return ('Read pack-triage via train_pack_subset_read with ' + json.dumps(args)
                        + '. Diagnostic only; no redispatch, ejection, merge or release is authorized.')
            return ('Read pack-triage via train_pack_baseline_read with ' + json.dumps(args)
                    + '. Baseline only. No redispatch, ejection, merge or release is authorized.')
        args_read = {'assembly_call_id': draft['target']['assembly_call_id']}
        return ('Pack Actions returned: ' + json.dumps(result, ensure_ascii=True)
                + '. Read the original pack-gate via train_pack_gate_read with ' + json.dumps(args_read)
                + '. No redispatch, ejection, merge or release is authorized.')
    args = {'merge': True} if (draft['target']['kind'] == 'release_ready_ci'
                               and result['outcome'] == 'passed') else {}
    return ('The original promotion wait returned: ' + json.dumps(result, ensure_ascii=True)
            + '. This is evidence, not authorization. Read the same Landing via evolis_task_tool with '
            + json.dumps({'task_name': 'land-promote', 'tool_name': 'evolis_land_promote',
                          'tool_args': args}, ensure_ascii=True)
            + '. Do not request a new wait or repeat an uncertain write. Follow the native gate.')
