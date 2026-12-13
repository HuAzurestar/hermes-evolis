"""Trusted admission and first-answer-wins arbitration for Interaction Spec v1."""
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
import time
from typing import Any, cast
from uuid import uuid4

from ..workflows.math_paper import builtin_math_paper
from ..workflows.development import builtin_pipeline
from ..workflows.math_paper import math_workflow
from ..workflows.release_promote import release_promotion
from .continuation import clarify_wake_offer
from .secrets.env_secrets import secret_transaction, validate_env_name
from .run_store import RunConflictError
from .continuation_alerts import crosses_boundary, stalled_clear, stalled_receipt
from .continuation_recovery import HOST_APPROVAL, same_scope
from .session_binding import active_block, require_current_turn


class StaleInteraction(RunConflictError):
    """The submission does not own this exact revision and open interaction."""


def _text(value, limit=4096, *, empty=False):
    if (not isinstance(value, str) or '\0' in value or len(value) > limit
            or not empty and not value.strip()):
        raise ValueError('Invalid interaction text.')
    return value


def _flag(row, key, default):
    value = row.get(key, default)
    if type(value) is not bool:
        raise ValueError('Invalid interaction flag.')
    return value


def _question(row):
    if not isinstance(row, dict) or row.keys() - {'question', 'kind', 'choices', 'allow_other', 'placeholder', 'multiline', 'required'}:
        raise ValueError('Invalid question fields.')
    kind = row.get('kind')
    choices = row.get('choices', [])
    if (kind not in ('single_select', 'multi_select', 'text_input') or not isinstance(choices, list)
            or (kind == 'text_input' and choices) or (kind != 'text_input' and not 1 <= len(choices) <= 4)):
        raise ValueError('Invalid question kind or choices.')
    choices = [_text(word).strip() for word in choices]
    if len(set(choices)) != len(choices):
        raise ValueError('Duplicate choices.')
    return dict(question=_text(row.get('question')).strip(), kind=kind, choices=choices, required=_flag(row, 'required', True),
                allow_other=_flag(row, 'allow_other', True), placeholder=_text(row.get('placeholder', ''), empty=True),
                multiline=_flag(row, 'multiline', False))


def _env(row):
    if not isinstance(row, dict) or row.keys() - {'name', 'label', 'description', 'required', 'scope', 'secret'}:
        raise ValueError('Invalid environment field metadata.')
    name = row.get('name')
    validate_env_name(name)
    scope = row.get('scope', 'run')
    if scope not in ('run', 'profile'):
        raise ValueError('Invalid credential scope.')
    return dict(name=name, label=_text(row.get('label', name)), description=_text(row.get('description', ''), empty=True),
                scope=scope, required=_flag(row, 'required', True), secret=_flag(row, 'secret', True))


def normalize_spec(reason, mode, questions=None, env_vars=None):
    spec: dict = dict(version=1, reason=_text(reason, 512), mode=mode)
    if mode == 'question' and env_vars is None:
        key, rows, normalize = 'questions', questions, _question
    elif mode == 'env_secret' and questions is None:
        key, rows, normalize = 'env_vars', env_vars, _env
    else:
        raise ValueError('Invalid interaction mode or fields.')
    if not isinstance(rows, list) or not 1 <= len(rows) <= 5:
        raise ValueError('An interaction requires one to five fields.')
    spec[key] = [normalize(row) for row in rows]
    if mode == 'env_secret' and len({row['name'] for row in spec[key]}) != len(rows):
        raise ValueError('Duplicate environment name.')
    return spec


def validate_block_transition(snapshot, tasks, wait):
    """Storage-level invariant: legacy snapshots remain readable, never newly minted."""
    task = wait.get('task_name')
    iid = wait.get('interaction_id')
    spec = wait.get('interaction_spec')
    if (wait.get('kind') != 'interaction_wait' or tasks != [task] or not isinstance(spec, dict)
            or (wait.get('from'), wait.get('to')) != ('R', 'B') or not isinstance(iid, str) or not iid.strip()
            or wait.get('request_id') != iid or any(r.get('interaction_id') == iid for r in snapshot['decisions'])):
        raise ValueError('A new block requires a unique, replayable interaction.')
    binding = _owner(snapshot, task, wait.get('claim_id'), 'R')
    if (wait.get('binding_id') != binding or wait.get('stop_revision') != snapshot['control'].get('stop_revision')
            or spec != normalize_spec(spec.get('reason'), spec.get('mode'), spec.get('questions'), spec.get('env_vars'))):
        raise ValueError('Invalid interaction scope or specification.')


