"""Run narrative fragment with on-demand, Run-scoped payload expansion."""

from collections import defaultdict
from contextlib import closing
import json
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from pathlib import Path
import re
import sqlite3
from urllib.parse import quote, urlencode

from .dashboard_runs import EVENT_LABELS, facts, timestamp
from ...core.trajectory.trajectory import TOKEN_FIELDS, TrajectoryStore
from ...core.trajectory.trajectory_stats import Pricing, checkout_action, summarize


ANCHOR = 'narrative-timeline'
_PRESETS = {'all': 'Full trajectory', 'business': 'Business events', 'tools': 'Tools', 'decisions': 'Run decisions',
            'delegation': 'Delegation', 'model': 'Model calls', 'errors': 'Errors and interruptions'}
_ORDERS = {'stage': 'By stage · earliest first', 'latest': 'By stage · newest first',
           'chronological': 'Chronological'}
_PROBLEMS = frozenset(('error', 'failed', 'denied', 'blocked', 'interrupted', 'cancelled', 'canceled'))
_LABELS = {
    'run.created': 'Run created', 'bind': 'Run bound', 'task.checkout': 'Checkout',
    'task_tool.started': 'Task tool started', 'task_tool.finished': 'Task tool finished',
    'turn.started': 'Turn started', 'turn.response': 'Assistant responded', 'turn.finished': 'Turn ended',
    'llm.request': 'Model request', 'llm.usage': 'Model responded', 'llm.error': 'Model request failed',
    'tool.started': 'Tool called', 'tool.finished': 'Tool returned',
    'subagent.started': 'Subagent started', 'subagent.finished': 'Subagent ended',
    'child.span': 'Multica child execution',
}
# These business projections duplicate facts already represented by Queries._events_view.
# Prefer the committed snapshot for them (including older Runs without trajectory capture).
_MIRRORS = {
    'task.checkout': 'checkout', 'task_tool.started': 'task_tool_started',
    'task_tool.finished': 'task_tool_finished',
    **{f'run.{kind}': kind for kind in (
        'route_refresh', 'logout', 'session_ended', 'run_stop', 'run_resume', 'run_takeover',
        'run_unblock', 'run_cancel', 'clarify_wait', 'clarify_resolved', 'clarify_result', 'human_reply_resumed',
        'await_operation', 'external_operation_started', 'external_operation_finished',
        'external_wake_attempt', 'await_late', 'delivery_write_intent',
        'stalled_alert', 'stalled_alert_cleared',
    )},
}
_DELEGATION = frozenset(('await_operation', 'external_operation_started', 'external_operation_finished',
                         'external_wake_attempt', 'await_late'))
_HOOK_PROJECTIONS = {'pre_tool_call': 'tool.started', 'post_tool_call': 'tool.finished'}
_ID = re.compile(r'[a-f0-9]{32}')


def _text(value):
    return escape(str(value).encode('utf-8', 'backslashreplace').decode('utf-8'))


def _present(value):
    return isinstance(value, str) and bool(value.strip()) and value not in ('unknown', '[REDACTED]')


def _category(kind, source):
    words = kind.removeprefix('run.')
    if kind.startswith('subagent.') or kind == 'child.span' or words in _DELEGATION:
        return 'delegation'
    if kind.startswith(('tool.', 'task_tool.')) or kind in ('task_tool_started', 'task_tool_finished',
                                                          'pre_tool_call', 'post_tool_call'):
        return 'tools'
    if kind.startswith('llm.'):
        return 'model'
    return 'decisions' if source != 'Agent' else 'observations'


@dataclass
class _Row:
    title: str
    source: str
    at: datetime | None
    stage: str | None
    category: str
    session: str | None = None
    turn: str | None = None
    outcome: str | None = None
    error: str | None = None
    summary: str | None = None
    metrics: dict = field(default_factory=dict)
    raw_id: str | None = None
    call_id: str | None = None
    usage_event: dict | None = None
    revised: bool = False

    def matches(self, preset):
        if preset == 'errors':
            return bool(self.error or self.outcome in _PROBLEMS)
        if preset == 'business':
            return self.source != 'Agent'
        return preset == 'all' or preset == self.category

    @property
    def turn_key(self):
        # IDs are scoped to an observed session; never group by time or adjacency.
        return (self.session, self.turn) if _present(self.session) and _present(self.turn) else None


