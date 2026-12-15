"""Bind the terminal comparison to a single native question. No queue mutation here."""

from ..connectors.git.workspace import WorkspaceError  # noqa: TID252 - relocatable Hermes payload
from . import trigger
from .graph import digest

__all__ = ['READ', 'offer', 'readback']

READ = 'train_pack_disposition_read'
_CHOICES = {'保留并暂停': 'hold', '退回源修复': 'repair', '确认隔离并重排': 'isolate'}
_OWNER = ('task_name', 'claim_id', 'binding_id')


def _form(scope):
    car = scope['suspect']
    run = scope['singleton']
    rest = scope['remainder']
    members = '、'.join(c['source_run_id'] for c in scope['remaining_cars'])
    message = (f"develop 合包 {scope['pack_run_id']}，图版本 {scope['revision']}。基线 {scope['base_sha']} 通过。"
               f"嫌疑来源 {car['source_run_id']}，代次 {car['generation']}，固定标签 {car['fixed_tag']}。"
               f"单车 {run['head_sha']}（Actions {run['pin']['actions_run_id']}）"
               f"失败：{', '.join(run['failed_jobs'])}。"
               f"有序余车 {members}（Actions {rest['pin']['actions_run_id']}）通过，树 {rest['tree_sha']}。"
               f"余车摘要 {scope['remainder_digest']}。确认隔离将移出该车、作废本次合包，余车须重新验收。"
               "不授权发车、合并或发布。如何处置？")
    question = dict(kind='single_select', question=message, choices=list(_CHOICES), allow_other=False,
                    required=True, placeholder='', multiline=False)
    return dict(task_name=trigger.TRIAGE, reason='合包故障对照确认：' + digest(scope), mode='question',
                questions=[question])


def offer(inputs, history, observed, candidate):
    base, checks, selected, _ = inputs
    ids = selected['ordered_source_run_ids']
    if not candidate or candidate not in ids:
        raise WorkspaceError('missing_failure_comparison')
    probes = {p['probe_id']: tuple(p['ordered_source_run_ids']) for p in checks['probes']}
    facts = {probes[key]: proof for (key, _), proof in zip(observed, history, strict=True)}
    singleton = facts[(candidate,)]
    remaining = tuple(i for i in ids if i != candidate)
    rest = facts[remaining]
    if (facts[()]['status'] != 'passed' or singleton['status'] != 'red_for_triage' or not singleton['failed_jobs']
            or rest['status'] != 'passed' or any(p['base_sha'] != base['base_sha'] for p in history)):
        raise WorkspaceError('incomplete_failure_comparison')
    cars = {c['source_run_id']: c for c in selected['cars']}
    ordered = [cars[i] for i in remaining]
    scope = {k: base[k] for k in (*_OWNER, 'binding_epoch', 'stop_revision', 'pack_run_id', 'operation_id',
                                   'assembly_digest', 'base_sha', 'gate_call_id', 'gate_digest', 'selection_digest',
                                   'original_trigger_id', 'policy_sha256', 'workflow_sha256')}
    scope.update(revision=selected['revision'], queue_revision=selected['queue_revision'],
                 suspect=cars[candidate], remaining_cars=ordered, history_digest=digest(history),
                 baseline=facts[()], singleton=singleton, remainder=rest, remainder_digest=digest([ordered, rest]))
    return dict(failure_comparison=scope, evolis_ask=_form(scope))


def _linked(rows, request, scope):
    waits = [r for r in rows if r['kind'] == 'interaction_wait' and r.get('task_name') == trigger.TRIAGE]
    if len(waits) != 1:
        raise WorkspaceError('unique_disposition_wait_required')
    wait = waits[0]
    _, *tail = rows[rows.index(wait):]
    replies = [r for r in tail if r['kind'] == 'interaction_result'
               and r.get('interaction_id') == wait['interaction_id']]
    spec = {k: request[k] for k in ('reason', 'mode', 'questions')}
    if (wait['interaction_spec'] != dict(version=1, **spec) or (wait['from'], wait['to']) != ('R', 'B')
            or not wait['interaction_id'] or wait['request_id'] != wait['interaction_id'] or len(replies) != 1
            or any(wait.get(k) != scope[k] for k in (*_OWNER, 'stop_revision'))):
        raise WorkspaceError('stale_disposition_question')
    reply = replies[0]
    if ((reply.get('from'), reply.get('to'), reply.get('reason')) != ('B', 'R', 'sufficient')
            or reply.get('source') not in ('hermes', 'evolis_dashboard')
            or any(reply.get(k) != wait[k] for k in (*_OWNER, 'stop_revision', 'turn_id', 'call_id', 'request_id'))):
        raise WorkspaceError('stale_disposition_answer')
    return reply


def readback(snapshot, result, interaction_id):
    rows = snapshot['decisions']
    proposal = result.get('disposition_offer')
    if not proposal:
        raise WorkspaceError('missing_failure_comparison')
    scope = proposal['failure_comparison']
    start = next((n for n, row in enumerate(rows) if row['kind'] == 'task_tool_finished'
                  and row.get('tool_name') == trigger.SUB_READ and row.get('status') == 'ok'
                  and not row.get('late_after_stop') and not row.get('late_after_takeover')
                  and all(row.get(k) == scope[k] for k in _OWNER) and row.get('result') == result), None)
    if start is None:
        raise WorkspaceError('missing_disposition_offer')
    reply = _linked(rows[start + 1:], proposal['evolis_ask'], scope)
    question = proposal['evolis_ask']['questions'][0]
    for choice, decision in _CHOICES.items():
        answer = dict(question=question['question'], choices_offered=question['choices'],
                      status='answered', user_response=choice)
        if (reply['interaction_id'] == interaction_id
                and reply.get('interaction_result') == dict(outcome='submitted', responses=[answer])):
            return dict(decision=decision, interaction_id=interaction_id, interaction_call_id=reply['call_id'],
                        offer_call_id=rows[start]['call_id'], scope_digest=digest(scope), applied=False)
    raise WorkspaceError('invalid_disposition_answer')