def _heat_approval_spec(facts):
    question = dict(builtin_pipeline._approval_form(facts), kind='single_select', allow_other=False)
    return normalize_spec('Approve merging the reviewed Evolis heat-test candidate?', 'question', [question])


def dashboard_heat_wait(snapshot, receipt):
    """Build an interaction linked to a receipt that will be committed alongside it."""
    task, claim, turn, call = (receipt[k] for k in ('task_name', 'claim_id', 'turn_id', 'call_id'))
    return _wait(snapshot, task, claim, turn, call, _heat_approval_spec(receipt['result']),
                 development_approval_call=call, dashboard_only=True)


def validate_linked_block(snapshot, tasks, receipt, wait):
    validate_block_transition(snapshot, tasks, wait)
    identity_fields = ('task_name', 'claim_id', 'binding_id', 'turn_id', 'call_id')
    if (snapshot['definition']['id'] != builtin_pipeline.EVOLIS or tasks != ['acceptance']
            or receipt.get('kind') != 'task_tool_finished' or receipt.get('tool_name') != builtin_pipeline.ACCEPT
            or receipt.get('status') != 'ok' or receipt.get('dashboard_approval') is not True
            or receipt.get('result', {}).get('ready') is not True or wait.get('dashboard_only') is not True
            or wait.get('development_approval_call') != receipt.get('call_id')
            or any(receipt.get(k) != wait.get(k) for k in (*identity_fields, 'stop_revision'))
            or not any(row.get('kind') == 'task_tool_started' and row.get('tool_name') == builtin_pipeline.ACCEPT
                       and all(row.get(k) == receipt.get(k) for k in identity_fields) for row in snapshot['decisions'])
            or wait['interaction_spec'] != _heat_approval_spec(receipt['result'])):
        raise ValueError('A linked Dashboard wait requires its exact heat approval receipt.')


def _snapshot(store, run_id, revision):
    snapshot = store.read(run_id)
    if type(revision) is not int or snapshot['revision'] != revision:
        raise StaleInteraction('Interaction revision changed.')
    return snapshot


def _owner(snapshot, task, claim, state):
    control = snapshot.get('control') or {}
    binding = (control.get('binding') or {}).get('binding_id')
    current = (control.get('claims') or {}).get(task) or {}
    if (snapshot.get('status') == 'cancelled' or 'F' in snapshot['task_states'].values()
            or control.get('execution_allowed') is not True or not claim or not binding or current.get('binding_id') != binding
            or current.get('claim_id') != claim or snapshot['task_states'].get(task) != state):
        raise StaleInteraction('Task no longer owns the interaction.')
    return binding


def _approval(snapshot, task, claim, spec):
    if spec['mode'] != 'question':
        return None
    form = [dict(question=q['question'], **({'choices': q['choices']} if q['choices'] else {}),
                 **({'multi_select': True} if q['kind'] == 'multi_select' else {})) for q in spec['questions']]
    from ..adapters.hermes.clarify import approval_context

    return approval_context(snapshot, task, claim, form)


def _pdf_review(snapshot, task, claim, spec):
    call, offer = math_workflow.review_offer(snapshot, task, claim)
    if not offer:
        return None, None
    form = offer['evolis_ask']
    expected = normalize_spec(form['reason'], form['mode'], form['questions'])
    return (call, offer) if spec == expected else (None, None)


def _commit(store, run_id, revision, **kwargs):
    try:
        return store.commit(run_id, expected_revision=revision, **kwargs)
    except RunConflictError as exc:
        raise StaleInteraction('Interaction revision changed.') from exc


