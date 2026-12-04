"""Adjudicate native Hermes clarify without storing answers or replacing its form."""

from hashlib import sha256
import json
import time

from ...workflows.development.builtin_pipeline import APPROVE, DECLINE, approval_context as development_approval_context
from ...workflows.math_paper.math_landing import approval_context as paper_approval_context
from ...workflows.release_promote.release_promotion import APPROVE_PUBLISH, DECLINE_PUBLISH, approval_context as promotion_approval_context

from ...core.session_binding import (LEGACY_RESUME_BLOCKED, RESUME_BLOCKED, active_block, blocked_form, require_controller,
                              require_current_turn, require_execution)


def _digest(text):
    return sha256(text.encode('utf-8')).hexdigest()


def question_contract(normalized):
    return [{'question_id': q['qid'], 'prompt_digest': _digest(q['question']),
             'choices_digest': [_digest(c) for c in q['choices_offered'] or ()],
             'multi_select': q['multi_select']} for q in normalized]


def retry_form(normalized):
    """Persist just what Hermes needs to reopen the same form, never its answers."""
    return [{'question': q['question'], **({'choices': q['choices_offered']} if q['choices_offered'] else {}),
             **({'multi_select': True} if q['multi_select'] else {})} for q in normalized]


def _matches(contract, row):
    return (isinstance(row, dict) and isinstance(row.get('question'), str)
            and _digest(row['question']) == contract['prompt_digest']
            and 'choices_offered' in row
            and ((row['choices_offered'] is None and not contract['choices_digest'])
                 or (isinstance(row['choices_offered'], list)
                     and all(isinstance(c, str) for c in row['choices_offered'])
                     and [_digest(c) for c in row['choices_offered']] == contract['choices_digest'])))


def _answered(contract, row):
    if row.get('status') != 'answered':
        return False
    answer = row.get('user_response')
    if contract['multi_select']:
        return isinstance(answer, list) and bool(answer) and all(isinstance(a, str) and a.strip() for a in answer)
    return isinstance(answer, str) and bool(answer.strip())


