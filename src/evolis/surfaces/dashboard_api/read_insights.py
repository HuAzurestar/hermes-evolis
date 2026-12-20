"""Profile-scoped Insights from committed Runs and their trajectory observations."""
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone

from evolis.contracts.dashboard import HealthBreakdown, HealthInsights, RunRevisionRef
from evolis.contracts.dashboard_rollups import DailyBucket, DailyInsights, Hotspot, HotspotRuns, RollupMetrics
from evolis.core.query import QueryNotFound
from evolis.core.trajectory.index_activity import health_groups
from evolis.core.trajectory.trajectory import TrajectoryStore
from evolis.core.trajectory.trajectory_stats import BILLABLE
from evolis.storage.rollups import dimensions, indexed, metric_values, read_index

from .read_common import aware_time, page_window, read_cursor, safe_identifier
from .read_health_stats import diagnostics, health_metrics
from .read_runs import project_indexed_run

__all__ = ['insights']

_MAX_WINDOW_DAYS = 90
_ROLLUP_FILTERS = frozenset(('window', 'range', 'dim', 'workflow_id', 'evolis_version'))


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


def insights(views, params, *, pricing=None):
    if params.get('view') == 'hotspot':
        return _hotspot_runs(views, params)
    if params.get('view') == 'rollups' or _ROLLUP_FILTERS.intersection(params):
        return _daily_insights(views, params, pricing)
    return _legacy_insights(views, params)


def _legacy_insights(views, params):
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


def _window(params):
    window = params.get('window', params.get('range', '7d'))
    if window not in ('7d', '30d', '90d'):
        raise ValueError('Unsupported rollup range')
    until = datetime.now(timezone.utc).date() + timedelta(days=1)
    since = None
    for key in ('since', 'until'):
        if (at := params.get(key)) is not None:
            utc = aware_time(at)
            if not utc or utc.time() != time.min:
                raise ValueError('Daily rollups require UTC midnight bounds')
            if key == 'since':
                since = utc.date()
            else:
                until = utc.date()
    since = since or (until - timedelta(days=int(window[:-1])))
    if not 1 <= (until - since).days <= _MAX_WINDOW_DAYS:
        raise ValueError('Expected an increasing rollup window of at most 90 days')
    return since, until


def _complete(db):
    return db.execute("SELECT 1 FROM metadata WHERE key='insights_complete' AND value='1'").fetchone() is not None


def _costs(db, pricing, args, groups, totals):
    if pricing is None:
        return
    if pricing.usd_to_cny is not None:
        for values in (*groups.values(), totals):
            if 'cost_usd' in values:
                values['cost_cny'] = values['cost_usd'] * float(pricing.usd_to_cny)
    if not pricing.rates:
        return
    for row in _cohort_rows(db, args, 'SELECT * FROM billing WHERE dimension=:dim'):
        # Only same-price, same-reporting-mask samples are aggregated together.
        usage = {key: row[key] if row['mask'] & (1 << i) else None for i, key in enumerate(BILLABLE)}
        if (usd := pricing.usd(dict(provider=row['provider'], model=row['model'], usage=usage))) is None:
            continue
        group = groups[row['day'], row['workflow'], row['version'], row['label']]
        for values in (group, totals):
            values['cost_samples'] += row['samples']
            values['cost_usd'] += float(usd)
            if pricing.usd_to_cny is not None:
                values['cost_cny'] += float(usd * pricing.usd_to_cny)


# The primary key starts with (dimension, day, workflow, version). A day
# range followed by an optional workflow predicate visits every workflow.
# For a selected cohort, seek each of the at most 90 days by equality.
_COHORT_DAYS = """WITH RECURSIVE days(day) AS (
    SELECT :start UNION ALL SELECT date(day, '+1 day') FROM days WHERE date(day, '+1 day') < :end
) """
_COHORT_FILTER = ' AND day IN (SELECT day FROM days) AND workflow=:workflow'
_METRICS = 'SELECT day, workflow, version, label, metric, amount FROM daily_rollups WHERE dimension=:dim'
_RUN_TOTALS = "SELECT metric, SUM(amount) FROM daily_rollups WHERE dimension='workflow' AND metric GLOB 'run*'"
_HOTSPOTS = 'SELECT repository, workflow, task, subtype, SUM(hits) AS hits FROM hotspot_counts WHERE 1'
_HOT_ORDER = """ GROUP BY repository, workflow, task, subtype
    ORDER BY hits DESC, repository, workflow, task, subtype LIMIT 20"""


