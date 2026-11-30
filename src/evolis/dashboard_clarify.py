"""Adjudicate a same-origin Dashboard submission against a durable native wait."""

import re
import time
from hmac import compare_digest
from html import escape

from .builtin_pipeline import approval_context
from .clarify import _digest, result_decision
from .release_promotion import approval_context as promotion_approval_context
from .session_binding import LEGACY_RESUME_BLOCKED, RESUME_BLOCKED, active_block


FACTS = ('task_name', 'claim_id', 'binding_id', 'stop_revision', 'turn_id', 'call_id')


def approval_expired(candidate):
    if not candidate or 'authorization' not in candidate:
        return False
    grant = candidate['authorization']
    deadline = grant.get('expires') if isinstance(grant, dict) else None
    return not (type(deadline) in (float, int) and time.time() < deadline < float('inf'))


EXPIRED_CARD = '<section><h2>待审批</h2><p>此授权已过期。请重新请求审批。</p><button disabled>已过期</button></section>'


class StaleClarify(ValueError):
    """The browser's form no longer matches the exact active wait."""


def pending_clarify(snapshot):
    control = snapshot.get('control') or {}
    binding = control.get('binding') or {}
    if control.get('execution_allowed') is not True or not binding.get('binding_id'):
        return None
    for task, claim in control.get('claims', {}).items():
        if (snapshot['task_states'].get(task) != 'B' or not claim.get('claim_id')
                or binding['binding_id'] != claim.get('binding_id')):
            continue
        latest = next((row for row in reversed(snapshot['decisions']) if row.get('task_name') == task
                       and row.get('claim_id') == claim['claim_id'] and row.get('binding_id') == binding['binding_id']
                       and row.get('to') is not None), None)
        wait = (latest if latest and latest['kind'] == 'interaction_wait' and latest['to'] == 'B'
                else active_block(snapshot, task, claim['claim_id'], binding['binding_id']))
        if wait and wait['kind'] == 'interaction_wait':
            if wait.get('stop_revision') != control.get('stop_revision'):
                continue
            approval = wait.get('development_approval_call')
            candidate = next((row.get('result') for row in reversed(snapshot['decisions'])
                              if approval and row.get('kind') == 'task_tool_finished'
                              and row.get('call_id') == approval and row.get('task_name') == task
                              and row.get('claim_id') == claim['claim_id'] and row.get('binding_id') == binding['binding_id']), None)
            if not approval or candidate:
                return wait, candidate
            continue
        if (not wait or wait['kind'] != 'clarify_wait' or not wait.get('retry_form')
                or wait.get('stop_revision') != control.get('stop_revision')):
            continue
        form = wait['retry_form']
        contract = wait['questions']
        if (len(form) != len(contract) or any(
                _digest(q['question']) != c['prompt_digest']
                or [_digest(choice) for choice in q.get('choices', ())] != c['choices_digest']
                or bool(q.get('multi_select')) != c['multi_select'] for q, c in zip(form, contract))):
            return None
        candidate = None
        if approval := wait.get('development_approval_call'):
            current = (approval_context(snapshot, task, claim['claim_id'], form)
                       or promotion_approval_context(snapshot, task, claim['claim_id'], form))
            if current != approval:
                return None
            for row in reversed(snapshot['decisions']):
                if (row.get('kind') == 'task_tool_finished' and row.get('call_id') == approval
                        and row.get('claim_id') == claim['claim_id'] and row.get('binding_id') == binding['binding_id']):
                    candidate = row.get('result')
                    break
            if not candidate or not re.fullmatch(r'[0-9a-f]{40}', candidate.get('head_sha') or ''):
                return None
        return wait, candidate
    return None


def submit_clarify(store, run_id, fields):
    """Commit with the Run writer lock's revision CAS; never retry stale input."""
    snapshot = store.read(run_id)
    current = pending_clarify(snapshot)
    if not current or current[0]['kind'] == 'interaction_wait':
        raise StaleClarify('No active Clarify form.')
    wait, candidate = current
    if approval_expired(candidate):
        raise StaleClarify('Approval expired.')
    expected = {'run_id': run_id, 'revision': str(snapshot['revision']), 'claim_id': wait['claim_id'],
                'call_id': wait['call_id'], 'head_sha': candidate['head_sha'] if candidate else ''}
    if any(fields.get(key) != [value] for key, value in expected.items()):
        raise StaleClarify('Clarify form or candidate changed.')
    form = wait['retry_form']
    if set(fields) - expected.keys() - {f'answer_{n}' for n in range(len(form))}:
        raise ValueError('Unexpected Clarify fields.')
    answers = []
    for n, question in enumerate(form):
        values = fields.get(f'answer_{n}', [])
        choices = question.get('choices')
        if (not values or any(not v.strip() or '\0' in v or len(v) > 4096 for v in values)
                or (not question.get('multi_select') and len(values) != 1)
                or len(set(values)) != len(values)
                or (choices and any(v not in choices for v in values))):
            raise ValueError('Invalid or missing Clarify answer.')
        answers.append(values if question.get('multi_select') else values[0])
    if wait.get('require_confirmation') and answers[0] not in (RESUME_BLOCKED, LEGACY_RESUME_BLOCKED):
        raise ValueError('Recovery was not confirmed.')
    facts = {key: wait[key] for key in FACTS}
    adjudication, states = result_decision(wait, facts, 'sufficient', [{'user_response': a} for a in answers])
    decision: dict[str, object] = {**adjudication, 'source': 'evolis_dashboard'}
    if decision['to'] != 'R':
        raise ValueError('The exact approval choice is required.')

    if not candidate:
        # The original tool turn has already returned. Only the fenced
        # continuation consumer sees this input; read models redact it.
        # Historical clarify_wait records use the existing private projection slot.
        decision['dashboard_response'] = {'responses': [
            dict(question=q['question'], choices_offered=q.get('choices'), status='answered', user_response=a)
            for q, a in zip(form, answers)]}
    from .continuation import clarify_wake_offer
    return store.commit(run_id, expected_revision=snapshot['revision'], task_states=states, decision=decision,
                        followup=clarify_wake_offer(snapshot, decision))