def _wait(snapshot, task, claim, turn, call, spec, **facts):
    binding = _owner(snapshot, task, claim, 'R')
    if snapshot['control'].get('session_ended'):
        raise StaleInteraction('The original session has ended.')
    for identity in (turn, call):
        if _text(identity) == 'unknown':
            raise ValueError('Missing host identity.')
    iid = uuid4().hex
    return dict(kind='interaction_wait', interaction_id=iid, request_id=iid, interaction_spec=spec,
                task_name=task, claim_id=claim, binding_id=binding, turn_id=turn, call_id=call,
                stop_revision=snapshot['control'].get('stop_revision'),
                observed_at=datetime.now(timezone.utc).isoformat(),
                **{'from': 'R', 'to': 'B'}, **facts)


def _answered(decisions: Sequence[dict[str, object]], wait: dict[str, object]) -> bool:
    """Ignore scheduling noise, not new evidence. Never return an earlier grant."""
    bookkeeping = {'continuation_offer', 'interaction_wake', 'work_budget_sample', 'session_ended', 'route_refresh'}
    recent = (row for row in reversed(decisions) if row['kind'] not in bookkeeping)
    result = next(recent, None)
    # Hermes appends the clear after its answer; Dashboard embeds it instead.
    if (result and result.get('kind') == 'stalled_alert_cleared' and result.get('source') == 'hermes'
            and same_scope(result, wait)):
        result = next(recent, None)
    if (not result or result.get('kind') != 'interaction_result' or result.get('reason') != 'sufficient'
            or not same_scope(result, wait) or 'development_approval' in result or 'development_declined' in result):
        return False
    previous = next(recent, None)
    return (previous is not None and previous.get('kind') == 'interaction_wait' and same_scope(previous, wait)
            and previous.get('interaction_id') == result.get('interaction_id')
            and previous.get('interaction_spec') == wait['interaction_spec'])


def _development_question(workflow: object, wait: Mapping[str, object]) -> bool:
    return (workflow == 'evolis-development' and wait['task_name'] in ('develop', 'review')
            and 'development_approval_call' not in wait and 'pdf_review_offer' not in wait)


def require_fresh_question(workflow: str, decisions: Sequence[dict[str, object]], wait: dict[str, object]) -> None:
    """Check before native presentation and again on the revision used for commit."""
    if _development_question(workflow, wait) and _answered(decisions, wait):
        raise StaleInteraction('Question already answered on this claim. Check the receipt and scope; '
                               'do not infer permission or retry a blocked operation.')


def begin_interaction(store, run_id, *, expected_revision, task_name, claim_id, turn_id, call_id, reason, mode,
                      questions=None, env_vars=None):
    snapshot = _snapshot(store, run_id, expected_revision)
    require_current_turn(store, snapshot, turn_id)
    spec = normalize_spec(reason, mode, questions, env_vars)
    wait = _wait(snapshot, task_name, claim_id, turn_id, call_id, spec)
    if approval := _approval(snapshot, task_name, claim_id, spec):
        if release_promotion.offer_retired(snapshot, task_name, claim_id, wait['binding_id'], approval):
            raise StaleInteraction('Request a fresh approval from the protected Task tool.')
        wait['development_approval_call'] = approval
        spec['questions'][0].update(allow_other=False, required=True)
    call, offer = _pdf_review(snapshot, task_name, claim_id, spec)
    if call is not None and offer is not None:
        builtin_math_paper.require_native_reviewer(store._profile, offer['reviewer_id'])
        if math_workflow.review_result(snapshot, task_name, claim_id, offer['identity']):
            raise StaleInteraction('This PDF review offer already has an answer.')
        wait['pdf_review_offer'] = call
    if mode == 'question':
        require_fresh_question(cast(str, snapshot['definition']['id']),
                               cast(Sequence[dict[str, object]], snapshot['decisions']), dict(wait))
    return _commit(store, run_id, expected_revision, decision=wait, task_states={task_name: 'B'})


