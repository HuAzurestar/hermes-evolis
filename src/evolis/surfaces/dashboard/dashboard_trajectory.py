"""Local, read-only timeline and Insights over the Profile trajectory store."""

from collections import Counter
from contextlib import closing
from decimal import Decimal
from itertools import islice
import json
import re
from urllib.parse import urlencode

from .dashboard_runs import PAGE_SIZE, link, section, segment, select, text, time_label, timestamp
from ...core.query import QueryNotFound
from ...core.trajectory.trajectory import OUTCOMES, TrajectoryStore
from ...core.trajectory.trajectory_rsi import TERMINALS
from ...core.trajectory.trajectory_stats import summarize


PATH = '/trajectory'
TRACK_LABELS = {'agent': 'Agent', 'evolis': 'Evolis'}
FILTER_FIELDS = (('run_id', 'Run ID'), ('trajectory_id', 'Trajectory ID'), ('kind', 'Event kind'))
TAGS = (('workflow', 'Workflow'), ('task', 'Task'), ('tool', 'Tool'), ('skill', 'Skill'),
        ('prompt', 'Prompt'), ('provider', 'Provider'), ('model', 'Model'),
        ('agent_runtime', 'Agent runtime'), ('error_kind', 'Error kind'),
        ('run_id', 'Run ID'), ('session_id', 'Session ID'), ('turn_id', 'Turn ID'),
        ('trajectory_id', 'Trajectory ID'))
USAGE = (('input_tokens', 'Input tokens'), ('output_tokens', 'Output tokens'),
         ('cache_read_tokens', 'Cache read tokens'), ('cache_write_tokens', 'Cache write tokens'),
         ('reasoning_tokens', 'Reasoning tokens'))
INSIGHT_FILTERS = (*FILTER_FIELDS, ('session_id', 'Session ID'), ('workflow', 'Workflow'),
                   ('task', 'Task'), ('tool', 'Tool'), ('error_kind', 'Error kind'))
GROUPS = {'workflow': 'Workflow', 'task': 'Task', 'prompt': 'Prompt version',
          'skill': 'Skill version', 'model': 'Model'}
COMPARE = {'workflow': 'Workflow', 'prompt': 'Prompt', 'skill': 'Skill'}
INSIGHT_KEYS = ('q', 'track', *(key for key, _ in INSIGHT_FILTERS), 'outcome_kind',
                'group_by', 'compare_by', 'version_a', 'version_b')


def _query(filters, page):
    params = {**filters, **({'page': page} if page > 1 else {})}
    return '?' + urlencode(params) if params else ''


def _utf8(value):
    # JSONL can store lone surrogate code units, unlike a UTF-8 HTML response.
    return str(value).encode('utf-8', 'backslashreplace').decode('utf-8')


def _page_number(params):
    requested = params.get('page', '')
    return max(1, int(requested)) if re.fullmatch(r'[0-9]{1,9}', requested) else 1


def _row(path, event, back_query):
    kind = event['kind']
    words = kind.replace('.', ' ').replace('_', ' ').strip() or kind
    title = 'LLM ' + words[4:] if words.startswith('llm ') else words[:1].upper() + words[1:]
    headline = f'<strong>{text(_utf8(title))}</strong>'
    headline += f'<span>{text(TRACK_LABELS[event["track"]])}</span>'
    headline += time_label(timestamp(event['observed_at']))
    if event.get('outcome') is not None:
        headline += f'<span>Outcome: {text(event["outcome"])}</span>'
    if event.get('duration_ms') is not None:
        headline += f'<span>{text(event["duration_ms"])} ms</span>'
    tags = [(label, event[key]) for key, label in TAGS if event.get(key) is not None]
    usage = event.get('usage') or {}
    tags.extend((label, usage[key]) for key, label in USAGE if usage.get(key) is not None)
    caption = ('<p class="trajectory-summary">' + text(_utf8(event['summary'])) + '</p>'
               if event.get('summary') else '')
    tag_line = ' · '.join(f'{text(label)}: {text(_utf8(value))}' for label, value in tags)
    raw = f'{path}/{segment(event["event_id"])}{back_query}'
    return (f'<li class="trajectory-row"><div class="event-summary">{headline}</div>{caption}'
            f'<p><small>{tag_line}</small></p>{link(raw, "View raw detail")}</li>')


