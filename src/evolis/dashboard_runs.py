"""Server-rendered views over the same local read models as the offline CLI."""

from codecs import getincrementaldecoder
from html import escape
import json
import re
from urllib.parse import quote, unquote

from .checkout import _file, _url
from .query import Queries, QueryNotFound


UNKNOWN = 'Unknown — not recorded'
PREVIEW_LIMIT = 64 * 1024


def text(value):
    return escape(str(UNKNOWN if value is None else value))


def dump(value):
    return '<pre>' + text(json.dumps(value, ensure_ascii=False, indent=2)) + '</pre>' if value is not None else text(None)


def link(path, label):
    return f'<a href="{escape(path)}" rel="noreferrer">{text(label)}</a>'


def segment(value):
    return quote(value, safe='')


def facts(**items):
    return '<dl>' + ''.join(f'<dt>{text(k.replace("_", " "))}</dt><dd>{text(v)}</dd>' for k, v in items.items()) + '</dl>'


def section(title, content):
    return f'<section><h2>{text(title)}</h2>{content}</section>'


def page(title, content, crumbs=''):
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'

            f'<title>{text(title)} | Evolis</title><style>'
            ':root{color-scheme:light dark}body{font:1rem system-ui;max-width:66rem;margin:2rem auto;padding:0 1rem}'
            'nav,section,article{margin:1rem 0}section,article{border-top:1px solid gray;padding:.65rem 0}'
            'dt{font-weight:650}dd{margin:0 0 .6rem}pre{white-space:pre-wrap}main{overflow-wrap:anywhere}'
            'summary{cursor:pointer}li{margin:.55rem 0}code{overflow-wrap:anywhere}</style></head><body>'
            f'<nav aria-label="Dashboard">{link("/runs", "Runs")} · {link("/requests", "Hook requests")}{crumbs}</nav>'
            f'<main><h1>{text(title)}</h1>{content}</main></body></html>').encode('utf-8')


def run_path(run_id):
    return '/runs/' + segment(run_id)


def task_path(run_id, name):
    return run_path(run_id) + '/tasks/' + segment(name)


def timeline(model):
    entries = []
    for event in model['events']:
        kind = event['kind']
        decision = event.get('decision') or {}
        labels = {'checkout': 'Checkout', 'delivery_accepted': 'Delivery accepted',
                  'delivery_consumed': 'Delivery consumed',
                  'run_stop': 'Run execution stopped', 'run_resume': 'Run execution permitted',
                  'task_tool_started': 'Task tool started', 'task_tool_finished': 'Task tool finished'}
        title = labels.get(kind, event.get('hook', kind))
        entries.append('<li><article>'
                       f'<strong>{text(title)}</strong>' + facts(
                           Source=event['source'], Revision=event['revision'], Task=event.get('task_name'),
                           Time=event.get('observed_at'),
                           **{'Call ID': event.get('tool_call_id') or decision.get('call_id'),
                              'Turn ID': event.get('turn_id') or decision.get('turn_id'),
                              **({'Tool': decision['tool_name']} if 'tool_name' in decision else {}),
                              **({'Tool outcome': decision['status']} if 'status' in decision else {}),
                              **({'Delivery ID': event['delivery_id']} if 'delivery_id' in event else {}),
                              **({'Host interrupt': decision['host_interrupt']}
                                 if 'host_interrupt' in decision else {})}) +
                       f'<details><summary>Recorded fields</summary>{dump(event)}</details></article></li>')
    return ('<ol>' + ''.join(entries) + '</ol>') if entries else '<p>No matching events recorded.</p>'


def milestones(model):
    events = model['events']
    items = [
        ('Delivery accepted', 'delivery_accepted'), ('Delivery consumed', 'delivery_consumed'),
        ('Checkout submitted', 'checkout'),
    ]
    content = {}
    for label, kind in items:
        matches = [e for e in events if e['kind'] == kind and
                   (kind != 'checkout' or (e.get('decision') or {}).get('action') != 'claim')]
        last = matches[-1] if matches else None
        content[label] = (f"{len(matches)} recorded · latest revision {last['revision']}" if last else None)
    return section('Independent records', facts(**content) + '<p>Receipt, consumption and Checkout do not imply one another.</p>')


def _decode_preview(data):
    """Decode whole characters inside the limit; validate any split character."""
    decoder = getincrementaldecoder('utf-8')()
    prefix = decoder.decode(data[:PREVIEW_LIMIT], final=len(data) <= PREVIEW_LIMIT)
    pending, _ = decoder.getstate()
    if pending:
        first = pending[0]
        width = 2 if first < 0xE0 else 3 if first < 0xF0 else 4
        decoder.decode(data[PREVIEW_LIMIT:PREVIEW_LIMIT + width - len(pending)], final=True)
    return prefix