def _cohort_rows(db, args, query, suffix=''):
    if args['workflow'] is not None:
        query = _COHORT_DAYS + query + _COHORT_FILTER
    else:
        query += ' AND day>=:start AND day<:end'
    if args['version'] is not None:
        query += ' AND version=:version'
    return db.execute(query + suffix, args)


def _daily_insights(views, params, pricing):
    dim = params.get('dim', 'workflow')
    if dim not in dimensions():
        raise ValueError('Unknown rollup dimension')
    since, until = _window(params)
    root = views.queries.root
    indexed(root, project_indexed_run, safe_identifier)
    groups, totals, hotspots, complete = defaultdict(Counter), Counter(), [], False
    start, end = since.isoformat(), until.isoformat()
    with read_index(root) as db:
        if db is not None:
            args = dict(dim=dim, start=start, end=end, workflow=params.get('workflow_id'),
                        version=params.get('evolis_version'))
            rows = _cohort_rows(db, args, _METRICS, ' ORDER BY day, workflow, version, label')
            for day, workflow, version, label, metric, amount in rows:
                groups[day, workflow, version, label][metric] = amount
                if dim == 'workflow' or not metric.startswith('run'):
                    totals[metric] += amount
            if dim != 'workflow':
                totals.update(dict(_cohort_rows(db, args, _RUN_TOTALS, ' GROUP BY metric')))
            _costs(db, pricing, args, groups, totals)
            hot_rows = _cohort_rows(db, args, _HOTSPOTS, _HOT_ORDER)
            hotspots = [Hotspot(repository=repo or None, workflow=workflow, task=task or None, subtype=subtype,
                                count=count) for repo, workflow, task, subtype, count in hot_rows]
            complete = _complete(db)
    return DailyInsights(since=since, until=until, dimension=dim, complete=complete,
                         totals=RollupMetrics.model_validate(metric_values(totals)), hotspots=hotspots,
                         days=[DailyBucket(day=date.fromisoformat(day), workflow=workflow,
                                           evolis_version=version or None, key=label or None,
                                           metrics=RollupMetrics.model_validate(metric_values(values)))
                               for (day, workflow, version, label), values in groups.items()])


def _hotspot_runs(views, params):
    since, until = _window(params)
    root = views.queries.root
    workflow, subtype = params.get('workflow_id'), params.get('subtype')
    if not workflow or not subtype:
        raise ValueError('Hotspot requires workflow_id and subtype')
    repository, task = params.get('repository') or '', params.get('task') or ''
    start, end = since.isoformat(), until.isoformat()
    version = params.get('evolis_version')
    resource = ('hotspot', start, end, repository, workflow, task, subtype, version)
    anchor = read_cursor(views, resource, params)
    limit = params.get('limit', 50)
    indexed(root, project_indexed_run, safe_identifier)
    with read_index(root) as db:
        if db is None:
            if anchor is not None:
                raise ValueError('Cursor no longer identifies an item')
            return HotspotRuns(since=since, until=until, complete=False, items=[], next_cursor=None)
        select = '''FROM hotspot_refs AS h JOIN runs_lite AS r ON r.run_id=h.run_id AND r.revision=h.revision
                    WHERE h.repository=? AND h.workflow=? AND h.task=? AND h.subtype=? AND h.day>=? AND h.day<?
                          AND (? IS NULL OR h.version=?)'''
        args = (repository, workflow, task, subtype, start, end, version, version)
        if anchor is not None and not db.execute(f'SELECT 1 {select} AND h.run_id=? LIMIT 1',
                                                (*args, anchor)).fetchone():
            raise ValueError('Cursor no longer identifies an item')
        rows = db.execute(f'SELECT DISTINCT h.run_id, h.revision {select} AND h.run_id>? '
                          'ORDER BY h.run_id LIMIT ?', (*args, anchor or '', limit + 1)).fetchall()
        page = page_window(views, resource, rows, limit, identity=lambda row: row['run_id'])
        items = [RunRevisionRef(run_id=row['run_id'], revision=row['revision']) for row in page['items']]
        return HotspotRuns(since=since, until=until, complete=_complete(db),
                           next_cursor=page['next_cursor'], items=items)
