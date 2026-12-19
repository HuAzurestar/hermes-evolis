"""Opt-in, read-only platform design proposal, rendered from local query models."""

from urllib.parse import unquote

from .dashboard import INTEGRATIONS, PROJECTS_PATH
from .dashboard_layout import LAYOUT_CSS, STATE
from .dashboard_runs import (has_run_filter, link, list_controls, matching_runs, order_runs,
                             run_path, segment, stalled_reason, text, timestamp, time_label, with_run_filters)
from evolis.core.query import QueryNotFound, run_is_stalled
from ...core.workflow import WorkflowLoadError

HOME = '/platform-preview'
WORKFLOWS = HOME + '/workflows'
CARDS = WORKFLOWS + '/tasks'



PROFILE_CSS = (
    "\n"
    ".profile-switch{position:relative;display:inline-block;min-width:0;max-width:100%;margin:0 0 .6rem;"
    "font: .82rem/1.4 system-ui,sans-serif;overflow-wrap:anywhere}\n"
    ".profile-switch summary{display:flex;align-items:center;justify-content:space-between;gap:.5rem;"
    "min-height:2rem;padding:.3rem .6rem;border:1px solid var(--outline,gray);background:var(--panel,Canvas);"
    "color:var(--text,CanvasText);list-style:none;cursor:pointer}\n"
    ".profile-switch summary::-webkit-details-marker{display:none}"
    ".profile-switch summary::after{content:'▾';flex:none}"
    ".profile-switch[open] summary::after{content:'▴'}\n"
    ".profile-options{position:absolute;z-index:5;inset:calc(100% + .25rem) 0 auto;min-width:min(11rem,100%);"
    "max-height:45vh;overflow:auto;padding:.25rem;margin:0;border:1px solid var(--outline,gray);"
    "background:var(--panel,Canvas);color:var(--text,CanvasText);list-style:none}\n"
    ".profile-options li{margin:0;padding:0}"
    ".profile-options :is(a,span){display:block;padding:.3rem .4rem}"
    ".profile-options a:hover,.profile-options a:focus-visible{background:var(--bg,ButtonFace)}"
    ".profile-options [aria-current]{font-weight:650}\n"
)


def _nav(path, label, selected):
    current = ' aria-current="page"' if selected else ''
    return f'<a href="{text(path)}"{current}>{text(label)}</a>'


def _instruction(label, value):
    return f'<dt>{label}</dt><dd><div class="guide">{text(value)}</div></dd>' if value else ''


def _workflow_index(queries):
    definitions = {}
    for workflow_id in queries.workflow_list()['workflows']:
        try:
            definitions[workflow_id] = queries.workflow_show(workflow_id)['definition']
        except WorkflowLoadError:
            definitions[workflow_id] = None
    return definitions


def _workflow_detail(workflow_id, definition, scope):
    if definition is None:
        return f'<p>{text(workflow_id)} · 无法读取定义；请检查 YAML 或缺失的任务卡。</p>'
    items = []
    for index, node in enumerate(definition['tasks'], 1):
        instructions = _instruction('Prompt', node['prompt']) + _instruction('Hint', node['hint'])
        detail = f'<details><summary>步骤指令</summary><dl>{instructions}</dl></details>' if instructions else ''
        target = scope + CARDS + '/' + segment(node['uses'])
        items.append(f'<li><div class="step-caption"><strong><span class="step-index mono">{index:02}</span>'
                     f'{text(node["task"]["title"])} · <code>{text(node["id"])}</code></strong>'
                     f'<small>依赖步骤：{_refs(node["rely"], "起点")}</small></div>'
                     f'<div class="step-card">{link(target, "任务卡：" + node["uses"])}</div>{detail}</li>')
    workspace = 'Git 工作区' if definition.get('workspace') == 'git' else '无需 Git 工作区'
    return (f'<p class="page-meta">已安装 · {len(items)} 个步骤 · {workspace}</p>'
            f'<ol class="step-list">{"".join(items)}</ol>')


def status_badge(state):
    label, tone = STATE.get(state, ('未知状态', 'idle'))
    return f'<span class="status {tone}">{text(state)} · {label}</span>'


