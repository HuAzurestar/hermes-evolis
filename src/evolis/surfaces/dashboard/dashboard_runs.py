"""Server-rendered views over the same local read models as the offline CLI."""

from codecs import getincrementaldecoder
from datetime import datetime, timezone
from html import escape
import json
from pathlib import Path
import re
import shlex
from urllib.parse import parse_qs, quote, unquote, urlencode

from ...core.checkout import _file, _url
from .dashboard import INTEGRATIONS, PROJECTS_PATH
from ...core.config.profile import valid_name
from ...core.query import Queries, QueryNotFound

UNKNOWN = 'Unknown — not recorded'
PREVIEW_LIMIT, PAGE_SIZE = 64 * 1024, 25
STALL_REASONS = {'heat_approval_not_requested': 'Heat-test merge approval has not been requested.',
                 'ci_not_triggered': 'Release CI did not start. Inspect GitHub Actions and recheck the candidate.',
                 'hermes_host_approval_blocked': 'Hermes tool approval was denied or timed out.',
                 'model_retry_exhausted': 'Automatic model retries exhausted. '
                                          'Use /retry in the controlling Hermes session.',
                 'automation_budget_exhausted': 'Automatic continuation budget exhausted.',
                 'work_budget_exhausted': 'Task budget exhausted. Stop and resume the Run to reset it.'}
EVENT_LABELS = {'checkout': 'Checkout', 'delivery_accepted': 'Delivery accepted',
                'clarify_wait': 'Clarify requested', 'clarify_resolved': 'Clarify form ended',
                'clarify_result': 'Clarify result', 'run_unblock': 'Task unblocked by operator',
                'human_reply_resumed': 'Task resumed by chat reply',
                'delivery_consumed': 'Delivery consumed', 'run_stop': 'Run execution stopped',
                'run_resume': 'Run execution permitted', 'run_cancel': 'Run cancelled',
                'stalled_alert': 'Run stalled', 'stalled_alert_cleared': 'Stalled alert cleared',
                'await_operation': 'Child Await', 'await_late': 'Late Await result',
                'external_operation_started': 'External Await started',
                'external_operation_finished': 'External Await finished',
                'external_wake_attempt': 'External wake attempted', 'delivery_write_intent': 'Delivery write reserved',
                'task_tool_started': 'Task tool started', 'task_tool_finished': 'Task tool finished'}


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


def section(title, content, *, anchor=None):
    target = f' id="{text(anchor)}" tabindex="-1"' if anchor else ""
    return f'<section{target}><h2>{text(title)}</h2>{content}</section>'


def page(title, content, crumbs='', *, scope='', profile=None, profile_picker='', picker_css='', integrations=False,
         list_params=None):
    runs = with_run_filters(scope + '/platform-preview' if scope else '/runs', list_params or {})
    label = f'运行 · {profile}' if scope else 'Runs'
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'

            f'<title>{text(title)} | Evolis</title><style>'
            ':root{color-scheme:light dark}body{font:1rem system-ui;max-width:66rem;margin:2rem auto;padding:0 1rem}'
            'nav,section,article{margin:1rem 0}section,article{border-top:1px solid gray;padding:.65rem 0}'
            'dt{font-weight:650}dd{margin:0 0 .6rem}pre{white-space:pre-wrap}main{overflow-wrap:anywhere}'
            'summary{cursor:pointer}li{margin:.55rem 0}code{overflow-wrap:anywhere}'
            '.controls,.pager,.event-summary{display:flex;flex-wrap:wrap;align-items:center;gap:.35rem .8rem}'
            '.controls{align-items:end}.controls label{display:grid;gap:.2rem;min-width:0;max-width:100%}'
            '.controls :is(input,select,button){box-sizing:border-box;min-width:0;max-width:100%;font:inherit;padding:.35rem}'
            '.timeline{padding:0;list-style:none}.timeline li{border-top:1px solid gray;margin:0}'
            '.timeline summary{padding:.45rem .2rem}.event-summary{display:inline-flex;vertical-align:top;max-width:94%}'
            '.trajectory-row{padding:.65rem 0}.trajectory-row p{margin:.3rem 0}.trajectory-summary{white-space:pre-wrap}'
            '.pager a,.jump{padding:.4rem 0}.run-row{padding:.65rem 0}.run-row p{margin:.25rem 0}'
            f'{picker_css}</style></head><body>{profile_picker}'
            f'<nav aria-label="Dashboard">{link(runs, label)} · {link(scope + "/trajectory", "Trajectory")} · {link("/requests", "Hook requests")} · '
            f'{link("/updates", "版本更新")}'
            + (' · ' + link(scope + '/platform-preview/workflows', '工作流') + ' · '
               + link(scope + PROJECTS_PATH, '项目') + ' · ' + link(scope + INTEGRATIONS, '集成配置')
               if integrations else '') +
            f'{" · " + crumbs if crumbs else ""}</nav>'
            f'<main><h1>{text(title)}</h1>{content}</main></body></html>').encode('utf-8')