def _snapshot_row(event):
    kind = event['kind']
    agent = kind == 'hook'
    name = (event.get('hook') or kind) if agent else kind
    decision = event.get('decision') or {}
    outcome = event.get('status') or event.get('host_status') or decision.get('status') or decision.get('outcome')
    summary = None
    if kind == 'checkout':
        action, before, after = (decision.get(key) for key in ('action', 'from', 'to'))
        summary = ' · '.join(part for part in (action, f'{before} → {after}' if before and after else None) if part)
        if after is not None:
            outcome = {'S': 'ok', 'F': 'error', 'E': 'error', 'B': 'blocked'}.get(after, outcome)
    elif kind in ('clarify_wait', 'clarify_result', 'run_unblock', 'human_reply_resumed'):
        if (before := decision.get('from')) and (after := decision.get('to')):
            summary = f'{before} → {after}'
    source = 'Agent' if agent else 'Run record'
    title = EVENT_LABELS.get(name) or _LABELS.get(_HOOK_PROJECTIONS.get(name) or name)
    return _Row(
        title or name.replace('_', ' ').capitalize(), source,
        timestamp(event.get('observed_at')), event.get('task_name'), _category(name, source),
        event.get('session_id') or decision.get('session_id'), event.get('turn_id') or decision.get('turn_id'),
        outcome, summary=summary, metrics={
            'Revision': event.get('revision'), 'Tool': decision.get('tool_name') or event.get('tool_name'),
            'Provider': decision.get('provider'),
        }, call_id=event.get('tool_call_id') or decision.get('call_id'),
        revised=kind == 'checkout' and decision.get('action') == 'revise',
    )


def _tool_key(event, *, legacy=False):
    if legacy:
        kind = _HOOK_PROJECTIONS.get(event.get('hook', ''))
    else:
        kind = event['kind'] if event['kind'] in _HOOK_PROJECTIONS.values() else None
    identity = tuple(event.get(key) for key in ('session_id', 'turn_id', 'tool_call_id'))
    return (kind, *identity) if kind and all(map(_present, identity)) else None


def _trajectory_row(event):
    kind = event['kind']
    source = 'Agent' if event['track'] == 'agent' else 'Evolis trajectory'
    title = _LABELS.get(kind) or EVENT_LABELS.get(kind.removeprefix('run.'))
    stage_tag = event.get('task')
    # The storage contract uses name@ref; match only against frozen stage IDs later.
    stage = stage_tag.rsplit('@', 1)[0] if _present(stage_tag) else None
    usage = event.get('usage') or {}
    return _Row(
        title or kind.replace('.', ' ').replace('_', ' ').capitalize(), source,
        timestamp(event.get('observed_at')), stage, _category(kind, source),
        event.get('session_id'), event.get('turn_id'), event.get('outcome'), event.get('error_kind'),
        event.get('summary'), {
            'Tool': event.get('tool'), 'Provider': event.get('provider'), 'Model': event.get('model'),
            'Duration (ms)': event.get('duration_ms'),
            **{key.replace('_', ' ').capitalize(): usage.get(key) for key in TOKEN_FIELDS},
        }, event.get('event_id'),
        # Only normalized model responses contribute to stage usage, never turn/tool projections.
        usage_event=event if (event['track'], kind) == ('agent', 'llm.usage') else None,
        revised=checkout_action(event) == 'revise',
    )


def _stamp(value):
    if value is None:
        return '<span>Time not recorded</span>'
    try:
        local = value.astimezone()
        caption = local.isoformat(sep=' ', timespec='milliseconds')
    except (ValueError, OverflowError, OSError):
        caption = value.isoformat(sep=' ', timespec='milliseconds')
    utc = value.isoformat()
    return f'<time datetime="{utc}" title="{utc} UTC">{caption}</time>'