def _timeline(store, path, filters, number):
    controls = select('track', 'Track', list(TRACK_LABELS.items()), filters.get('track', ''))
    controls += ''.join(f'<label>{label}<input name="{key}" value="{text(filters.get(key, ""))}"></label>'
                        for key, label in FILTER_FIELDS)
    body = ('<aside role="note"><strong>Deprecated:</strong> The legacy trajectory timeline will be '
            'removed in v0.5. Use ' + link(path, 'Insights') + ' instead.</aside>'
            '<p>Recorded Agent and Evolis events, oldest first. Only recorded associations are shown.</p>'
            f'<form class="controls" method="get" action="{text(path)}">'
            f'<input type="hidden" name="view" value="legacy">{controls}'
            '<button type="submit">Filter events</button>' + link(path + '?view=legacy', 'Clear filters') + '</form>')
    view_filters = {'view': 'legacy', **filters}
    start = (number - 1) * PAGE_SIZE
    with closing(store.events(**filters)) as events:
        rows = list(islice(events, start, start + PAGE_SIZE + 1))
    nav = []
    if number > 1:
        nav.append(link(path + _query(view_filters, number - 1), 'Previous') if rows
                   else link(path + _query(view_filters, 1), 'First page'))
    if len(rows) > PAGE_SIZE:
        nav.append(link(path + _query(view_filters, number + 1), 'Next'))
    if nav:
        body += '<nav class="pager" aria-label="Trajectory pages">' + ''.join(nav) + '</nav>'
    if not rows:
        return body + ('<p>No events on this page.</p>' if number > 1 else
                       '<p>No matching trajectory events.</p>' if filters else '<p>No trajectory events recorded.</p>')
    rows = rows[:PAGE_SIZE]
    return (body + f'<p>Showing events {start + 1}–{start + len(rows)}</p><ol class="timeline">'
            + ''.join(_row(path, event, _query(view_filters, number)) for event in rows) + '</ol>')


def _json_block(value):
    return '<pre>' + text(_utf8(json.dumps(value, indent=2, ensure_ascii=False))) + '</pre>'


def _versions(event, dimension):
    primary = (event.get('fingerprints') or {}).get(dimension) or event.get(dimension)
    values = [primary, *(event.get('active_skills', ()) if dimension == 'skill' else ())]
    # Keep only recorded name@ref identities, not an inferred version for an unversioned name.
    return {value for value in values if value and '[REDACTED]' not in value
            and all(value.rpartition('@'))}


def _group_events(events, dimension):
    if dimension == 'model':
        yield from events
        return
    for event in events:
        values = _versions(event, dimension)
        if not values:
            values = {event.get(dimension)} if dimension in ('workflow', 'task') else {None}
        for version in sorted(values, key=lambda value: value or ''):
            yield {**event, dimension: version}


def _stats_rows(events, outcome_kind):
    return (event for event in events if event['kind'] != outcome_kind or
            event['track'] == TERMINALS[outcome_kind])


def _rate(numerator, denominator):
    return numerator / denominator if denominator else None


def _percent(value):
    return f'{value:.1%}' if value is not None else 'Not reported'