def run_badge(run):
    if run.get('clarify_status'):
        return f'<span class="status wait">{text(run["clarify_status"])}</span>'
    if run_is_stalled(run) and run.get('control_state') == 'active':
        return f'<span class="status wait">{text(run["display_status"])}</span>'
    if run.get('control_state', 'active') == 'active' or not run.get('display_status'):
        return status_badge(run['state'])
    return f'<span class="status idle">{text(run["display_status"])}</span>'


def recent_runs(queries):
    return order_runs(queries.run_list()['runs'])


def _item(target, selected, label, *, badge='', caption=''):
    current = ' aria-current="page"' if selected else ''
    return (f'<li><a href="{text(target)}"{current}><span class="item-caption"><strong>{text(label)}</strong>'
            f'{badge}</span>{caption}</a></li>')


def run_items(queries, scope, selected=None, *, runs=None, params=None):
    ordered = recent_runs(queries) if runs is None else runs
    rows = []
    for run in ordered:
        name = run['current_task']
        run_id = run['run_id']

        task = ('当前步骤：' + text(name)) if name is not None else '全部步骤通过'
        permission = ' · 当前无执行许可' if run['execution_allowed'] is False and name is not None else ''
        target = with_run_filters(scope + run_path(run_id), params or {})
        caption = (f'<small>{task}{permission}</small><small class="mono">{text(run["workflow_id"])} · '
                   f'{time_label(timestamp(run["created_at"]))} · r{run["revision"]} · {text(run_id[:8])}</small>')
        if reason := stalled_reason(run):
            caption += f'<small>{text(reason)}</small>'
        rows.append(_item(target, run_id == selected, run.get('summary') or run['workflow_id'],
                          badge=run_badge(run), caption=caption))
    if not rows:
        message = '没有匹配的运行记录' if has_run_filter(params or {}) else '还没有运行记录'
        return f'<p class="empty muted">{message}</p>'
    return '<ul class="item-list">' + ''.join(rows) + '</ul>'


def _refs(values, empty='未配置'):
    return '、'.join(f'<code>{text(v)}</code>' for v in values) or empty


def _card_detail(card_id, card, references, partial, scope):
    rules = []
    for action, spec in card['checkout']:
        requirements = [f'{name}: {kind}' for name, kind in (*spec['metadata'], *spec['evidence'])]
        rules.append(f'<li>{text(action)}：{_refs([*requirements, *spec["methods"]])}</li>')
    refs = [link(scope + WORKFLOWS + '/' + segment(key), key) for key in references]
    usage = ('<ul class="reference-list">' + ''.join(f'<li>{ref}</li>' for ref in refs) + '</ul>' if refs else
             '<p>未发现引用</p>' if partial else '<p>未被使用</p>')
    if partial:
        usage += '<p>部分 Workflow 无法读取，引用结果可能不完整。</p>'
    return (f'<article><p class="page-meta">已安装 · <code>{text(card_id)}</code></p>'
            f'<section class="references"><h2>引用此任务卡的 Workflow <span class="item-count">{len(refs)}</span></h2>'
            f'{usage}</section><dl>{_instruction("任务指南", card["guide"])}</dl><dl class="key-values">'
            f'<dt>工具引用</dt><dd>{_refs(card["tools"])}</dd>'
            f'<dt>验收器</dt><dd>{_refs(card["acceptance"])}</dd><dt>Checkout 规则</dt>'
            f'<dd>{"<ul>" + "".join(rules) + "</ul>" if rules else "未配置"}</dd></dl>'
            '<p class="muted">仅展示声明，未验证工具和验收器在 Hermes 中可用。</p></article>')


def _card_index(queries):
    cards = {}
    for card_id in queries.task_card_list()['task_cards']:
        try:
            cards[card_id] = queries.task_card_show(card_id)['definition']
        except WorkflowLoadError:
            cards[card_id] = None
    return cards