def _recovery_deadline(snapshot, wait):
    task, claim, binding = (wait[key] for key in ('task_name', 'claim_id', 'binding_id'))
    if (_owner(snapshot, task, claim, 'B') != binding
            or wait['stop_revision'] != snapshot['control'].get('stop_revision')
            or active_block(snapshot, task, claim, binding) != wait):
        raise StaleInteraction('Interaction is no longer open.')
    offer = wait.get('development_approval_call')
    if not offer or _approval(snapshot, task, claim, wait['interaction_spec']) != offer:
        raise StaleInteraction('No current protected approval offer.')
    history = [row for row in snapshot['decisions'] if (row.get('task_name'), row.get('claim_id'), row.get('binding_id'))
               == (task, claim, binding)]
    latest = next((row for row in reversed(history) if row.get('to') is not None), None)
    if (latest != wait or release_promotion.offer_retired(snapshot, task, claim, binding, offer)
            or any(row.get('kind') in ('interaction_result', 'clarify_result')
                   and (row.get('interaction_id') == wait['interaction_id']
                        or offer in (row.get('development_approval'), row.get('development_declined')))
                   for row in history)):
        raise StaleInteraction('The wait or approval offer was already adjudicated.')
    candidate = next((row['result'] for row in reversed(history[:history.index(wait)])
                      if row.get('kind') == 'task_tool_finished' and row.get('call_id') == offer), {})
    grant = candidate.get('authorization')
    deadline = grant.get('expires') if isinstance(grant, dict) else None
    if not isinstance(deadline, (float, int)) or isinstance(deadline, bool) or not float('-inf') < deadline < float('inf'):
        raise StaleInteraction('The protected approval has no finite deadline.')
    return deadline


def expired_approval_recoverable(snapshot, wait):
    """Read-only eligibility for the authenticated operator's recovery control."""
    try:
        return time.time() >= _recovery_deadline(snapshot, wait)
    except StaleInteraction:
        return False


def recover_expired_approval(store, run_id, *, expected_revision, claim_id, interaction_id):
    """Trusted operator adapter only. Retire an unanswered offer, never answer it."""
    snapshot = _snapshot(store, run_id, expected_revision)
    wait = next((row for row in reversed(snapshot['decisions']) if row.get('kind') == 'interaction_wait'
                 and row.get('interaction_id') == interaction_id and row.get('claim_id') == claim_id), None)
    if wait is None:
        raise StaleInteraction('Interaction not found.')
    deadline = _recovery_deadline(snapshot, wait)

    @contextmanager
    def publish_recovery(_record):
        if not time.time() >= deadline:
            raise StaleInteraction('The protected approval has not expired.')
        yield

    facts = {key: wait[key] for key in ('task_name', 'claim_id', 'binding_id', 'stop_revision', 'turn_id',
                                      'call_id', 'request_id', 'interaction_id')}
    decision = dict(facts, kind='interaction_expired_recovered', source='evolis_dashboard',
                    expired_offer_call_id=wait['development_approval_call'], **{'from': 'B', 'to': 'R'})
    return _commit(store, run_id, expected_revision, decision=decision,
                   task_states={wait['task_name']: 'R'}, publication=publish_recovery)


def _answers(questions, answers):
    if not isinstance(answers, list) or len(answers) != len(questions):
        raise ValueError('Answer count must match the form.')
    rows = []
    for q, answer in zip(questions, answers):
        multi = q['kind'] == 'multi_select'
        if multi and not isinstance(answer, list) or not multi and not isinstance(answer, str):
            raise ValueError('Invalid answer type.')
        values = answer if multi else ([answer] if answer else [])
        for v in values:
            _text(v)
        other = [v for v in values if v not in q['choices']]
        if (not values and q['required'] or len(set(values)) != len(values)
                or q['kind'] != 'text_input' and (len(other) > 1 or other and not q['allow_other'])):
            raise ValueError('Invalid or missing response.')
        rows.append(dict(question=q['question'], choices_offered=q['choices'] or None,
                         status='answered' if values else 'skipped', user_response=answer if values else None))
    return {'responses': rows, 'outcome': 'submitted'}


def _resolution_followup(snapshot: dict[str, Any], wait: dict[str, Any], result: dict[str, Any],
                         wake: Any) -> dict[str, Any] | None:
    decisions: list[dict[str, Any]] = snapshot['decisions']
    entry = decisions.index(wait)
    if crosses_boundary(decisions, entry + 1, len(decisions)):
        return wake
    current = stalled_receipt(decisions, wait['task_name'], wait, through=entry)
    if current is None:
        return wake
    if (wait['interaction_spec']['mode'] == 'question' and _development_question(snapshot['definition']['id'], wait)
            and current[1].get('stalled_alert', dict[str, object]()).get('reason') == HOST_APPROVAL):
        # An answer cannot release the guard or schedule another attempt.
        result['retained_host_alert_revision'] = current[0]
        return None
    clear = stalled_clear(wait, source=result['source'], observed_at=datetime.now(timezone.utc).isoformat())
    if wake is None:
        return clear
    # RunStore can atomically append only two records. Keep the wake directly
    # after its result; make the clear part of that same authoritative result.
    result['stalled_alert_cleared'] = clear
    return wake