def _render_row(row, trajectory_path, run_id, *, flat=False, inline=None):
    metrics = {
        'Stage': (row.stage or 'Unassigned') if flat else None,
        'Session': row.session if flat else None, 'Turn': row.turn if flat else None,
        'Outcome': row.outcome, 'Error': row.error, **row.metrics,
    }
    line = ' · '.join(f'{key}: {_text(value)}' for key, value in metrics.items() if value is not None)
    details = f'<p><small>{line}</small></p>' if line else ''
    if row.call_id:
        details += '<details><summary>Call details</summary>' + facts(**{'Call ID': row.call_id}) + '</details>'
    summary = f'<p class="trajectory-summary">{_text(row.summary)}</p>' if row.summary else ''
    raw = ''
    if row.raw_id and _ID.fullmatch(row.raw_id):
        href = trajectory_path + '/' + row.raw_id + '?' + urlencode({'run_id': run_id})
        if inline is None:
            raw = f'<p><a href="{_text(href)}" rel="noreferrer">View stored event and redacted payload</a></p>'
        else:
            raw = inline(row.raw_id)
    return ('<li class="trajectory-row"><div class="event-summary">'
            f'<strong>{_text(row.title)}</strong><span>{row.source}</span>{_stamp(row.at)}</div>'
            f'{summary}{details}{raw}</li>')


def _count_label(count, noun):
    return f'{count} {noun}' + ('s' if count != 1 else '')


def _stage_metrics(items, pricing):
    metrics = [_count_label(len(items), 'event')]
    usage = [row.usage_event for row in items if row.usage_event is not None]
    if usage:
        stats = summarize(usage, outcome_kind='llm.usage', pricing=pricing)
        metrics.append(_count_label(stats['usage_events'], 'model response'))
        for key, value in stats['tokens'].items():
            if value is not None:
                label = key.replace('_', ' ').capitalize()
                reported = stats['token_reporting'][key]
                coverage = f' ({reported}/{len(usage)} reported)' if reported < len(usage) else ''
                metrics.append(f'{label}: {value}{coverage}')
        cost = stats['cost']
        if cost['usd'] is not None:
            amounts = f"USD {cost['usd']}"
            if cost['cny'] is not None:
                amounts += f" / CNY {cost['cny']}"
            coverage = f" ({cost['priced_usage_events']}/{len(usage)} priced)" if cost['unpriced_usage_events'] else ''
            metrics.append(f'Estimated cost: {amounts}{coverage}')
    if revisions := sum(row.revised for row in items):
        metrics.append(_count_label(revisions, 'revision'))
    if errors := sum(row.matches('errors') for row in items):
        metrics.append(_count_label(errors, 'error'))
    times = [row.at for row in items if row.at is not None]
    if len(times) > 1:
        metrics.append(f'observed span {(max(times) - min(times)).total_seconds():.1f} s')
    return ' · '.join(metrics)


def _grouped(rows, stages, run_states, path, render_row, *, pricing):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row.stage].append(row)
    body = []
    for stage in (*stages, None):
        items = grouped.get(stage, [])
        if stage is None and not items:
            continue
        if stage is None:
            heading = 'Run-level / unassigned'
        else:
            target = path + '/tasks/' + quote(stage, safe='')
            heading = f'<a href="{_text(target)}">{_text(stages[stage])}</a>'
            if state := run_states.get(stage):
                heading += f' <small>{_text(state)}</small>'
        turns = defaultdict(list)
        for row in items:
            if row.turn_key is not None:
                turns[row.turn_key].append(row)
        blocks = []
        for row in items:
            if row.turn_key is None:
                blocks.append(render_row(row))
            elif members := turns.pop(row.turn_key, None):
                session, turn = row.turn_key
                blocks.append(f'<li><details open><summary>Turn {_text(turn)} · Session {_text(session)}'
                              f' · {len(members)} recorded events</summary><ol class="timeline">'
                              + ''.join(map(render_row, members)) + '</ol></details></li>')
        content = ('<ol class="timeline">' + ''.join(blocks) + '</ol>' if blocks else
                   '<p>No matching events recorded for this stage.</p>')
        body.append(f'<details class="narrative-stage" open><summary>{heading} · {_stage_metrics(items, pricing)}'
                    f'</summary>{content}</details>')
    return ''.join(body)


