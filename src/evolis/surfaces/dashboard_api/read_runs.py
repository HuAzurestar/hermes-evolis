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
from evolis.contracts.dashboard_rollups import RunLite, RunLitePage, TurnLease
from evolis.core.continuation import pending_clarify_wake
from evolis.core.continuation_recovery import HOST_APPROVAL
from evolis.core.interaction import StaleInteraction
from evolis.core.query import Queries, QueryNotFound, run_is_stalled
from evolis.core.run_events import read_delivery_observations
from evolis.core.work_budget import BUDGET_PAUSE
from evolis.storage.rollups import indexed, read_index
from evolis.surfaces.dashboard.dashboard_clarify import approval_expired, pending_clarify

from .actions import approval_choice
from .read_common import aware_time, is_preview, page_items, page_window, read_cursor, safe_identifier, safe_text
from .read_delegation import queued_delegation
from .read_disclosure import disclosure_projection
from .read_run_identity import run_identity
from .read_run_wake import run_wake_status
from .read_session import session_context, session_fields
from .read_turn_lease import turn_leases
from .read_workbench import execution_fields, workbench_item

__all__ = ['list_runs', 'get_run', 'run_summary', 'project_indexed_run']

_MAX_EPOCH = 253402300800


def _activity(run, pending_wake):
    control = run['control_state']
    if control in ('completed', 'cancelled', 'failed'):
        return 'inactive'
    if control == 'session_ended' and pending_wake:
        return 'pending_wake'
    if run['state'] == 'B':
        return 'awaiting_human'
    if run.get('execution_reason') in ('host_approval_pending', HOST_APPROVAL):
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
        execution_observed_until=aware_time(run.get('execution_observed_until')),
        **execution_fields(run.get('execution_state'), run.get('execution_reason'), run.get('execution_diagnostic')),
    ))


def _wait_cause(run):
    alert = run.get('stalled_alert') or {}
    if run.get('execution_reason') == 'host_approval_pending':
        return None
    reason = alert.get('reason')
    if reason == HOST_APPROVAL:
        return 'host_approval_timeout' if alert.get('outcome') == 'timeout' else None
    if run.get('wait_cause') == 'ci_not_triggered':
        return 'ci_not_triggered'
    if reason in ('heat_approval_not_requested', 'host_approval_timeout'):
        return 'host_approval_timeout'
    if reason in ('ci_not_triggered', BUDGET_PAUSE):
        return reason
    return None


def _has_wake(queries, snapshot):
    if offer := pending_clarify_wake(snapshot, ()):
        observed = read_delivery_observations(
            queries.root, snapshot['run_id'], snapshot['revision'], offer['delivery_id'])
        return bool(pending_clarify_wake(snapshot, observed))
    return False


def _listed_summary(views, run):
    pending = False
    if run['control_state'] == 'session_ended':
        try:
            snap = views.queries.run_snapshot(run['run_id'])
        except QueryNotFound:
            snap = None
        pending = bool(snap and snap['revision'] == run['revision'] and _has_wake(views.queries, snap))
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
    wake = run_wake_status(views.queries.root, snapshot) if summary.revision == snapshot['revision'] else None
    return RunSummary.model_validate(summary.model_dump() | _identity(views, summary, snapshot, session)
                                     | {'wake_delivery': wake})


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
    if params.get('view') in ('lite', 'workbench'):
        return _list_lite(views, params)
    sort = params.get('sort', 'active_first')
    status, state, workflow = (params.get(key) for key in ('status', 'state', 'workflow_id'))
    runs = [_listed_summary(views, item) for item in views.queries.run_list()['runs']
            if (state is None or state == item['state']) and (workflow is None or workflow == item['workflow_id'])]
    runs = [item for item in runs if status is None or status == _status(item)]

    def order(item):
        priority = item.activity == 'active' or (item.activity == 'awaiting_human' and item.answerable)
        at = item.created_at if sort == 'created_desc' else item.updated_at
        return sort == 'active_first' and priority, at is not None, at

    if sort in ('active_first', 'waiting_asc'):
        runs = [_with_wait_start(views, item) for item in runs]
    runs.sort(key=attrgetter('run_id'))
    if sort == 'waiting_asc':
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


def _iso(at):
    return at.isoformat(timespec='microseconds') if at is not None else None


def _lease_session(snapshot, summary):
    if summary.control_state != 'active':
        return None
    binding = (snapshot.get('control') or {}).get('binding') or {}
    return safe_identifier(binding.get('session_id')) if binding.get('binding_id') else None