def resolve_interaction(store, run_id, *, expected_revision, claim_id, interaction_id, source, answers):
    snapshot = _snapshot(store, run_id, expected_revision)
    if source not in ('hermes', 'evolis_dashboard'):
        raise ValueError('Invalid interaction source.')
    wait = next((row for row in reversed(snapshot['decisions']) if row.get('kind') == 'interaction_wait'
                 and row.get('interaction_id') == interaction_id and row.get('claim_id') == claim_id), None)
    if not wait:
        raise StaleInteraction('Interaction not found.')
    task = wait['task_name']
    binding = _owner(snapshot, task, claim_id, 'B')
    if (active_block(snapshot, task, claim_id, binding) != wait
            or wait['stop_revision'] != snapshot['control'].get('stop_revision')):
        raise StaleInteraction('Interaction is no longer open.')
    if source == 'hermes':
        if wait.get('dashboard_only'):
            raise StaleInteraction('This approval can only be submitted on Dashboard.')
        if snapshot['control'].get('session_ended'):
            raise StaleInteraction('The original session has ended.')
    spec = wait['interaction_spec']
    facts = {key: wait[key] for key in ('task_name', 'claim_id', 'binding_id', 'stop_revision', 'turn_id', 'call_id', 'request_id', 'interaction_id')}
    result: dict = dict(facts, kind='interaction_result', source=source, reason='sufficient', **{'from': 'B', 'to': 'R'})
    publication = None
    if spec['mode'] == 'env_secret':
        @contextmanager
        def publish_secrets(record):
            with secret_transaction(store._profile, run_id, spec['env_vars'], answers) as metadata:
                record.update(metadata)
                record['interaction_result'] = dict(provided_keys=metadata['provided_keys'], injected=True)
                yield
        publication = publish_secrets
    else:
        result['interaction_result'] = _answers(spec['questions'], answers)
        if 'pdf_review_offer' in wait:
            call, offer = _pdf_review(snapshot, task, claim_id, spec)
            if offer is None or call != wait['pdf_review_offer']:
                raise StaleInteraction('The PDF review offer changed.')
            builtin_math_paper.require_native_reviewer(store._profile, offer['reviewer_id'])
            result['pdf_review_offer'] = call
            result['pdf_review_result'] = builtin_math_paper.native_verdict(
                offer['identity'], answers, paper_only=builtin_math_paper.paper_only(snapshot))
        if approval := wait.get('development_approval_call'):
            if _approval(snapshot, task, claim_id, spec) != approval:
                raise StaleInteraction('Approval candidate changed.')
            grant = next(row['result'].get('authorization') for row in reversed(snapshot['decisions'])
                         if row.get('kind') == 'task_tool_finished' and row.get('call_id') == approval
                         and row.get('claim_id') == claim_id and row.get('binding_id') == binding)
            choice = answers[0]
            if choice in (builtin_pipeline.APPROVE, release_promotion.APPROVE_PUBLISH):
                result['development_approval'] = approval
            elif choice in (builtin_pipeline.DECLINE, release_promotion.DECLINE_PUBLISH):
                result['development_declined'] = approval
            else:
                raise ValueError('Exact approval choice required.')

            @contextmanager
            def publish_approval(record):
                now = time.time()
                if grant is not None and not (type(grant.get('expires')) in (float, int) and now < grant['expires'] < float('inf')):
                    raise StaleInteraction('Approval expired.')
                if 'development_approval' in record:
                    record['approved_at'] = now
                yield
            publication = publish_approval
    wake = clarify_wake_offer(snapshot, result) if source == 'evolis_dashboard' else None
    if source == 'evolis_dashboard' and wake is None:
        raise StaleInteraction('Interaction has no authorized wake target.')
    return _commit(store, run_id, expected_revision, decision=result, task_states={task: 'R'},
                   followup=_resolution_followup(snapshot, wait, result, wake),  # pyright: ignore[reportUnknownArgumentType]
                   publication=publication)