def run_path(run_id):
    return '/runs/' + segment(run_id)


def task_path(run_id, name):
    return run_path(run_id) + '/tasks/' + segment(name)


def select(name, label, options, selected, *, include_all=True):
    choices = [('', 'All'), *options] if include_all else list(options)
    if selected and selected not in dict(choices):
        choices.append((selected, selected))
    return (f'<label>{text(label)}<select name="{name}" aria-label="{text(label)}">' + ''.join(
        f'<option value="{text(value)}"{" selected" if value == selected else ""}>{text(caption)}</option>'
        for value, caption in choices) + '</select></label>')


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value)
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def time_label(value, *, date=True):
    if value is None:
        return text(None)
    label = (value.isoformat(sep=' ', timespec='milliseconds').removesuffix('+00:00') + ' UTC'
             if date else value.strftime('%H:%M:%S UTC'))
    iso = value.isoformat()
    return f'<time datetime="{iso}" title="{iso}">{label}</time>'


def event_type(event):
    return 'hook:' + event['hook'] if event['kind'] == 'hook' else event['kind']


def event_row(event):
    kind = event['kind']
    decision = event.get('decision') or {}
    title = EVENT_LABELS.get(kind, event.get('hook', kind))
    state = event.get('status') or event.get('host_status') or decision.get('status')
    if kind == 'checkout':
        state = f"{decision['action']} · {decision['from']} → {decision['to']}"
    elif kind in ('clarify_wait', 'clarify_result', 'run_unblock', 'human_reply_resumed'):
        state = f"{decision['from']} → {decision['to']}"
    elif kind == 'clarify_resolved':
        state = decision['outcome']
    elif kind == 'stalled_alert' and (alert := decision.get('stalled_alert')):
        state = f"{alert['consecutive_idle_turns']} consecutive idle turns"
    at = timestamp(event.get('observed_at'))
    summary = f'<strong>{text(title)}</strong>'
    if event.get('task_name') is not None:
        summary += f'<span>{text(event["task_name"])}</span>'
    if state and state != 'unknown':
        summary += f'<span>{text(state)}</span>'
    if at is not None:
        summary += time_label(at, date=False)
    summary += f'<small>{text(event["source"])} · r{event["revision"]}</small>'
    detail = facts(Source=event['source'], Revision=event['revision'], Task=event.get('task_name'), Time=event.get('observed_at'),
                   **{'Call ID': event.get('tool_call_id') or decision.get('call_id'),
                      'Turn ID': event.get('turn_id') or decision.get('turn_id'),
                      **({'Tool': decision['tool_name']} if 'tool_name' in decision else {}),
                      **({'Tool outcome': decision['status']} if 'status' in decision else {}),
                      **({'Delivery ID': event['delivery_id']} if 'delivery_id' in event else {}),
                      **({'Host interrupt': decision['host_interrupt']} if 'host_interrupt' in decision else {})})
    return (f'<li><details><summary><span class="event-summary">{summary}</span></summary>'
            f'{detail}<details><summary>Recorded fields</summary>{dump(event)}</details></details></li>')