def _ended_at(snapshot, summary):
    control = summary.control_state
    kind = 'run_cancel' if control == 'cancelled' else None
    state = {'completed': 'S', 'failed': 'F'}.get(control)
    if not (kind or state):
        return None
    # The last canonical state transition, not file mtime or a late audit receipt.
    for row in reversed(snapshot['decisions']):
        if (kind and row.get('kind') == kind) or (state and row.get('to') == state and row.get('from') != state):
            return aware_time(row.get('observed_at'))
    return None


class _IndexQueries(Queries):
    """Retain the one snapshot used by run_show for this projection only."""

    def run_snapshot(self, run_id):
        self.snapshot = super().run_snapshot(run_id)
        return self.snapshot


def project_indexed_run(root, run_id, mtime):
    queries = _IndexQueries(root)
    try:
        run = queries.run_show(run_id)
    except QueryNotFound as exc:
        raise FileNotFoundError('Run no longer exists') from exc
    snapshot = queries.snapshot
    run['updated_at'] = snapshot.get('updated_at') or datetime.fromtimestamp(mtime, timezone.utc)
    pending_wake = run['control_state'] == 'session_ended' and _has_wake(queries, snapshot)
    summary = run_summary(run, pending_wake=pending_wake)
    pending = pending_clarify(snapshot) if summary.activity == 'awaiting_human' and summary.state == 'B' else None
    interaction = _interaction(snapshot, summary.current_task, pending=pending) if pending else None
    scope = snapshot.get('execution_scope') or {}
    repository = safe_identifier(scope.get('repository') or (scope.get('workflow_config') or {}).get('repository'),
                                 pattern=r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}')
    return dict(run_id=run_id, revision=summary.revision, workflow=summary.workflow_id,
                disclosure=disclosure_projection(snapshot),
                version=safe_identifier(snapshot.get('evolis_version')) or '',
                repository=repository or '', state=summary.state, control_state=summary.control_state,
                activity=summary.activity, current_task=summary.current_task, created_at=_iso(summary.created_at),
                updated_at=_iso(summary.updated_at), status_label=summary.status_label, answerable=bool(interaction),
                waiting_since=_iso(aware_time(pending[0].get('observed_at'))) if pending and interaction else None,
                answer_deadline=_iso(interaction.expires_at) if isinstance(interaction, Approval) else None,
                lease_session=_lease_session(snapshot, summary), ended_at=_iso(_ended_at(snapshot, summary)))


def _lite_item(row, *, preview, now, leases):
    expires = leases.get(row['lease_session'])
    deadline = row['answer_deadline']
    answerable = bool(not preview and row['answerable'] and (deadline is None or deadline > _iso(now)))
    return RunLite(run_id=row['run_id'], workflow_id=row['workflow'], revision=row['revision'], state=row['state'],
                   control_state=row['control_state'], activity=row['activity'], current_task=row['current_task'],
                   created_at=aware_time(row['created_at']), updated_at=aware_time(row['updated_at']),
                   status_label=row['status_label'], answerable=answerable,
                   waiting_since=aware_time(row['waiting_since']) if answerable else None,
                   turn_lease=TurnLease(expires_at=expires) if expires else None)


_LITE_FILTER = """WITH filtered AS (
    SELECT * FROM runs_lite WHERE (:state IS NULL OR state=:state) AND (:workflow IS NULL OR workflow=:workflow)
    AND (:status IS NULL OR :status=CASE WHEN activity='active' THEN 'active'
         WHEN control_state='completed' THEN 'completed' ELSE 'inactive' END)
) """
_LITE_WINDOW = """, matched AS (
    SELECT *, CASE
        WHEN :sort='active_first' AND activity='active' THEN 1
        WHEN (:sort='waiting_asc' OR (:sort='active_first' AND activity='awaiting_human'))
             AND NOT :preview AND answerable
             AND (answer_deadline IS NULL OR answer_deadline>:now) THEN 1 ELSE 0 END AS sort_rank
    FROM filtered
), ordered AS (
    SELECT *, CASE WHEN :sort='waiting_asc' THEN
             CASE WHEN sort_rank=1 THEN COALESCE(waiting_since, '~') ELSE '~' END END AS asc_at,
           CASE WHEN :sort!='waiting_asc' THEN COALESCE(CASE
             WHEN :sort='created_desc' THEN created_at ELSE updated_at END, '') END AS desc_at
    FROM matched
), cursor AS (
    SELECT sort_rank, asc_at, desc_at FROM ordered WHERE run_id=:anchor
)
SELECT ordered.* FROM ordered LEFT JOIN cursor ON :anchor IS NOT NULL
WHERE :anchor IS NULL OR ordered.sort_rank<cursor.sort_rank OR (ordered.sort_rank=cursor.sort_rank AND (
    ordered.desc_at<cursor.desc_at OR ordered.asc_at>cursor.asc_at OR
    (ordered.desc_at IS cursor.desc_at AND ordered.asc_at IS cursor.asc_at AND run_id>:anchor)))
ORDER BY ordered.sort_rank DESC, ordered.asc_at ASC, ordered.desc_at DESC, run_id LIMIT :limit"""