class RunViews:
    def __init__(self, profile_root):
        self.queries = Queries(profile_root)

    def render(self, path):
        if path in ('/', '/runs'):
            rows = []
            for run in self.queries.run_list()['runs']:
                states = list(run['task_states'].values())
                rows.append('<article>' + link(run_path(run['run_id']), run['run_id']) + facts(
                    Workflow=run['workflow_id'], State=run['state'], Revision=run['revision'],
                    Current_Task=run['current_task'], Successful_Tasks=f"{states.count('S')} / {len(states)}") + '</article>')
            return page('Evolis Runs', ''.join(rows) or '<p>No Runs recorded.</p>')
        parts = path.split('/')
        if len(parts) not in (3, 5, 7) or parts[1] != 'runs' or not re.fullmatch(r'[0-9a-f]{32}', parts[2]):
            raise QueryNotFound('Page not found')
        run_id = parts[2]
        if len(parts) >= 5:
            if parts[3] != 'tasks' or not parts[4]:
                raise QueryNotFound('Page not found')
            name = unquote(parts[4], errors='strict')
            if len(parts) == 7:
                if parts[5] not in ('evidence', 'recorded-evidence') or not parts[6]:
                    raise QueryNotFound('Page not found')
                return self.open_evidence(run_id, name, unquote(parts[6], errors='strict'),
                                          recorded=parts[5] == 'recorded-evidence')
            return self.task(run_id, name)
        run, events = self.queries.run_detail(run_id)
        tasks = ''.join(f'<li>{link(task_path(run_id, node["id"]), node["id"])} — '
                        f'{text(run["task_states"][node["id"]])}</li>' for node in run['definition']['tasks'])
        body = facts(Run=run_id, Workflow=run['workflow_id'], State=run['state'], Revision=run['revision'],
                     Current_Task=run['current_task'], Session=run['session_id'],
                     Execution_Allowed=run['execution_allowed'], **{'Base SHA': run['base_sha']})
        body += section('Tasks', f'<ol>{tasks}</ol>') + milestones(events) + section('Run timeline', timeline(events))
        body += f'<details><summary>Frozen Workflow definition</summary>{dump(run["definition"])}</details>'
        return page('Run details', body)

    def task(self, run_id, name):
        task, events = self.queries.task_detail(run_id, name)
        body = facts(Run=run_id, Task=name, State=task['state'], Revision=task['revision'],
                     Summary=task['summary'], Submission_Revision=task['submission_revision'])
        body += section('Metadata', dump(task['metadata'])) + section('Evidence', self.evidence(run_id, name, task['evidence']))
        if record := task['recorded_evidence']:
            body += section('Recorded Evidence', facts(Revision=record['revision']) +
                            self.evidence(run_id, name, record['evidence'], recorded=True))
        checkouts = [item for item in task['decisions'] if item.get('kind') == 'checkout']
        body += section('Checkout decisions', dump(checkouts or None))
        body += milestones(events) + section('Task timeline', timeline(events))
        return page('Task details', body, ' · ' + link(run_path(run_id), 'Run details'))

    def evidence(self, run_id, task, evidence, *, recorded=False):
        if not evidence:
            return '<p>No Evidence recorded.</p>'
        rows = []
        for name, item in evidence.items():
            ref = item['ref']
            try:
                if item['kind'] == 'url':
                    _url(ref)
                    value = link(ref, ref)
                else:
                    root = self.queries.root / 'evolis' / 'evidence' / run_id
                    _file(root, ref)
                    kind = 'recorded-evidence' if recorded else 'evidence'
                    value = link(task_path(run_id, task) + f'/{kind}/' + segment(name), ref)
            except ValueError:
                value = f'<code>{text(ref)}</code> — reference unavailable'
            rows.append(f'<li>{text(name)}: {value}</li>')
        return '<ul>' + ''.join(rows) + '</ul>'

    def open_evidence(self, run_id, task, name, *, recorded=False):
        model = self.queries.task_show(run_id, task)
        refs = (model['recorded_evidence'] or {}).get('evidence') if recorded else model['evidence']
        item = (refs or {}).get(name)
        if not item or item['kind'] != 'file':
            raise QueryNotFound('Evidence not found')
        root = self.queries.root / 'evolis' / 'evidence' / run_id
        try:
            path = _file(root, item['ref'])
            with path.open('rb') as stream:
                data = stream.read(PREVIEW_LIMIT + 3)  # At most three bytes complete a split code point.
        except (OSError, ValueError) as exc:
            raise QueryNotFound('Evidence not available') from exc
        try:
            content = '<pre>' + text(_decode_preview(data)) + '</pre>'
            if len(data) > PREVIEW_LIMIT:
                content += '<p>Preview limited to the first 64 KiB.</p>'
        except UnicodeDecodeError:
            content = '<p>No UTF-8 text preview. Open the reference locally.</p>'
        return page('Evidence: ' + name, f'<p>{text(item["ref"])}</p>' + content,
                    ' · ' + link(task_path(run_id, task), 'Task details'))