def timeline(model, path, params):
    events = model['events']
    rows = [(event, event_type(event)) for event in events]
    sources = sorted({event['source'] for event in events})
    types = sorted({kind for _, kind in rows})
    tasks = sorted({event['task_name'] for event in events if event.get('task_name') is not None})
    filters = {key: params.get(key, '') for key in ('source', 'type', 'task')}
    if model['task_name'] is not None:
        filters['task'] = ''  # A Task page already scopes its records.
    matches = [event for event, kind in rows if
               (not filters['source'] or event['source'] == filters['source']) and
               (not filters['type'] or kind == filters['type'] or
                (filters['type'] == 'hook' and event['kind'] == 'hook')) and
               (not filters['task'] or event.get('task_name') == filters['task'])]
    type_choices = [(kind, EVENT_LABELS.get(kind, kind.replace('hook:', 'Hook: '))) for kind in types]
    if any(kind.startswith('hook:') for kind in types):
        type_choices.insert(0, ('hook', 'Any Hook'))
    controls = [select('source', 'Source', [(s, s) for s in sources], filters['source']),
                select('type', 'Event type', type_choices, filters['type'])]
    if model['task_name'] is None:
        controls.append(select('task', 'Task', [(t, t) for t in tasks], filters['task']))
    list_params = run_filters(params)
    hidden = ''.join(f'<input type="hidden" name="{key}" value="{text(value)}">' for key, value in list_params.items())
    controls = (f'<form class="controls" method="get" action="{text(path)}#timeline">' + hidden + ''.join(controls) +
                '<button type="submit">Filter events</button>' +
                link(with_run_filters(path, list_params) + '#timeline', 'Clear filters') + '</form>')
    total = len(matches)
    if not total:
        return controls + '<p>No matching events recorded.</p>'
    last_page = (total - 1) // PAGE_SIZE + 1
    requested = params.get('page', '')
    if requested == 'latest':
        current = last_page
    elif re.fullmatch(r'[0-9]{1,9}', requested):
        current = max(1, min(last_page, int(requested)))
    else:
        current = 1
    start = (current - 1) * PAGE_SIZE
    end = min(start + PAGE_SIZE, total)

    def page_link(number, label):
        query = urlencode({**list_params, **{key: value for key, value in filters.items() if value}, 'page': number})
        return link(f'{path}?{query}#timeline', label)

    navigation = []
    if current > 1:
        navigation.append(page_link(current - 1, 'Previous'))
    if current < last_page:
        navigation.append(page_link(current + 1, 'Next'))
        navigation.append(page_link('latest', 'Jump to latest'))
    pager = '<nav class="pager" aria-label="Timeline pages">' + ''.join(navigation) + '</nav>' if navigation else ''
    return (controls + f'<p>Showing {start + 1}–{end} of {total} events · Page {current} of {last_page}</p>' + pager +
            '<ol class="timeline">' + ''.join(event_row(event) for event in matches[start:end]) + '</ol>')


def filter_state(run):
    control = run.get('control_state', 'active')
    return run['state'] if control == 'active' else control


RUN_STATUSES = {'all': 'All', 'active': 'Active', 'completed': 'Completed', 'inactive': 'Inactive'}
RUN_SORTS = {'active_first': 'Active first', 'created_desc': 'Newest created', 'updated_desc': 'Last updated'}
INACTIVE_RUN_STATES = {'paused', 'logged_out', 'session_ended', 'cancelled', 'failed', 'stalled'}


def run_filters(params):
    """Retain only list parameters, not detail actions or timeline filters."""
    filters = {key: params[key].strip() for key in ('q', 'state', 'activity', 'status', 'workflow', 'sort')
               if params.get(key) and params[key].strip()}
    for key, choices in (('status', RUN_STATUSES), ('sort', RUN_SORTS), ('activity', {'active'})):
        if key in filters and filters[key] not in choices:
            del filters[key]
    return filters


def with_run_filters(path, params):
    query = urlencode(run_filters(params))
    return f'{path}?{query}' if query else path