_LITE_ANCHOR = 'SELECT 1 FROM filtered WHERE run_id=:anchor'
_LITE_COUNTS = """SELECT COUNT(*), COUNT(CASE WHEN activity='active' THEN 1 END),
                  COUNT(CASE WHEN activity='awaiting_human' THEN 1 END),
                  COUNT(CASE WHEN NOT :preview AND answerable AND (answer_deadline IS NULL OR answer_deadline > :now)
                             THEN 1 END) FROM filtered"""


def _list_lite(views, params):
    root = views.queries.root
    rich = params.get('view') == 'workbench'
    if rich and params.get('cursor') is None and not (root / 'evolis').exists():
        return RunPage(items=[], next_cursor=None, total=0, active=0, awaiting_human=0, complete=True)
    indexed(root, project_indexed_run, safe_identifier)
    sort = params.get('sort', 'active_first')
    status, state, workflow = (params.get(key) for key in ('status', 'state', 'workflow_id'))
    resource = ('runs-workbench' if rich else 'runs-lite', status, sort, state, workflow)
    anchor = read_cursor(views, resource, params)
    limit = params.get('limit', 50)
    if rich:
        limit = min(limit, 25)
    now = datetime.now(timezone.utc)
    preview = is_preview(views)
    args = dict(limit=limit + 1, now=_iso(now), preview=preview, state=state, workflow=workflow,
                anchor=anchor, status=status, sort=sort)
    with read_index(root) as db:
        if db is None:
            if anchor is not None:
                raise ValueError('Cursor no longer identifies an item')
            model = RunPage if rich else RunLitePage
            return model(items=[], next_cursor=None, total=0, active=0, awaiting_human=0, complete=False)
        if anchor is not None and not db.execute(_LITE_FILTER + _LITE_ANCHOR, args).fetchone():
            raise ValueError('Cursor no longer identifies an item')
        rows = db.execute(_LITE_FILTER + _LITE_WINDOW, args).fetchall()
        total, active, awaiting, answerable_count = db.execute(_LITE_FILTER + _LITE_COUNTS, args).fetchone()
        complete = db.execute("SELECT 1 FROM metadata WHERE key='runs_complete' AND value='1'").fetchone() is not None
    page = page_window(views, resource, rows, limit, identity=lambda row: row['run_id'])
    if rich:
        session = None if preview or not page['items'] else session_context(views)
        items = [workbench_item(views, row, session, _identity, _interaction) for row in page['items']]
        return RunPage(items=items, next_cursor=page['next_cursor'], total=total, active=active,
                       awaiting_human=awaiting, complete=complete)
    session_ids = {row['lease_session'] for row in page['items'] if row['lease_session'] is not None and not preview}
    leases = turn_leases(root, session_ids, now)
    return RunLitePage(items=[_lite_item(row, preview=preview, now=now, leases=leases) for row in page['items']],
                       next_cursor=page['next_cursor'], total=total, active=active,
                       awaiting_human=awaiting, answerable_count=answerable_count, complete=complete)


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
    pending = pending_clarify(snapshot) if visible and task and summary.state == 'B' else None
    interaction = _interaction(snapshot, task, pending=pending) if pending else None
    return RunDetail.model_validate(dict(
        **(summary.model_dump() | _identity(views, summary, snapshot, session) | {
            'answerable': interaction is not None,
            'wake_delivery': run_wake_status(views.queries.root, snapshot) if visible else None,
            'interaction_kind': interaction.kind if interaction else None,
            'waiting_since': aware_time(pending[0].get('observed_at')) if pending and interaction else None,
        }),
        task_states={key: value for key, value in run['task_states'].items() if safe_identifier(key)},
        pending_interaction=interaction,
        queued_delegation=queued_delegation(views, snapshot, summary) if visible else None,
        wait_cause=_wait_cause(run) if visible else None,
    ))
