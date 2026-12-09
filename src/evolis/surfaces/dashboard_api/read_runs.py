"""Committed Run list and detail DTOs (no snapshot fields pass through)."""
from datetime import datetime, timezone
from operator import attrgetter

from evolis.contracts.dashboard import (
    Approval,
    InputQuestion,
    InputRequest,
    RunDetail,
    RunPage,
    RunSummary,
)
from evolis.core.continuation import pending_clarify_wake
from evolis.core.continuation_recovery import HOST_APPROVAL
from evolis.core.interaction import StaleInteraction
from evolis.core.query import QueryNotFound, run_is_stalled
from evolis.core.run_events import read_observations
from evolis.core.work_budget import BUDGET_PAUSE
from evolis.surfaces.dashboard.dashboard_clarify import approval_expired, pending_clarify

from .actions import approval_choice
from .read_common import aware_time, is_preview, page_items, safe_identifier, safe_text
from .read_delegation import queued_delegation
from .read_run_identity import run_identity
from .read_session import session_context, session_fields

__all__ = ['list_runs', 'get_run', 'run_summary']

_MAX_EPOCH = 253402300800


def _activity(run, pending_wake):
    control = run['control_state']
    if control in ('completed', 'cancelled', 'failed'):
        return 'inactive'
    if control == 'session_ended' and pending_wake:
        return 'pending_wake'
    if run['state'] == 'B':
        return 'awaiting_human'
    if run_is_stalled(run):
        return 'awaiting_human' if _wait_cause(run) in ('host_approval_timeout', BUDGET_PAUSE) else 'stalled'
    return 'active' if control == 'active' and run['state'] in ('P', 'R') else 'inactive'


def run_summary(run, *, pending_wake=False):
    return RunSummary.model_validate(dict(
        run_id=run['run_id'], workflow_id=safe_identifier(run['workflow_id']) or 'workflow',
        revision=run['revision'], state=run['state'], control_state=run['control_state'],
        activity=_activity(run, pending_wake), current_task=safe_identifier(run['current_task']),
        created_at=aware_time(run.get('created_at')), updated_at=aware_time(run.get('updated_at')),
        status_label=run.get('display_status'),
    ))


def _wait_cause(run):
    reason = (run.get('stalled_alert') or {}).get('reason')
    if reason == HOST_APPROVAL:
        return 'host_approval_timeout'
    if run.get('wait_cause') == 'ci_not_triggered':
        return 'ci_not_triggered'
    if reason in ('heat_approval_not_requested', 'host_approval_timeout'):
        return 'host_approval_timeout'
    if reason in ('ci_not_triggered', BUDGET_PAUSE):
        return reason
    return None


def _has_wake(views, snapshot):
    return bool(pending_clarify_wake(snapshot, read_observations(views.queries.store, snapshot)))


def _listed_summary(views, run):
    pending = False
    if run['control_state'] == 'session_ended':
        try:
            snap = views.queries.run_snapshot(run['run_id'])
        except QueryNotFound:
            snap = None
        pending = bool(snap and snap['revision'] == run['revision'] and _has_wake(views, snap))
    return run_summary(run, pending_wake=pending)


def _status(run):
    if run.activity == 'active':
        return 'active'
    return 'completed' if run.control_state == 'completed' else 'inactive'


def _identity(views, summary, snapshot, session):
    if is_preview(views) or snapshot is None or summary.revision != snapshot['revision']:
        return {}
    binding = (snapshot.get('control') or {}).get('binding') or {}
    return run_identity(views.queries.root, snapshot) | session_fields(binding, session)


def _page_summary(views, summary, session):
    if is_preview(views):
        return summary
    try:
        snapshot = views.queries.run_snapshot(summary.run_id)
    except QueryNotFound:
        return summary
    return RunSummary.model_validate(summary.model_dump() | _identity(views, summary, snapshot, session))


def _with_wait_start(views, summary):
    if is_preview(views) or summary.activity != 'awaiting_human' or summary.state != 'B':
        return summary
    try:
        snapshot = views.queries.run_snapshot(summary.run_id)
    except QueryNotFound:
        return summary
    if snapshot['revision'] != summary.revision:
        return summary
    pending = pending_clarify(snapshot)
    if not pending or not _interaction(snapshot, summary.current_task, pending=pending):
        return summary
    return summary.model_copy(update={'answerable': True, 'waiting_since': aware_time(pending[0].get('observed_at'))})