def _metric_values(stats):
    outcomes, count = stats['outcomes'], stats['terminal_events']
    coverage, cost, duration = stats['process_coverage'], stats['cost'], stats['duration_ms']
    return [
        ('Terminal events', count), ('Success rate', _percent(stats['outcome_rates']['ok'])),
        ('Failure rate', _percent(_rate(sum(outcomes[key] for key in ('error', 'denied', 'interrupted')), count))),
        ('Blocked rate', _percent(stats['outcome_rates']['blocked'])),
        ('Rework rate', _percent(_rate(stats['rework_count'], coverage['known_checkout_actions']))),
        ('Rework / known checkout actions', f"{stats['rework_count']} / {coverage['known_checkout_actions']}"),
        ('Cache hit rate', _percent(stats['cache_hit_rate'])), ('Usage events', stats['usage_events']),
        *((label, None if stats['tokens'][key] is None else
           f"{stats['tokens'][key]} ({stats['token_reporting'][key]} reporting)") for key, label in USAGE),
        ('USD ($)', cost['usd']), ('CNY (¥)', cost['cny']),
        ('Priced / unpriced usage events', f"{cost['priced_usage_events']} / {cost['unpriced_usage_events']}"),
        ('P50 (ms)', duration['p50']), ('P95 (ms)', duration['p95']), ('Timed terminal events', duration['count']),
    ]


def _shown(value):
    return 'Not reported' if value is None else _utf8(value)


def _metrics(stats):
    return '<dl>' + ''.join(f'<dt>{text(label)}</dt><dd>{text(_shown(value))}</dd>'
                            for label, value in _metric_values(stats)) + '</dl>'


def _comparison(events, dimension, version_a, version_b, outcome_kind, pricing):
    if not version_a and not version_b:
        return '<p>Choose two recorded versions of the same asset to compare.</p>'
    if (not version_a or not version_b or version_a == version_b or
            not all(version_a.rpartition('@')) or not all(version_b.rpartition('@')) or
            version_a.rpartition('@')[0] != version_b.rpartition('@')[0]):
        return '<p>Select two distinct versions of the same asset.</p>'
    name = version_a.rpartition('@')[0]
    sides = {version_a: [], version_b: []}
    ambiguous = 0
    for event in events:
        recorded = {value for value in _versions(event, dimension) if value.rpartition('@')[0] == name}
        matched = recorded & sides.keys()
        if matched and len(recorded) > 1:
            ambiguous += 1
        elif matched:
            sides[matched.pop()].append(event)

    def side(rows):
        stats = summarize(_stats_rows(rows, outcome_kind), outcome_kind=outcome_kind, pricing=pricing)
        timed = (event['duration_ms'] for event in _stats_rows(rows, outcome_kind)
                 if event['kind'] == outcome_kind and event['outcome'] in OUTCOMES and
                 event['duration_ms'] is not None)
        average = _rate(sum(timed), stats['duration_ms']['count'])
        return stats, average

    a, avg_a = side(sides[version_a])
    b, avg_b = side(sides[version_b])
    out = (f'<p>A: <code>{text(_utf8(version_a))}</code> · {len(sides[version_a])} matching events; '
           f'B: <code>{text(_utf8(version_b))}</code> · {len(sides[version_b])} matching events.</p>')
    if not all(sides.values()):
        out += '<p>At least one version has no unambiguous observations in this selection.</p>'
    if ambiguous:
        noun = 'event' if ambiguous == 1 else 'events'
        out += f'<p>Excluded {ambiguous} {noun} with conflicting versions of this asset.</p>'
    out += ('<p>Only events carrying the recorded version count. Deltas are B − A; '
            'these observational cohorts do not establish causality.</p>')

    def rework(s):
        return _rate(s['rework_count'], s['process_coverage']['known_checkout_actions'])

    def row(label, left, right, display, delta, comparable=True):
        a_text = display(left) if left is not None else 'Not reported'
        b_text = display(right) if right is not None else 'Not reported'
        change = delta(right - left) if comparable and left is not None and right is not None else 'Not reported'
        return f'<dt>{text(label)}</dt><dd>A: {text(a_text)} · B: {text(b_text)} · Δ: {text(change)}</dd>'

    def points(value):
        return f'{value * 100:+.1f} pp'

    out += '<dl>' + row('Success rate', a['outcome_rates']['ok'], b['outcome_rates']['ok'], _percent, points)
    out += row('Rework rate', rework(a), rework(b), _percent, points)
    out += row('Mean duration (ms)', avg_a, avg_b, lambda n: f'{n:.1f}', lambda n: f'{n:+.1f}')
    for key, label in USAGE:
        out += row(label, a['tokens'][key], b['tokens'][key], str, lambda n: f'{n:+d}')
    for key, label in (('usd', 'USD ($)'), ('cny', 'CNY (¥)')):
        left, right = a['cost'][key], b['cost'][key]
        out += row(label, Decimal(left) if left is not None else None, Decimal(right) if right is not None else None,
                   lambda n: format(n, 'f'), lambda n: format(n, '+f'),
                   comparable=not any(s['cost']['unpriced_usage_events'] for s in (a, b)))
    out += '</dl><details><summary>Cohort sample sizes and reporting coverage</summary>'
    return out + '<h3>Version A</h3>' + _metrics(a) + '<h3>Version B</h3>' + _metrics(b) + '</details>'