def matching_runs(runs, params):
    query = params.get('q', '').strip().casefold()
    state, activity, status, workflow = map(params.get, ('state', 'activity', 'status', 'workflow'))
    matches = []
    for run in runs:
        control = 'stalled' if run.get('display_status') == 'Stalled' else run.get('control_state', 'active')
        if (activity == 'active' and control != 'active') or (status in ('active', 'completed') and control != status):
            continue
        if status == 'inactive' and control not in INACTIVE_RUN_STATES:
            continue
        if (state and state != filter_state(run)) or (workflow and workflow != run['workflow_id']):
            continue
        if query and (query not in (run['run_id'], run['workflow_id'].casefold())
                      and query not in (run.get('summary') or '').casefold()):
            continue
        matches.append(run)
    return matches


def run_time(run, sort):
    field = 'updated_at' if sort == 'updated_desc' else 'created_at'
    value = run.get(field)
    if field == 'updated_at' and value is None and run.get('revision') == 0:
        value = run.get('created_at')  # Creation is the only commit of a legacy revision-zero Run.
    return timestamp(value)


def order_runs(runs, sort='active_first'):
    def key(run):
        at = run_time(run, sort)
        active = run.get('control_state', 'active') == 'active' and run.get('display_status') != 'Stalled'
        return sort == 'active_first' and active, at is not None, at

    return sorted(sorted(runs, key=lambda run: run['run_id']), key=key, reverse=True)


def list_controls(runs, params, listing):
    from .dashboard_layout import STATE
    # The State filter still selects a Task/lifecycle state, not a diagnostic overlay.
    states = sorted({(state, STATE[state][0] if state in STATE else run.get('display_status', state))
                     for run in runs if (state := filter_state(run))})
    workflows = sorted({run['workflow_id'] for run in runs})
    query = params.get('q', '')
    return (f'<form class="controls" method="get" action="{text(listing)}">'
            f'<label>Summary, Workflow or Run ID<input name="q" type="search" value="{text(query)}"></label>' +
            select('status', 'Status', RUN_STATUSES.items(), params.get('status', 'all'), include_all=False) +
            select('workflow', 'Workflow', [(name, name) for name in workflows], params.get('workflow', '')) +
            select('sort', 'Sort', RUN_SORTS.items(), params.get('sort', 'active_first'), include_all=False) +
            select('state', 'State', states, params.get('state', '')) +
            select('activity', 'Activity', [('active', 'Active Runs')], params.get('activity', '')) +
            '<button type="submit">Find Runs</button>' + link(listing, 'Clear search') + '</form>')


def has_run_filter(params):
    return any(params.get(key) for key in ('q', 'state', 'activity', 'workflow')) or params.get('status', 'all') != 'all'


def run_listing(runs, params, *, platform_preview=False, scope='', render_page=None):
    listing = scope + '/runs'
    sort = params.get('sort', 'active_first')
    ordered = order_runs(matching_runs(runs, params), sort)
    rows = []
    time_heading = 'Updated' if sort == 'updated_desc' else 'Created'
    for run in ordered:
        run_id = run['run_id']
        values = list(run['task_states'].values())
        title = run.get('summary') or run['workflow_id']
        badge = f'<mark>{text(run["clarify_status"])}</mark>' if run.get('clarify_status') else ''
        reason = stalled_reason(run)
        target = with_run_filters(scope + run_path(run_id), params)
        rows.append(f'<article class="run-row"><h2>{link(target, title)}</h2>'
                    f'<p>State: {text(run.get("display_status", run["state"]))} {badge}</p>'
                    + (f'<p>{text(reason)}</p>' if reason else '') +
                    f'<p>{time_heading}: {time_label(run_time(run, sort))}</p>'
                    f'<p>Workflow: {text(run["workflow_id"])} · {text(run_id[:8])}</p>'
                    f'<p>Revision: {run["revision"]} · Current task: {text(run["current_task"])} · '
                    f'Successful tasks: {values.count("S")} / {len(values)}</p></article>')
    empty = '<p>No matching Runs.</p>' if has_run_filter(params) else '<p>No Runs recorded.</p>'
    preview = (' · ' + link(with_run_filters('/platform-preview', params), '平台设计预览')) if platform_preview else ''
    body = list_controls(runs, params, listing) + (''.join(rows) or empty)
    if render_page is None:
        return page('Evolis Runs', body, preview, list_params=params)
    return render_page('Evolis Runs', body, preview, listed_runs=ordered, list_params=params)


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