def profile_switcher(current, profiles, target=HOME):
    rows = []
    for name in (current, *sorted(set(profiles) - {current})):
        item = (f'<span aria-current="true">✓ {text(name)}</span>' if name == current
                else link('/p/' + segment(name) + target, name))
        rows.append(f'<li>{item}</li>')
    return (f'<details class="profile-switch"><summary aria-label="切换 Profile，当前 {text(current)}">'
            f'{text(current)}</summary><ul class="profile-options" aria-label="可选 Profiles">'
            + ''.join(rows) + '</ul></details>')


def _asset_items(definitions, base, selected, refs=None, partial=False, statuses=None):
    rows = []
    for key, definition in definitions.items():
        if definition is None:
            label, caption = key, '无法读取任务卡' if refs is not None else '无法读取工作流'
        elif refs is not None:
            label = definition['title']
            count = len(refs.get(key, ()))
            summary = f'{count} 项引用' if count or partial else '未被使用'
            caption = f'{key} · {summary}'
        else:
            label, caption = key, f'{len(definition["tasks"])} 个步骤'
        if statuses and key in statuses:
            caption = statuses[key] + (' · ' + caption if definition is not None else '')
        rows.append(_item(base + '/' + segment(key), key == selected, label, caption=f'<small>{text(caption)}</small>'))
    return '<ul class="item-list">' + ''.join(rows) + '</ul>' if rows else '<p class="empty muted">无条目</p>'