def render_insights(root, path, params, render_page, *, pricing=None):
    """Render the scoped /trajectory index using the caller's existing page shell.

    ``params`` maps query keys to strings. ``pricing`` is the optional offline
    trajectory_stats.Pricing object. Raw detail remains in render_trajectory.
    """
    state = {key: params[key] for key in INSIGHT_KEYS if params.get(key)}
    filters = {key: state[key] for key in ('track', *(key for key, _ in INSIGHT_FILTERS)) if key in state}
    needle = state.get('q', '').strip().casefold()
    outcome_kind = state.get('outcome_kind', 'turn.finished')
    if outcome_kind not in TERMINALS:
        outcome_kind = 'turn.finished'
        state.pop('outcome_kind', None)
    dimension = state.get('group_by', '')
    if dimension not in GROUPS:
        dimension = ''
        state.pop('group_by', None)
    compare_by = state.get('compare_by', 'workflow')
    if compare_by not in COMPARE:
        compare_by = 'workflow'
        state.pop('compare_by', None)
    rows = [event for event in TrajectoryStore(root).metadata_events(**filters)
            if not needle or any(needle in (event.get(key) or '').casefold() for key in
                                 ('summary', 'track', *(key for key, _ in INSIGHT_FILTERS),
                                  'prompt', 'skill', 'model', 'provider'))]
    version_a, version_b = state.get('version_a', ''), state.get('version_b', '')
    versions = sorted({version for event in rows for version in _versions(event, compare_by)
                       if _utf8(version) == version})
    controls = select('track', 'Track', list(TRACK_LABELS.items()), state.get('track', ''))
    controls += ''.join(f'<label>{label}<input name="{key}" value="{text(state.get(key, ""))}"></label>'
                        for key, label in (('q', 'Search recorded metadata'), *INSIGHT_FILTERS))
    controls += select('outcome_kind', 'Outcome event', [(key, key) for key in TERMINALS], outcome_kind)
    controls += select('group_by', 'Group by', list(GROUPS.items()), dimension)
    controls += select('compare_by', 'Compare asset', list(COMPARE.items()), compare_by)
    for key, label, chosen in (('version_a', 'Version A', version_a), ('version_b', 'Version B', version_b)):
        controls += select(key, label, [(value, _utf8(value)) for value in versions], chosen)
    body = ('<p>Search across all Runs and sessions in this Profile, including events without a Run.</p>'
            f'<form class="controls" method="get" action="{text(path)}">{controls}'
            '<button type="submit">Apply</button>' + link(path, 'Clear filters') + '</form>'
            '<p>Apply a different comparison asset to load its recorded versions.</p>'
            '<nav class="pager" aria-label="Insights sections">' + link('#insights-events', 'Jump to events')
            + link('#insights-versions', 'Jump to version comparison') + '</nav>')

    stats = summarize(_stats_rows(rows, outcome_kind), outcome_kind=outcome_kind, pricing=pricing)
    body += section('Overview', f'<p>Outcomes use only <code>{text(outcome_kind)}</code>. Failure includes '
                    'error, denied and interrupted. Rework is revise divided by known checkout actions. '
                    'Costs cover priced usage only; a missing rate or exchange rate is not zero.</p>' + _metrics(stats))
    if dimension:
        # Identical model labels from different providers need not denote the same model service.
        group_by = ('provider', 'model') if dimension == 'model' else (dimension,)
        grouped = summarize(_group_events(_stats_rows(rows, outcome_kind), dimension),
                            outcome_kind=outcome_kind, group_by=group_by, pricing=pricing)['groups']
        def group_html(group):
            label = ' / '.join(_shown(value) for value in group['dimensions'].values())
            return f'<details><summary>{text(label)}</summary>{_metrics(group)}</details>'

        groups = ''.join(map(group_html, grouped))
        note = ('<p>An event may contribute to multiple recorded skills. The overview counts it only once.</p>'
                if dimension == 'skill' else '')
        body += section(GROUPS[dimension] + ' groups', note + (groups or '<p>No groups with recorded metrics.</p>'))
    errors = Counter(event['error_kind'] for event in rows if event['error_kind'])
    top = sorted(errors.items(), key=lambda item: (-item[1], item[0]))[:10]
    body += section('Top error kinds', '<ol>' + ''.join(f'<li>{text(_utf8(key))}: {count}</li>' for key, count in top)
                    + '</ol>' if top else '<p>No error kinds recorded.</p>')
    body += section('Version A/B comparison', _comparison(rows, compare_by, version_a, version_b, outcome_kind, pricing),
                    anchor='insights-versions')

    number = _page_number(params)
    start = (number - 1) * PAGE_SIZE
    stop = max(0, len(rows) - start)
    page = rows[max(0, stop - PAGE_SIZE):stop][::-1]
    nav = []
    if number > 1:
        nav.append(link(path + _query(state, number - 1 if page else 1), 'Previous' if page else 'First page'))
    if start + PAGE_SIZE < len(rows):
        nav.append(link(path + _query(state, number + 1), 'Next'))
    events = ('<nav class="pager" aria-label="Insights event pages">' + ''.join(nav) + '</nav>') if nav else ''
    if page:
        back_query = _query({**state, 'view': 'insights'}, number)
        events += (f'<p>Showing events {start + 1}–{start + len(page)} of {len(rows)}, newest first.</p>'
                   '<ol class="timeline">' + ''.join(_row(path, event, back_query) for event in page) + '</ol>')
    else:
        events += ('<p>No events on this page.</p>' if number > 1 else '<p>No matching trajectory events.</p>'
                   if filters or needle else '<p>No trajectory events recorded.</p>')
    return render_page('Insights', body + section('Recorded events', events, anchor='insights-events'), switch_to=PATH)