def run_diagnostics(run, scope, params, *, ready_reason=None):
    from .dashboard_layout import STATE

    task = run['current_task']
    state = run['state']
    current = (link(with_run_filters(scope + task_path(run['run_id'], task), params), task)
               if task is not None else '全部步骤通过')
    decisions = list(reversed(run['decisions']))
    latest = next((row for row in decisions if row['kind'] == 'checkout'), None)
    if latest is None:
        checkout = '尚未记录 Checkout'
    else:
        outcome = ' · 未通过校验' if latest.get('missing') or latest.get('error') else ''
        checkout = (f"{latest['task_name']} · {latest['action']} · {latest['from']} → {latest['to']}"
                    f" · r{latest['revision']}{outcome}")
    if state == 'R' and ready_reason:
        reason = '等待人工处理 Ready：' + ready_reason
    elif state == 'B':
        wait = next((row for row in decisions if row.get('task_name') == task and row.get('to') == 'B'
                     and row['kind'] in ('checkout', 'clarify_wait')), {})
        reason = (wait.get('external_question') or (wait.get('metadata') or {}).get('reason')
                  or ('等待人工填写确认表单' if wait.get('kind') == 'clarify_wait' else '等待人工输入；未记录具体原因'))
    elif state == 'Q':
        wait = next((row for row in decisions if row.get('task_name') == task
                     and row['kind'] in ('external_operation_started', 'await_operation')), {})
        reason = ('等待 Multica 独立评审' if wait.get('provider') == 'multica-review' else
                  '等待委派任务返回' if wait.get('kind') == 'await_operation' else '等待外部操作；未记录具体原因')
        if wait.get('provider') == 'multica-review':
            target = wait.get('target') or {}
            if type(target.get('pr_number')) is int and isinstance(target.get('head_sha'), str):
                reason += f" · PR #{target['pr_number']} · {target['head_sha']}"
    elif run.get('stalled_alert') or run.get('wait_cause'):
        reason = stalled_reason(run) or 'Automatic continuation stopped making progress.'
    else:
        reason = '当前没有等待或阻塞'
    if run['execution_allowed'] is False and task is not None:
        reason = '运行无执行许可。' + (reason if state in ('B', 'Q') else '')
    tone = 'wait' if run.get('stalled_alert') or run.get('wait_cause') else STATE.get(state, ('未知状态', 'idle'))[1]
    return (f'<section class="run-summary {tone}" aria-labelledby="run-summary-title">'
            '<h2 id="run-summary-title">运行摘要</h2><dl>'
            f'<div><dt>当前任务</dt><dd>{current}</dd></div>'
            f'<div><dt>最近 Checkout</dt><dd>{text(checkout)}</dd></div>'
            f'<div class="reason"><dt>等待 / 阻塞原因</dt><dd>{text(reason)}</dd></div></dl></section>')


def stalled_reason(run):
    reason = run.get('wait_cause') or (run.get('stalled_alert') or {}).get('reason')
    return STALL_REASONS.get(reason) if isinstance(reason, str) else None