class Clarify:
    def __init__(self, binding):
        self.binding = binding
        self.store = binding.store

    def _active(self, caller, turn_id):
        snapshot = self.binding.bound_run(caller)
        control = require_controller(snapshot, caller)
        if control.get('execution_allowed') is not True:
            return None
        require_current_turn(self.store, snapshot, turn_id)
        binding_id = control['binding']['binding_id']
        for task, claim in control['claims'].items():
            state = snapshot['task_states'][task]
            if state in ('R', 'B') and claim.get('claim_id') and claim.get('binding_id') == binding_id:
                return snapshot, task, state, binding_id, claim['claim_id'], control.get('stop_revision')
        return None

    def _commit(self, snapshot, decision, states):
        self.store.commit(snapshot['run_id'], expected_revision=snapshot['revision'],
                          task_states=states, decision=decision)

    def capture(self, caller, turn_id):
        """Read the owning Task without changing it during host preflight."""
        if active := self._active(caller, turn_id):
            return (active[0]['run_id'], *active[1:])
        return None

    def register(self, caller, turn_id, call_id, request_id, owner, questions, presentation=None):
        active = self._active(caller, turn_id)
        if not active or (active[0]['run_id'], *active[1:]) != owner or not questions:
            return
        snapshot, task, state, binding_id, claim_id, stop_revision = active
        facts = dict(task_name=task, binding_id=binding_id, claim_id=claim_id,
                     stop_revision=stop_revision, turn_id=turn_id, call_id=call_id)
        if any(d.get('kind') == 'clarify_wait' and all(d.get(k) == facts[k] for k in ('binding_id', 'turn_id', 'call_id'))
               for d in snapshot['decisions']):
            return
        require_confirmation = False
        if state == 'R':
            require_execution(snapshot, caller, task_id=task, claim_id=claim_id)
            required = [q['question_id'] for q in questions]
        else:
            # A retry cannot rewrite the outstanding form. Ordinary Checkout
            # blockers are resumed by a host-confirmed chat reply, not a form.
            wait = active_block(snapshot, task, claim_id, binding_id)
            if not wait or wait['kind'] == 'interaction_wait':
                return
            if wait['kind'] == 'clarify_wait':
                if questions != wait['questions']:
                    return
                required = wait['required_question_ids']
                require_confirmation = wait.get('require_confirmation', False)
            elif form := blocked_form(snapshot, wait):
                if presentation != [form] or len(questions) != 1:
                    return
                required = [questions[0]['question_id']]
                require_confirmation = RESUME_BLOCKED in form['choices']
            else:
                return
        record = dict(facts, kind='clarify_wait', request_id=request_id, questions=questions,
                      required_question_ids=required, **{'from': state, 'to': 'B'})
        if presentation is not None:
            record['retry_form'] = presentation
        if require_confirmation:
            record['require_confirmation'] = True
        if approval := approval_context(snapshot, task, claim_id, presentation):
            form = presentation[0]
            if (len(questions) == 1 and questions[0]['prompt_digest'] == _digest(form['question'])
                    and questions[0]['choices_digest'] == [_digest(c) for c in form['choices']]
                    and not questions[0]['multi_select']):
                record['development_approval_call'] = approval
        self._commit(snapshot, record, {task: 'B'})

    def _pending(self, caller, turn_id, call_id):
        active = self._active(caller, turn_id)
        if not active or active[2] != 'B':
            return None
        snapshot, task, _, binding_id, claim_id, stop_revision = active
        pending = active_block(snapshot, task, claim_id, binding_id)
        if (not pending or pending['kind'] != 'clarify_wait'
                or (pending['turn_id'], pending['call_id'], pending['stop_revision'])
                != (turn_id, call_id, stop_revision)):
            return None
        facts = {k: pending[k] for k in ('task_name', 'claim_id', 'binding_id', 'stop_revision', 'turn_id', 'call_id')}
        related = {d['kind']: d for d in snapshot['decisions']
                   if d['kind'] in ('clarify_resolved', 'clarify_result')
                   and all(d.get(k) == v for k, v in facts.items())}
        return snapshot, pending, facts, related

    def resolved(self, caller, turn_id, call_id, request_id, outcome):
        if not (current := self._pending(caller, turn_id, call_id)):
            return
        snapshot, pending, facts, observed = current
        if 'clarify_resolved' in observed or pending.get('request_id') != request_id:
            return
        if outcome not in ('submitted', 'cancelled', 'timed_out', 'undelivered', 'error'):
            outcome = 'unknown'
        self._commit(snapshot, dict(facts, kind='clarify_resolved', request_id=request_id, outcome=outcome), {})

    def result(self, caller, turn_id, call_id, result, actual_questions):
        if not (current := self._pending(caller, turn_id, call_id)):
            return
        snapshot, pending, facts, observed = current
        resolved = observed.get('clarify_resolved')
        if not resolved or 'clarify_result' in observed:
            return
        try:
            payload = json.loads(result) if isinstance(result, str) else None
        except (ValueError, RecursionError):
            payload = None
        reason = 'form_not_submitted'
        rows = None
        if resolved['outcome'] == 'submitted':
            rows = payload.get('responses') if isinstance(payload, dict) and payload.get('outcome') == 'submitted' else None
            questions = pending['questions']
            if (actual_questions != questions or not isinstance(rows, list) or len(rows) != len(questions)
                    or not all(_matches(q, row) for q, row in zip(questions, rows))):
                reason = 'result_mismatch'
            elif not all(_answered(q, row) for q, row in zip(questions, rows)
                         if q['question_id'] in pending['required_question_ids']):
                reason = 'required_answer_missing'
            elif pending.get('require_confirmation') and not any(
                    rows[0].get('user_response') == choice and _digest(choice) in questions[0]['choices_digest']
                    for choice in (RESUME_BLOCKED, LEGACY_RESUME_BLOCKED)):
                reason = 'recovery_not_confirmed'
            else:
                reason = 'sufficient'
        decision, states = result_decision(pending, facts, reason, rows if reason == 'sufficient' else None)
        self._commit(snapshot, decision, states)


def approval_context(snapshot, task, claim, presentation):
    return (development_approval_context(snapshot, task, claim, presentation)
            or promotion_approval_context(snapshot, task, claim, presentation)
            or paper_approval_context(snapshot, task, claim, presentation))


def result_decision(pending, facts, reason, rows):
    """Apply the same exact-choice approval rule to authenticated form results."""
    approval = {}
    if reason == 'sufficient' and pending.get('development_approval_call'):
        choice = rows[0].get('user_response')
        offered = pending['questions'][0]['choices_digest']
        if choice in (APPROVE, APPROVE_PUBLISH) and _digest(choice) in offered:
            approval['development_approval'] = pending['development_approval_call']
            approval['approved_at'] = time.time()
        elif choice in (DECLINE, DECLINE_PUBLISH) and _digest(choice) in offered:
            approval['development_declined'] = pending['development_approval_call']
        else:
            reason = 'verification_choice_required'
    state = 'R' if reason == 'sufficient' else 'B'
    return (dict(facts, kind='clarify_result', request_id=pending['request_id'], reason=reason,
                 **approval, **{'from': 'B', 'to': state}), {pending['task_name']: state})