def render_run_narrative(run: dict, model: dict, path: str, params: dict, *,
                         profile_root: str | Path, trajectory_path: str, pricing: Pricing | None = None) -> str:
    """Render a complete Run narrative section, including its heading and anchor.

    Pass the paired ``Queries.run_detail`` results and the already-scoped Run
    and Trajectory paths (e.g. ``/p/dev/runs/<id>`` and ``/p/dev/trajectory``).
    ``params`` contains scalar GET values: ``narrative_filter`` and
    ``narrative_order``. Raw record links use the existing trajectory route,
    which verifies blob references on demand. Only indexed metadata is read here.
    """
    run_id = run['run_id']
    records = model['events']
    stages = {node['id']: node['task'].get('title') or node['id'] for node in run['definition']['tasks']}
    unavailable = False
    try:
        events = list(TrajectoryStore(profile_root).metadata_events(run_id=run_id))
    except (OSError, sqlite3.Error, ValueError):
        unavailable, events = True, []

    observed_tools = {key for event in events if event['track'] == 'agent' and (key := _tool_key(event))}
    canonical = {event['kind'] for event in records if event['source'] == 'evolis'}
    rows = [_snapshot_row(event) for event in records
            if event['kind'] != 'hook' or _tool_key(event, legacy=True) not in observed_tools]
    rows.extend(_trajectory_row(event) for event in events
                if not (event['track'] == 'evolis' and _MIRRORS.get(event['kind']) in canonical))
    for row in rows:
        if row.stage not in stages:
            row.stage = None
    # Stable for tied timestamps: committed record order then indexed log order.
    # Undated events remain visible without manufacturing a position in time.
    rows.sort(key=lambda row: (row.at is None, row.at))
    preset = params.get('narrative_filter', 'all')
    order = params.get('narrative_order', 'stage')
    preset = preset if preset in _PRESETS else 'all'
    order = order if order in _ORDERS else 'stage'
    matches = [row for row in rows if row.matches(preset)]
    if order == 'latest':
        matches = [row for row in reversed(matches) if row.at is not None] + [row for row in matches if row.at is None]

    def inline(event_id):
        if params.get('narrative_raw') != event_id:
            target = path + '?' + urlencode({'narrative_filter': preset, 'narrative_order': order,
                                             'narrative_raw': event_id}) + '#narrative-raw-' + event_id
            return f'<p><a href="{_text(target)}">View stored event and redacted payload</a></p>'
        try:
            store = TrajectoryStore(profile_root)
            with closing(store.events(run_id=run_id, event_id=event_id)) as result:
                event = next(result, None)
            if event is None:
                return '<p>Stored event is unavailable.</p>'
            envelope = dict(event)
            if 'payload_ref' in event:
                envelope['verified_payload'] = store.resolve_payload(event)
            content = '<pre>' + _text(json.dumps(envelope, ensure_ascii=False, indent=2)) + '</pre>'
        except (KeyError, TypeError, OSError, ValueError, sqlite3.Error):
            content = '<p>The recorded payload is unavailable or failed verification.</p>'
        return f'<details open id="narrative-raw-{event_id}"><summary>Stored redacted payload</summary>{content}</details>'

    def options(choices, active):
        return ''.join(f'<option value="{key}"{" selected" if key == active else ""}>{label}</option>'
                       for key, label in choices.items())

    body = (f'<section id="{ANCHOR}" tabindex="-1"><h2>Run narrative timeline</h2>'
            '<p>Recorded associations only. Stage metrics reflect the selected events. '
            'Times use the Dashboard host’s local offset; '
            'events without a recorded time sort last.</p>'
            f'<form class="controls" method="get" action="{_text(path)}#{ANCHOR}">'
            f'<label>Events<select name="narrative_filter">{options(_PRESETS, preset)}</select></label>'
            f'<label>Order<select name="narrative_order">{options(_ORDERS, order)}</select></label>'
            '<button type="submit">Apply timeline view</button></form>')
    if unavailable:
        body += '<p>Trajectory records could not be read. Showing available Run records.</p>'
    elif not events:
        body += '<p>No trajectory events recorded for this Run.</p>'
    if not matches:
        body += '<p>No matching events recorded.</p>' if rows else '<p>No narrative events recorded.</p>'
    renderer = inline if params.get('_inline_payload') else None
    if order == 'chronological' and matches:
        body += '<ol class="timeline">' + ''.join(
            _render_row(row, trajectory_path, run_id, flat=True, inline=renderer) for row in matches) + '</ol>'
    elif order in ('stage', 'latest'):
        body += _grouped(matches, stages, run.get('task_states', {}), path,
                         lambda row: _render_row(row, trajectory_path, run_id, inline=renderer), pricing=pricing)
    return body + '</section>'