def platform_page(title, body, *, scope, profiles, current, unified, items='', item_title='',
                  active='runs', switch_to=HOME, crumbs='', count=0, badge='', list_params=None):
    demo = ' · 演示数据' if current.startswith('demo-profile') else ''
    mode = ('服务级' if active in ('requests', 'updates')
            else 'Profile 设置' if active in ('integrations', 'projects', 'workflow-settings')
            else '只读' if unified else '只读预览')
    service_scope = scope if unified else ''
    aux = _nav(scope + '/trajectory', '轨迹与统计', active == 'trajectory')
    if unified:
        aux += _nav(scope + PROJECTS_PATH, '项目', active == 'projects')
        aux += _nav(scope + INTEGRATIONS, '集成配置', active == 'integrations')
    aux += _nav(service_scope + '/requests', '诊断（服务级）', active == 'requests')
    aux += _nav(service_scope + '/updates', '版本更新', active == 'updates')
    drawer = (f'<details class="drawer-items"><summary>{text(item_title)} · {count}</summary>{items}</details>'
              if items else '')
    sidebar = (f'<aside class="items" aria-labelledby="items-title"><h2 id="items-title">{text(item_title)}'
               f'<span class="item-count">{count}</span></h2>{items}</aside>' if items else '')
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{text(title)} · Evolis</title><style>{LAYOUT_CSS}{PROFILE_CSS}</style></head>
<body><div class="frame{' no-items' if not items else ''}">\
<aside class="rail"><div class="rail-head"><div class="brand">Evolis</div>
{profile_switcher(current, profiles, with_run_filters(switch_to, list_params or {}))}</div>
<nav aria-label="主导航">{_nav(with_run_filters(scope + HOME, list_params or {}), '运行', active == 'runs')}\
<span class="nav-caption">资产</span>\
{_nav(scope + WORKFLOWS, '工作流', active in ('workflows', 'workflow-settings'))}\
{_nav(scope + CARDS, '任务卡', active == 'cards')}</nav>
<nav aria-label="辅助入口" class="secondary">{aux}</nav></aside>
<main class="main">{drawer}
<header class="page-heading"><span class="eyebrow">{text(item_title + ' / ' if item_title else '')}{mode}{demo}</span>
<div class="title-line"><h1>{text(title)}</h1>{badge}</div>{crumbs}</header>{body}</main>
{sidebar}</div></body></html>'''.encode('utf-8')


def render_preview(queries, path, *, scope='', profiles=(), profile=None, params=None, assets=None):
    params = params or {}
    def page(title, body, **kwargs):
        return platform_page(title, body, scope=scope, profiles=profiles, current=profile or queries.root.name,
                             unified=profile is not None, **kwargs)

    if path in (HOME, HOME + '/profiles'):  # The former entry shows the Runs page, not a separate Profiles page.
        available = queries.run_list()['runs']
        runs = order_runs(matching_runs(available, params), params.get('sort', 'active_first'))
        blocked = [run for run in runs if run['state'] in ('B', 'Q') and run.get('control_state', 'active') == 'active']
        label = '匹配的运行' if has_run_filter(params) else '全部运行'
        body = (list_controls(available, params, scope + HOME) +
                f'<section><h2>运行概览</h2><div class="overview"><div><strong>{len(runs)}</strong>{label}</div>'
                f'<div><strong>{len(blocked)}</strong>等待处理</div></div></section>')
        priority = blocked if params.get('sort', 'active_first') == 'active_first' else []
        focus = (priority or runs)[:1]
        if focus:
            run = focus[0]
            target = with_run_filters(scope + run_path(run['run_id']), params)
            body += ('<section><h2>' + ('优先查看' if priority else '最近运行') + '</h2><p>'
                     + link(target, run.get('summary') or run['workflow_id']) + ' · ' + run_badge(run)
                     + f'</p><p class="muted">当前任务：{text(run["current_task"] or "已完成")}</p></section>')
        elif has_run_filter(params):
            body += '<p>没有匹配的运行记录</p>'
        else:
            body += '<p>还没有运行记录；可先浏览已安装的工作流。</p>' + link(scope + WORKFLOWS, '查看工作流')
        if profile is not None:
            body += f'<p>{link(with_run_filters(scope + "/runs", params), "筛选运行记录")}</p>'
        return page('运行', body, items=run_items(queries, scope, runs=runs, params=params),
                    item_title='运行列表', count=len(runs), list_params=params)
    cards = path == CARDS or path.startswith(CARDS + '/')
    base = CARDS if cards else WORKFLOWS
    if path != base and not path.startswith(base + '/'):
        raise QueryNotFound('Page not found')
    key = None if path == base else unquote(path.removeprefix(base + '/'))
    category = '任务卡' if cards else '工作流'
    workflows = _workflow_index(queries)
    definitions = _card_index(queries) if cards else workflows
    statuses, captions = None, {}
    has_local_definitions = bool(definitions)
    if assets is not None:
        from .dashboard_assets import workflow_status, _STATES
        statuses = workflow_status(queries.root, assets[0])
        if statuses is not None:
            definitions = dict(definitions)
            for row in statuses:
                if row['kind'] == ('task' if cards else 'workflow'):
                    definitions.setdefault(row['name'], None)
                    captions[row['name']] = _STATES[row['state']]
    if key is not None and key not in definitions:
        raise QueryNotFound('Asset not found')
    key = key or next((name for name, definition in definitions.items() if definition is not None),
                      next(iter(definitions), None))
    refs = {}
    if cards:
        for name, definition in workflows.items():
            if definition is not None:
                for card_id in dict.fromkeys(node['uses'] for node in definition['tasks']):
                    refs.setdefault(card_id, []).append(name)
    partial = any(definition is None for definition in workflows.values())
    title = key or category
    if key is None:
        body = f'<p>还没有{"任务卡" if cards else "工作流定义"}。</p>'
    elif not cards:
        body = ('<section><h2>只读 Workflow 模板</h2>' + _workflow_detail(key, definitions[key], scope) + '</section>'
                if assets is None or key in workflows
                else '<section><h2>只读 Workflow 模板</h2><p>此 Profile 尚未安装模板。</p></section>')
    elif definitions[key] is None:
        body = '<p>无法读取任务卡，请检查本机 YAML。</p>'
    else:
        title = definitions[key]['title']
        body = _card_detail(key, definitions[key], refs.get(key, ()), partial, scope)
    if assets is not None:
        if not has_local_definitions and key is not None and path == base:
            body = f'<p>还没有{"任务卡" if cards else "工作流定义"}。</p>' + body
        from .dashboard_assets import asset_detail, configuration
        body += asset_detail(queries.root, scope, statuses, key, definitions.get(key), cards)
        if not cards:
            body += configuration(queries.root, scope, key, assets[1])
    return page(title, body, active='cards' if cards else 'workflow-settings' if assets is not None else 'workflows',
                switch_to=base,
                items=_asset_items(definitions, scope + base, key, refs if cards else None, partial, captions),
                item_title=category + '列表', count=len(definitions))