def stalled_notice(run, scope, profile, params):
    if not (alert := run.get('stalled_alert')):
        return ''
    task = alert['task_name']
    target = link(with_run_filters(scope + task_path(run['run_id'], task), params), task)
    reason = stalled_reason(run)
    if reason == STALL_REASONS['heat_approval_not_requested']:
        guidance = ('If you want to proceed toward the heat-test merge, ask the controlling Hermes TUI session '
                    'to open the required approval form. Review and submit the decision yourself; '
                    'resuming the session does not approve the merge.')
    else:
        guidance = '' if alert.get('reason') == 'work_budget_exhausted' else ('In the controlling Hermes TUI session, '
                    'send a message to continue or give a specific next step, or stop the Run to pause execution.')
    recovery = ''
    if (session := run.get('session_id')) and alert.get('reason') != 'work_budget_exhausted':
        command = shlex.join(['hermes', '--profile', profile, 'chat', '--resume', session])
        recovery = f'<p>To reopen the controlling session: <code>{text(command)}</code></p>'
    return ('<section class="run-summary wait" aria-labelledby="stalled-title">'
            '<h2 id="stalled-title">Run stalled</h2>'
            f'<p>{target} · ' + (f'{text(turns)} consecutive idle turns · '
                                if (turns := alert.get('consecutive_idle_turns')) else '') +
            f'{time_label(timestamp(alert["timestamp"]))}</p>'
            f'<p>{text(reason or "Automatic continuation stopped making progress.")} {text(guidance)}</p>'
            f'{recovery}'
            '</section>')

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


class ProfileViews:
    """Resolve each page in one Profile, without a mutable server-wide selection."""

    def __init__(self, data_root, initial_profile):
        self.data_root = Path(data_root).resolve()
        self.initial_profile = initial_profile

    def resolve(self, path):
        from ...core.config.profile import dashboard_profiles

        profiles = dashboard_profiles(self.data_root)
        if path.startswith('/p/'):
            name, sep, tail = path[3:].partition('/')
            if not sep or not tail or name not in profiles:
                raise QueryNotFound('Profile or page not found')
            path = '/' + tail
        else:
            name = self.initial_profile if self.initial_profile in profiles else 'default'
        scoped = RunViews(profiles[name], platform_preview=True, scope='/p/' + name, profile=name)
        scoped.preview_profiles = profiles
        return scoped, path

    def render(self, path, query='', *, action_token=None, feedback_token=None, pricing=None, allow_trajectory=True,
               assets=None):
        from .dashboard_preview import HOME

        if not path.startswith('/p/'):
            action_token = None  # Only canonical scoped pages expose POST controls.
        scoped, path = self.resolve(path)
        return scoped.render(HOME if path == '/' else path, query, action_token=action_token,
                             feedback_token=feedback_token, pricing=pricing, allow_trajectory=allow_trajectory,
                             assets=assets)


