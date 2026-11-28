"""Local, read-only timeline over the Profile trajectory store."""

from contextlib import closing
from itertools import islice
import json
import re
from urllib.parse import urlencode

from .dashboard_runs import PAGE_SIZE, link, segment, select, text, time_label, timestamp
from .query import QueryNotFound
from .trajectory import TrajectoryStore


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


def _query(filters, page):
    params = {**filters, **({'page': page} if page > 1 else {})}
    return '?' + urlencode(params) if params else ''


def _utf8(value):
    # JSONL can store lone surrogate code units, unlike a UTF-8 HTML response.
    return str(value).encode('utf-8', 'backslashreplace').decode('utf-8')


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
    body = ('<p>Recorded Agent and Evolis events, oldest first. Only recorded associations are shown.</p>'
            f'<form class="controls" method="get" action="{text(path)}">{controls}'
            '<button type="submit">Filter events</button>' + link(path, 'Clear filters') + '</form>')
    start = (number - 1) * PAGE_SIZE
    with closing(store.events(**filters)) as events:
        rows = list(islice(events, start, start + PAGE_SIZE + 1))
    nav = []
    if number > 1:
        nav.append(link(path + _query(filters, number - 1), 'Previous') if rows
                   else link(path + _query(filters, 1), 'First page'))
    if len(rows) > PAGE_SIZE:
        nav.append(link(path + _query(filters, number + 1), 'Next'))
    if nav:
        body += '<nav class="pager" aria-label="Trajectory pages">' + ''.join(nav) + '</nav>'
    if not rows:
        return body + ('<p>No events on this page.</p>' if number > 1 else
                       '<p>No matching trajectory events.</p>' if filters else '<p>No trajectory events recorded.</p>')
    rows = rows[:PAGE_SIZE]
    return (body + f'<p>Showing events {start + 1}–{start + len(rows)}</p><ol class="timeline">'
            + ''.join(_row(path, event, _query(filters, number)) for event in rows) + '</ol>')


def _json_block(value):
    return '<pre>' + text(_utf8(json.dumps(value, indent=2, ensure_ascii=False))) + '</pre>'


def render_trajectory(root, path, target, params, render_page):
    store = TrajectoryStore(root)
    filters = {key: params[key] for key in ('track', *(key for key, _ in FILTER_FIELDS)) if params.get(key)}
    requested = params.get('page', '')
    number = max(1, int(requested)) if re.fullmatch(r'[0-9]{1,9}', requested) else 1
    if target == PATH:
        return render_page('Trajectory timeline', _timeline(store, path, filters, number), switch_to=PATH)

    event_id = target.removeprefix(PATH + '/')
    if not re.fullmatch(r'[0-9a-f]{32}', event_id):
        raise QueryNotFound('Trajectory event not found')
    with closing(store.events(event_id=event_id)) as events:
        event = next(events, None)
    if event is None:
        raise QueryNotFound('Trajectory event not found')
    body = '<p>' + link(path + _query(filters, number), 'Back to trajectory timeline') + '</p>'
    body += '<p>This is the stored record. Recognized credentials were redacted at capture.</p>'
    body += '<h2>Event envelope</h2>' + _json_block(event)
    if 'payload_ref' in event:
        body += '<h2>Stored payload</h2>'
        try:
            body += _json_block(store.resolve_payload(event))
        except (OSError, ValueError, KeyError, TypeError):
            body += '<p>The referenced payload is unavailable or failed verification.</p>'
    return render_page('Raw trajectory event', body, switch_to=PATH)
