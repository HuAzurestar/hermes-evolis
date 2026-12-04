"""Committed Run list and detail DTOs (no snapshot fields pass through)."""
from datetime import datetime, timezone
from operator import attrgetter

from evolis.contracts.dashboard import (
    Approval,
    InputQuestion,
    InputRequest,
    QueuedDelegation,
    RunDetail,
    RunPage,
    RunSummary,
)
from evolis.core.continuation import pending_clarify_wake
from evolis.core.query import QueryNotFound
from evolis.core.run_events import read_observations
from evolis.surfaces.dashboard.dashboard_clarify import approval_expired, pending_clarify

from .read_common import aware_time, is_preview, page_items, safe_identifier, safe_text
from .read_trajectory import observations

__all__ = ['list_runs', 'get_run', 'run_summary']

_MAX_EPOCH = 253402300800
_QUEUE_START = frozenset(('await_operation', 'external_operation_started'))


def _activity(run, pending_wake):
    control = run['control_state']
    if control in ('completed', 'cancelled', 'failed'):
        return 'inactive'
    if control == 'session_ended' and pending_wake:
        return 'pending_wake'
    if run['state'] == 'B':
        return 'awaiting_human'
    if run.get('stalled_alert'):
        return 'awaiting_human' if _wait_cause(run) == 'host_approval_timeout' else 'stalled'
    return 'active' if control == 'active' and run['state'] in ('P', 'R') else 'inactive'


def run_summary(run, *, pending_wake=False):
    return RunSummary.model_validate(dict(
        run_id=run['run_id'], workflow_id=safe_identifier(run['workflow_id']) or 'workflow',
        revision=run['revision'], state=run['state'], control_state=run['control_state'],
        activity=_activity(run, pending_wake), current_task=safe_identifier(run['current_task']),
        created_at=aware_time(run.get('created_at')), updated_at=aware_time(run.get('updated_at')),
    ))


def _wait_cause(run):
    if run['state'] == 'B' or run.get('stalled_alert'):
        reason = (run.get('stalled_alert') or {}).get('reason')
        if reason in ('heat_approval_not_requested', 'host_approval_timeout'):
            return 'host_approval_timeout'
        if reason == 'ci_not_triggered':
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


def list_runs(views, params):
    sort = params.get('sort', 'active_first')
    status, state, workflow = (params.get(key) for key in ('status', 'state', 'workflow_id'))
    runs = [_listed_summary(views, item) for item in views.queries.run_list()['runs']
            if (state is None or state == item['state']) and (workflow is None or workflow == item['workflow_id'])]
    runs = [item for item in runs if status is None or status == _status(item)]

    def order(item):
        at = item.updated_at if sort == 'updated_desc' else item.created_at
        return sort == 'active_first' and item.activity == 'active', at is not None, at

    runs.sort(key=attrgetter('run_id'))
    runs.sort(key=order, reverse=True)
    resource = ('runs', status, sort, state, workflow)
    return RunPage(**page_items(views, resource, runs, params, identity=attrgetter('run_id')))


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


def _interaction(snapshot, task):
    if not (pending := pending_clarify(snapshot)):
        return None
    wait, candidate = pending
    if wait['kind'] != 'interaction_wait' or wait['task_name'] != task or approval_expired(candidate):
        return None
    spec = wait['interaction_spec']
    if spec['mode'] != 'question':
        return None
    fields = dict(interaction_id=wait['interaction_id'], claim_id=wait['claim_id'], task_name=task)
    if candidate:
        return Approval(kind='approval', reason='Approval required', expires_at=_expiration(candidate), **fields)
    if questions := _questions(spec):
        return InputRequest(kind='input', reason=safe_text(spec.get('reason')) or 'Input required',
                            questions=questions, **fields)
    return None


def _started(row, fallback):
    for key in ('started_at', 'observed_at', 'created_at'):
        value = row.get(key)
        if timestamp := _epoch(value) or aware_time(value):
            return timestamp
    return fallback


def _queued(views, snapshot, run):
    waiting = ((snapshot.get('control') or {}).get('await') or {}).get('operation_id')
    if not waiting:
        return None
    rows = [(rev, row) for rev, row in enumerate(snapshot['decisions'], 1)
            if row.get('task_name') == run.current_task and row.get('operation_id') == waiting]
    entry = next(((rev, row) for rev, row in rows if row['kind'] in _QUEUE_START), None)
    if entry is None:
        return None
    revision, start = entry
    target = {'multica-review': 'Multica review', 'multica-role': 'Multica role'}.get(start.get('provider'),
                                                                                  'Delegated task')
    at = _started(start, None) or next((row['observed_at'] for row in observations(views, run_id=run.run_id)
                                      if row['revision'] == revision and row['kind'] == f"run.{start['kind']}"), None)
    if at is None:
        return None  # No trustworthy start time for this older wait.
    elapsed = max(0, int((datetime.now(timezone.utc) - at).total_seconds() * 1000))
    return QueuedDelegation(target=target, issue_url=None, wait_duration_ms=elapsed,
                            retry_count=sum(bool(row.get('retry_of')) for _, row in rows))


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
    return RunDetail.model_validate(dict(
        **summary.model_dump(),
        task_states={key: value for key, value in run['task_states'].items() if safe_identifier(key)},
        pending_interaction=_interaction(snapshot, task) if visible and task and summary.state == 'B' else None,
        queued_delegation=_queued(views, snapshot, summary) if visible and summary.state == 'Q' else None,
        wait_cause=_wait_cause(run) if visible else None,
    ))