def render_trajectory(root, path, target, params, render_page):
    store = TrajectoryStore(root)
    filters = {key: params[key] for key in ('track', *(key for key, _ in FILTER_FIELDS)) if params.get(key)}
    number = _page_number(params)
    if target == PATH:
        return render_page('Trajectory timeline', _timeline(store, path, filters, number), switch_to=PATH)

    event_id = target.removeprefix(PATH + '/')
    if not re.fullmatch(r'[0-9a-f]{32}', event_id):
        raise QueryNotFound('Trajectory event not found')
    with closing(store.events(event_id=event_id)) as events:
        event = next(events, None)
    if event is None:
        raise QueryNotFound('Trajectory event not found')
    if params.get('view') == 'insights':
        filters = {key: params[key] for key in INSIGHT_KEYS if params.get(key)}
        back_label = 'Back to Insights'
    else:
        filters = {'view': 'legacy', **filters}
        back_label = 'Back to trajectory timeline'
    body = '<p>' + link(path + _query(filters, number), back_label) + '</p>'
    body += '<p>This is the stored record. Recognized credentials were redacted at capture.</p>'
    body += '<h2>Event envelope</h2>' + _json_block(event)
    if 'payload_ref' in event:
        body += '<h2>Stored payload</h2>'
        try:
            body += _json_block(store.resolve_payload(event))
        except (OSError, ValueError, KeyError, TypeError):
            body += '<p>The referenced payload is unavailable or failed verification.</p>'
    return render_page('Raw trajectory event', body, switch_to=PATH)