def valid_browser_submission(headers, origin, query, fields, token):
    """Only receive HTML form submissions with the scoped service token."""
    presented = fields.get('csrf', [])
    return (not query and headers.get_all('Origin') == [origin]
            and headers.get_all('Sec-Fetch-Site') == ['same-origin']
            and headers.get_all('Sec-Fetch-Mode') == ['navigate']
            and headers.get_all('Sec-Fetch-User') == ['?1']
            and len(presented) == 1 and presented[0].isascii()
            and compare_digest(presented[0], token))


def clarify_form(snapshot, token):
    current = pending_clarify(snapshot)
    if not current:
        return ''
    wait, candidate = current
    if approval_expired(candidate):
        if wait['kind'] == 'interaction_wait':
            from .dashboard_interaction import recovery_form
            return recovery_form(snapshot, token, wait) or EXPIRED_CARD
        return EXPIRED_CARD
    if wait.get('kind') == 'interaction_wait':
        from .dashboard_interaction import interaction_form
        return interaction_form(snapshot, token, wait, candidate)
    run_id = snapshot['run_id']
    hidden = {'csrf': token, 'run_id': run_id, 'revision': str(snapshot['revision']),
              'claim_id': wait['claim_id'], 'call_id': wait['call_id'],
              'head_sha': candidate['head_sha'] if candidate else ''}
    rows = [f'<input type="hidden" name="{key}" value="{escape(value)}">' for key, value in hidden.items()]
    if snapshot['control'].get('session_ended'):
        rows.append('<p>原会话已结束，仍可在网页提交确认并尝试自动唤醒。</p>')
    if candidate:
        pr = candidate.get('pr_url', '')
        if re.fullmatch(r'https://github\.com/[\w.-]+/[\w.-]+/pull/[1-9][0-9]*', pr):
            rows.append(f'<p>候选 PR：<a href="{escape(pr)}">{escape(pr)}</a></p>')
        target = candidate.get('target_branch') or (candidate.get('policy') or {}).get('base_branch')
        if isinstance(target, str):
            rows.append(f'<p>目标分支：<code>{escape(target)}</code></p>')
        rows.append(f'<p>候选 head：<code style="overflow-wrap:anywhere">{candidate["head_sha"]}</code></p>')
        latest = {row['task_name']: row for row in snapshot['decisions']
                  if row.get('kind') == 'checkout' and row.get('action') == 'success'}
        if latest.get('develop', {}).get('metadata', {}).get('head_sha') == candidate['head_sha']:
            rows.append('<p>自测：此 head 的验证报告已通过 Checkout。</p>')
        if snapshot['task_states'].get('review') == 'S' and 'review' in latest:
            rows.append('<p>评审：本轮评审已通过 Checkout。<a href="' + run_id
                        + '/tasks/review">查看评审证据</a></p>')
    form = wait['retry_form']
    for n, q in enumerate(form):
        rows.append(f'<fieldset><legend>{escape(q["question"])}</legend>')
        if candidate and len(form) == 1 and not q.get('multi_select'):
            rows.extend(f'<button type="submit" name="answer_{n}" value="{escape(c)}">{escape(c)}</button>'
                        for c in q['choices'])
        elif choices := q.get('choices'):
            multi = q.get('multi_select')
            kind, required = ('checkbox', '') if multi else ('radio', ' required')
            rows.extend(f'<p><label><input type="{kind}" name="answer_{n}" value="{escape(c)}"{required}> '
                        f'{escape(c)}</label></p>' for c in choices)
        else:
            rows.append(f'<textarea aria-label="{escape(q["question"])}" name="answer_{n}" maxlength="4096" required></textarea>')
        rows.append('</fieldset>')
    if not candidate:
        rows.append('<p>答案会保存到本机 Run，以便原会话恢复后读取。请勿填写密码或令牌。</p>')
        rows.append('<button type="submit">提交确认</button>')
    # A relative action preserves a reverse proxy's public mount prefix.
    return ('<section aria-label="待确认"><h2>待确认 / 待审批</h2>'
            f'<form method="post" action="{run_id}/clarify">{"".join(rows)}</form></section>')