def list_runs(views, params):
    sort = params.get('sort', 'active_first')
    status, state, workflow = (params.get(key) for key in ('status', 'state', 'workflow_id'))
    runs = [_listed_summary(views, item) for item in views.queries.run_list()['runs']
            if (state is None or state == item['state']) and (workflow is None or workflow == item['workflow_id'])]
    runs = [item for item in runs if status is None or status == _status(item)]

    def order(item):
        active_first = sort == 'active_first' and item.activity == 'active'
        at = item.updated_at if sort == 'updated_desc' or active_first else item.created_at
        return sort == 'active_first' and item.activity == 'active', at is not None, at

    runs.sort(key=attrgetter('run_id'))
    if sort == 'waiting_asc':
        runs = [_with_wait_start(views, item) for item in runs]
        runs.sort(key=lambda item: (not item.answerable, item.waiting_since is None, item.waiting_since))
    else:
        runs.sort(key=order, reverse=True)
    resource = ('runs', status, sort, state, workflow)
    page = page_items(views, resource, runs, params, identity=attrgetter('run_id'))
    session = session_context(views) if page['items'] and not is_preview(views) else None
    return RunPage(items=[_page_summary(views, item, session) for item in page['items']],
                   next_cursor=page['next_cursor'], total=len(runs),
                   active=sum(item.activity == 'active' for item in runs),
                   awaiting_human=sum(item.activity == 'awaiting_human' for item in runs))


def _questions(spec):
    result = []
    for row in spec.get('questions', ()):
        text, choices = safe_text(row['question']), row.get('choices') or []
        if text is None or any(safe_text(choice) is None for choice in choices):
            return None
        result.append(InputQuestion(question=text, kind=row['kind'], choices=choices,
                                    allow_other=row.get('allow_other', False), required=row.get('required', True)))
    return result or None


def _expiration(candidate):
    value = (candidate.get('authorization') or {}).get('expires')
    return _epoch(value)


def _epoch(value):
    if isinstance(value, (float, int)) and not isinstance(value, bool) and 0 <= value < _MAX_EPOCH:
        return datetime.fromtimestamp(value, timezone.utc)
    return None


def _approval_reason(spec, candidate):
    try:
        action = approval_choice(spec['questions'], 'approve')
        approval_choice(spec['questions'], 'decline')
    except StaleInteraction:
        return None
    head = safe_identifier(candidate.get('head_sha'), pattern=r'[a-f0-9]{40}')
    if not head:
        return None
    target = candidate.get('target_branch') or (candidate.get('policy') or {}).get('base_branch')
    branch = safe_identifier(target, pattern=r'[A-Za-z0-9][A-Za-z0-9_.+/-]{0,127}')
    return f'{action} · Candidate {head}' + (f' · Target {branch}' if branch else '')


def _interaction(snapshot, task, *, pending=None):
    if not (pending := pending or pending_clarify(snapshot)):
        return None
    wait, candidate = pending
    if wait['kind'] != 'interaction_wait' or wait['task_name'] != task or approval_expired(candidate):
        return None
    spec = wait['interaction_spec']
    if spec['mode'] != 'question':
        return None
    fields = dict(interaction_id=wait['interaction_id'], claim_id=wait['claim_id'], task_name=task)
    if candidate:
        reason = _approval_reason(spec, candidate)
        return Approval(kind='approval', reason=reason, expires_at=_expiration(candidate), **fields) if reason else None
    if questions := _questions(spec):
        return InputRequest(kind='input', reason=safe_text(spec.get('reason')) or 'Input required',
                            questions=questions, **fields)
    return None


def get_run(views, run_id, params):
    run, timeline, snapshot = views.queries.run_detail_with(run_id, lambda snapshot: snapshot)
    if params.get('revision', run['revision']) != run['revision']:
        # The JSON RunStore only retains the latest exact snapshot. Do not
        # reconstruct control state from an incomplete decision trail.
        raise QueryNotFound('Run revision not found')
    pending_wake = run['control_state'] == 'session_ended' and bool(pending_clarify_wake(snapshot, timeline['events']))
    run['updated_at'] = snapshot.get('updated_at') or next(
        (row['observed_at'] for row in reversed(snapshot['decisions']) if aware_time(row.get('observed_at'))),
        snapshot.get('created_at') if run['revision'] == 0 else None)
    summary = run_summary(run, pending_wake=pending_wake)
    visible = not is_preview(views)
    task = summary.current_task
    session = session_context(views) if visible else None
    return RunDetail.model_validate(dict(
        **(summary.model_dump() | _identity(views, summary, snapshot, session)),
        task_states={key: value for key, value in run['task_states'].items() if safe_identifier(key)},
        pending_interaction=_interaction(snapshot, task) if visible and task and summary.state == 'B' else None,
        queued_delegation=queued_delegation(views, snapshot, summary) if visible else None,
        wait_cause=_wait_cause(run) if visible else None,
    ))
