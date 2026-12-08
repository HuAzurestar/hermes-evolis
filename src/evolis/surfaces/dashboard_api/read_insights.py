"""Profile-scoped Insights from committed Runs and their trajectory observations."""
from collections import defaultdict

from evolis.contracts.dashboard import HealthBreakdown, HealthInsights
from evolis.core.query import QueryNotFound
from evolis.core.trajectory.index_activity import health_groups
from evolis.core.trajectory.trajectory import TrajectoryStore

from .read_common import aware_time, safe_identifier
from .read_health_stats import diagnostics, health_metrics

__all__ = ['insights']


def _group_events(runs, events):
    grouped = defaultdict(list)
    for row in events:
        grouped['workflow', runs[row['run_id']]['workflow_id']].append(row)
        for dimension in ('model', 'agent_runtime'):
            if key := safe_identifier(row[dimension]):
                grouped[dimension, key].append(row)
    return grouped


def _breakdowns(runs, events, until):
    grouped = _group_events(runs, events)
    members = defaultdict(set)
    for run_id, run in runs.items():
        members['workflow', run['workflow_id']].add(run_id)
    for bucket, rows in grouped.items():
        members[bucket].update(row['run_id'] for row in rows)
    return [HealthBreakdown.model_validate(dict(dimension=dimension, key=key, metrics=health_metrics(
        {run_id: runs[run_id] for run_id in members[dimension, key]}, grouped.get((dimension, key), ()),
        ended_before=until))) for dimension, key in sorted(members)]


def _repository(views, run):
    try:
        snapshot = views.queries.run_snapshot(run['run_id'])
    except QueryNotFound:
        return 'Unspecified'
    scope = snapshot.get('execution_scope') or {}
    repo = (scope.get('workflow_config') or {}).get('repository')
    # Only an explicit repository slug from frozen config, not a workspace path or remote URL.
    slug_pattern = r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}'
    return safe_identifier(repo, pattern=slug_pattern) or 'Unspecified'


def _in_window(value, since, until):
    at = aware_time(value)
    return at is not None and (since is None or since <= at) and (until is None or at < until)


def insights(views, params):
    since, until = params.get('since'), params.get('until')
    if since is not None and until is not None and since >= until:
        raise ValueError('Expected an increasing Insights time window')
    visible = {run['run_id']: run for run in views.queries.run_list()['runs']}
    store = TrajectoryStore(views.queries.root)
    rows = [row for row in health_groups(store, since=since, until=until) if row['run_id'] in visible]
    observed = {row['run_id'] for row in rows}
    runs = {run_id: {**run, 'workflow_id': safe_identifier(run['workflow_id']) or 'workflow',
                     'updated_at': aware_time(run.get('updated_at')), 'repository': _repository(views, run)}
            for run_id, run in visible.items() if run_id in observed or (since is None and until is None)
            or _in_window(run.get('created_at'), since, until)}
    return HealthInsights.model_validate(dict(
        **health_metrics(runs, rows, ended_before=until).model_dump(),
        breakdowns=_breakdowns(runs, rows, until), **diagnostics(runs, rows),
    ))