class RunViews:
    def __init__(self, profile_root, *, platform_preview=False, preview_roots=(), scope='', profile=None):
        self.queries = Queries(profile_root)
        self.platform_preview = platform_preview
        self.scope = scope
        self.profile = profile
        self.preview_profiles = {}
        if platform_preview and not scope:
            home = self.queries.root
            if valid_name(home.name):
                self.preview_profiles[home.name] = home
            for entry in preview_roots:
                root = Path(entry).expanduser().resolve()
                if not root.is_dir() or not valid_name(root.name) or root.name in self.preview_profiles:
                    raise ValueError('Preview Profiles must be existing directories with unique valid names')
                self.preview_profiles[root.name] = root

    @property
    def integrations_enabled(self):
        # Explicit platform previews (including hand-picked roots) remain read-only.
        return self.profile is not None or not self.platform_preview

    def _page(self, title, body, crumbs='', *, switch_to=None, listed_runs=None, list_params=None, selected=None, badge=''):
        current = self.profile or self.queries.root.name
        list_params = list_params or {}
        if self.platform_preview:
            if listed_runs is not None or selected is not None:
                from .dashboard_preview import HOME, platform_page, run_items
                runs = listed_runs
                if runs is None:
                    runs = order_runs(matching_runs(self.queries.run_list()['runs'], list_params),
                                      list_params.get('sort', 'active_first'))
                return platform_page(title, body, scope=self.scope, profiles=self.preview_profiles,
                                     current=current, unified=self.integrations_enabled, switch_to=switch_to or HOME,
                                     items=run_items(self.queries, self.scope, selected, runs=runs, params=list_params),
                                     item_title='运行列表', crumbs=crumbs, count=len(runs), badge=badge,
                                     list_params=list_params)
            from .dashboard_preview import HOME, platform_page
            return platform_page(title, body, scope=self.scope, profiles=self.preview_profiles, current=current,
                                 unified=self.integrations_enabled, switch_to=switch_to or HOME, crumbs=crumbs,
                                 active=(switch_to or '/runs').strip('/'))
        return page(title, body, crumbs, integrations=self.integrations_enabled, list_params=list_params)

    def render(self, path, query='', *, action_token=None, feedback_token=None, pricing=None, allow_trajectory=True,
               assets=None):
        if self.platform_preview and not self.scope and path.startswith('/p/'):
            name, _, tail = path[3:].partition('/')
            root = self.preview_profiles.get(name)
            if root is None or not root.is_dir() or root.resolve() != root or not tail:
                raise QueryNotFound('Preview Profile not found')
            scoped = RunViews(root, platform_preview=True, scope='/p/' + name)
            scoped.preview_profiles = self.preview_profiles
            return scoped.render('/' + tail, query, pricing=pricing)
        params = {key: values[-1] for key, values in parse_qs(query, keep_blank_values=True).items()}
        if path == '/trajectory' and params.get('view') != 'legacy':
            from .dashboard_trajectory import render_insights
            return render_insights(self.queries.root, self.scope + '/trajectory', params, self._page, pricing=pricing)
        if path == '/trajectory' or path.startswith('/trajectory/'):
            from .dashboard_trajectory import render_trajectory
            return render_trajectory(self.queries.root, self.scope + '/trajectory', path, params, self._page)
        if ((self.platform_preview and path.startswith('/platform-preview')) or
                (assets is not None and path.startswith('/platform-preview/workflows'))):
            from .dashboard_preview import render_preview
            return render_preview(self.queries, path, scope=self.scope, profiles=self.preview_profiles,
                                  profile=self.profile, params=run_filters(params),
                                  assets=assets if self.integrations_enabled else None)
        if path in ('/', '/runs'):
            if self.profile is not None:
                return run_listing(self.queries.run_list()['runs'], run_filters(params), scope=self.scope,
                                   render_page=lambda *args, **kwargs: self._page(*args, switch_to='/runs', **kwargs))
            if self.scope:
                raise QueryNotFound('Use the scoped preview homepage')
            return run_listing(self.queries.run_list()['runs'], run_filters(params), platform_preview=self.platform_preview,
                               render_page=self._page if not self.platform_preview else None)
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
            return self.task(run_id, name, params, feedback_token=feedback_token)
        from .dashboard_cancel import cancel_form
        from .dashboard_clarify import clarify_form
        from .dashboard_narrative import ANCHOR, render_run_narrative
        from .dashboard_ready import ready_form
        from .dashboard_wake import wake_panel
        from ...workflows.development.landing import ready_blocker

        profile = self.profile or (self.queries.root.name if self.queries.root.parent.name == 'profiles' else 'default')

        def run_controls(snapshot):
            wake = wake_panel(self.queries.store, snapshot, profile, action_token)
            actions = ''
            if action_token and self.profile is not None:
                actions = (ready_form(snapshot, action_token) + clarify_form(snapshot, action_token)
                           + cancel_form(snapshot, action_token))
            return actions + wake, (ready_blocker(snapshot) or {}).get('ready_blocker')

        run, events, (controls, ready_reason) = self.queries.run_detail_with(run_id, run_controls)
        from .dashboard_preview import run_badge, status_badge

        tasks = []
        for index, node in enumerate(run['definition']['tasks'], 1):
            key = node['id']
            focus = ' class="current-step"' if key == run['current_task'] else ''
            target = link(with_run_filters(self.scope + task_path(run_id, key), params), node['task']['title'])
            tasks.append(f'<li{focus}><div class="step-caption"><span><span class="step-index mono">{index:02}</span>'
                         f'{target} · <code>{text(key)}</code></span>'
                         + (run_badge(run) if focus and 'stalled_alert' in run
                            else status_badge(run['task_states'][key])) + '</div></li>')

        permission = ('永久停止执行' if run['control_state'] == 'cancelled' else
                      {True: '允许运行', False: '暂停运行'}.get(run['execution_allowed'], '未记录执行许可'))
        body = (f'<p class="page-meta"><code>{text(run_id[:8])}</code><code>r{run["revision"]}</code>'
                f'<code>base {text((run["base_sha"] or "—")[:7])}</code>{permission}</p>')
        body = (stalled_notice(run, self.scope, profile, params) + controls + body
                + run_diagnostics(run, self.scope, params, ready_reason=ready_reason))
        body += section('步骤进度', f'<ol class="step-list">{"".join(tasks)}</ol>')
        legacy_timeline = (not allow_trajectory or params.get('view') == 'legacy'
                           or bool({'source', 'type', 'task', 'page'} & params.keys()))
        anchor = 'timeline' if legacy_timeline else ANCHOR
        body += '<p>' + link('#' + anchor, '跳转到时间线') + '</p>'
        body += ('<details><summary>运行元数据</summary>'
                 + facts(Run=run_id, Workflow=run['workflow_id'], State=run.get('display_status', run['state']),
                         Revision=run['revision'],
                         Session=run['session_id'], **{'Base SHA': run['base_sha']}) + '</details>')
        body += milestones(events)
        if legacy_timeline:
            body += section('Run timeline', timeline(events, self.scope + run_path(run_id), params), anchor='timeline')
        else:
            body += render_run_narrative(run, events, self.scope + run_path(run_id), {**params, '_inline_payload': True},
                                         profile_root=self.queries.root, trajectory_path=self.scope + '/trajectory',
                                         pricing=pricing)
        body += self._rsi(run_id, feedback_token)
        body += f'<details><summary>Frozen Workflow definition</summary>{dump(run["definition"])}</details>'
        return self._page(run.get('summary') or run['workflow_id'], body, self._back_to_runs(params), selected=run_id,
                          badge=run_badge(run), list_params=run_filters(params))

    def _back_to_runs(self, params):
        listing = '/platform-preview' if self.platform_preview and self.profile is None else '/runs'
        return '<p class="page-meta">' + link(with_run_filters(self.scope + listing, params), 'Back to Runs') + '</p>'

    def _rsi(self, run_id, token, task=None):
        if not token or not self.integrations_enabled:
            return ''
        from .dashboard_rsi import render_bad_case_links, render_feedback
        path = self.scope + (run_path(run_id) if task is None else task_path(run_id, task))
        return (render_feedback(self.queries.root, run_id, action=path + '/rsi/feedback', token=token, task=task)
                + render_bad_case_links(path + '/rsi/benchmark'))

    def task(self, run_id, name, params, *, feedback_token=None):
        task, events = self.queries.task_detail(run_id, name)
        body = '<p>' + link('#timeline', 'Jump to timeline') + '</p>'
        body += facts(Run=run_id, Task=name, State=task['state'], Revision=task['revision'],
                     Summary=task['summary'], Submission_Revision=task['submission_revision'])
        body += section('Metadata', dump(task['metadata'])) + section('Evidence', self.evidence(run_id, name, task['evidence']))
        if record := task['recorded_evidence']:
            body += section('Recorded Evidence', facts(Revision=record['revision']) +
                            self.evidence(run_id, name, record['evidence'], recorded=True))
        checkouts = [item for item in task['decisions'] if item.get('kind') == 'checkout']
        body += section('Checkout decisions', dump(checkouts or None))
        body += milestones(events)
        body += section('Task timeline', timeline(events, self.scope + task_path(run_id, name), params), anchor='timeline')
        body += self._rsi(run_id, feedback_token, task=name)
        target = with_run_filters(self.scope + run_path(run_id), params)
        crumb = self._back_to_runs(params) + '<p class="page-meta">' + link(target, '运行 / ' + run_id[:8]) + '</p>'
        return self._page('任务详情 · ' + name, body, crumb, selected=run_id, list_params=run_filters(params))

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
                    value = link(self.scope + task_path(run_id, task) + f'/{kind}/' + segment(name), ref)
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
        return self._page('Evidence: ' + name, f'<p>{text(item["ref"])}</p>' + content,
                          link(self.scope + task_path(run_id, task), 'Task details'), selected=run_id)
