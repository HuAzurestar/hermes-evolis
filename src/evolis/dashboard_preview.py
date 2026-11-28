"""Opt-in, read-only platform design proposal, rendered from local query models."""

from urllib.parse import unquote

from .dashboard import INTEGRATIONS
from .dashboard_layout import LAYOUT_CSS
from .dashboard_runs import link, run_path, segment, text, timestamp, time_label
from .query import QueryNotFound
from .workflow import WorkflowLoadError, WorkflowNotFoundError

HOME = '/platform-preview'
WORKFLOWS = HOME + '/workflows'
CARDS = WORKFLOWS + '/tasks'


STATE = {'P': ('待认领', 'idle'), 'C': ('等待前序', 'idle'), 'R': ('执行中', 'active'),
         'Q': ('等待委派', 'wait'), 'B': ('等待输入', 'wait'), 'E': ('执行异常', 'fail'),
         'F': ('验收失败', 'fail'), 'S': ('已通过', 'good')}


PROFILE_CSS = """
.profile-switch{position:relative;display:inline-block;min-width:0;max-width:100%;margin:0 0 .6rem;font: .82rem/1.4 system-ui,sans-serif;overflow-wrap:anywhere}
.profile-switch summary{display:flex;align-items:center;justify-content:space-between;gap:.5rem;min-height:2rem;padding:.3rem .6rem;border:1px solid var(--outline,gray);background:var(--panel,Canvas);color:var(--text,CanvasText);list-style:none;cursor:pointer}
.profile-switch summary::-webkit-details-marker{display:none}.profile-switch summary::after{content:'▾';flex:none}.profile-switch[open] summary::after{content:'▴'}
.profile-options{position:absolute;z-index:5;inset:calc(100% + .25rem) 0 auto;min-width:min(11rem,100%);max-height:45vh;overflow:auto;padding:.25rem;margin:0;border:1px solid var(--outline,gray);background:var(--panel,Canvas);color:var(--text,CanvasText);list-style:none}
.profile-options li{margin:0;padding:0}.profile-options :is(a,span){display:block;padding:.3rem .4rem}.profile-options a:hover,.profile-options a:focus-visible{background:var(--bg,ButtonFace)}.profile-options [aria-current]{font-weight:650}
"""


def _nav(path, label, selected):
    current = ' aria-current="page"' if selected else ''
    return f'<a href="{text(path)}"{current}>{text(label)}</a>'


def _tabs(cards, scope):
    return ('<nav class="subnav" aria-label="工作流目录">' + _nav(scope + WORKFLOWS, '流程列表', not cards)
            + _nav(scope + CARDS, '任务卡', cards) + '</nav>')


def _instruction(label, value):
    return f'<dt>{label}</dt><dd><pre>{text(value)}</pre></dd>' if value else ''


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
    for node in definition['tasks']:
        instructions = _instruction('Prompt', node['prompt']) + _instruction('Hint', node['hint'])
        detail = f'<details><summary>步骤指令</summary><dl>{instructions}</dl></details>' if instructions else ''
        target = scope + CARDS + '/' + segment(node['uses'])
        items.append(f'<li><strong>{text(node["task"]["title"])}</strong> · <code>{text(node["id"])}</code>'
                     f' · {link(target, "任务卡：" + node["uses"])} · 依赖步骤：{_refs(node["rely"], "无")}{detail}</li>')
    workspace = 'Git 工作区' if definition.get('workspace') == 'git' else '无需 Git 工作区'
    return f'<p>已安装 · {len(items)} 个步骤 · {workspace}</p><ol>{"".join(items)}</ol>'


def _workflows(definitions, scope):
    rows = [f'<details class="workflow"><summary>{text(key)}</summary>'
            f'<p>{link(scope + WORKFLOWS + "/" + segment(key), "查看详情")}</p>'
            f'{_workflow_detail(key, definition, scope)}</details>' for key, definition in definitions.items()]
    return _tabs(False, scope) + '<div class="stack">' + (''.join(rows) or '<p class="empty">还没有工作流定义。</p>') + '</div>'


def run_items(queries, scope, selected=None):
    def creation_key(run):
        created = timestamp(run['created_at'])
        return created is not None, created

    ordered = sorted(queries.run_list()['runs'], key=creation_key, reverse=True)
    rows = []
    for run in ordered:
        name = run['current_task']
        run_id = run['run_id']
        label, tone = STATE.get(run['state'], ('未知状态', 'idle'))
        task = ('当前步骤：' + text(name)) if name is not None else '全部步骤通过'
        permission = ' · 当前无执行许可' if run['execution_allowed'] is False and name is not None else ''
        target = scope + run_path(run_id)
        rows.append(f'<article class="run-row"><div class="run-head"><h3>{_nav(target, run["workflow_id"], run_id == selected)}</h3>'
                    f'<span class="status {tone}">{label}</span></div>'
                    f'<p class="muted">{task}{permission}</p><p class="mono muted">'
                    f'{time_label(timestamp(run["created_at"]))} · r{run["revision"]} · {text(run_id[:8])}</p></article>')
    if not rows:
        return ('<div class="box"><h2>还没有运行记录</h2><p class="muted">目前从 Hermes 会话发起运行。</p>'
                f'<p>{link(scope + WORKFLOWS, "查看工作流")}</p></div>')
    return '<div class="stack">' + ''.join(rows) + '</div>'


def _refs(values, empty='未配置'):
    return '、'.join(f'<code>{text(v)}</code>' for v in values) or empty


def _card_detail(card_id, card, workflows, scope):
    rules = []
    for action, spec in card['checkout']:
        requirements = [f'{name}: {kind}' for name, kind in (*spec['metadata'], *spec['evidence'])]
        rules.append(f'<li>{text(action)}：{_refs([*requirements, *spec["methods"]])}</li>')
    refs = [link(scope + WORKFLOWS + '/' + segment(key), key) for key, definition in workflows.items()
            if definition and any(node['uses'] == card_id for node in definition['tasks'])]
    partial = any(definition is None for definition in workflows.values())
    usage = ('<ul>' + ''.join(f'<li>{ref}</li>' for ref in refs) + '</ul>' if refs else
             '<p>未发现引用</p>' if partial else '<p>未被使用</p>')
    if partial:
        usage += '<p>部分 Workflow 无法读取，引用结果可能不完整。</p>'
    return (f'<article class="box card"><h2>{text(card["title"])}</h2><p>已安装 · <code>{text(card_id)}</code></p>'
            f'<section><h2>引用此任务卡的 Workflow</h2>{usage}</section><dl>'
            f'{_instruction("Task Guide", card["guide"])}<dt>工具引用</dt><dd>{_refs(card["tools"])}</dd>'
            f'<dt>验收器</dt><dd>{_refs(card["acceptance"])}</dd><dt>Checkout 规则</dt>'
            f'<dd>{"<ul>" + "".join(rules) + "</ul>" if rules else "未配置"}</dd></dl>'
            '<p class="muted">仅展示声明，未验证工具和验收器在 Hermes 中可用。</p></article>')


def _card_index(queries, scope):
    rows = []
    for card_id in queries.task_card_list()['task_cards']:
        try:
            card = queries.task_card_show(card_id)['definition']
        except WorkflowLoadError:
            rows.append(f'<p class="box"><strong>{text(card_id)}</strong> · 无法读取任务卡，请检查本机 YAML。</p>')
            continue
        target = scope + CARDS + '/' + segment(card_id)
        rows.append(f'<article class="box"><h2>{link(target, card["title"])}</h2><small>{text(card_id)} · 已安装</small></article>')
    return _tabs(True, scope) + '<div class="stack">' + (''.join(rows) or '<p class="empty">还没有任务卡。</p>') + '</div>'


def profile_switcher(current, profiles, target=HOME):
    rows = []
    for name in (current, *sorted(set(profiles) - {current})):
        item = (f'<span aria-current="true">✓ {text(name)}</span>' if name == current
                else link('/p/' + segment(name) + target, name))
        rows.append(f'<li>{item}</li>')
    return (f'<details class="profile-switch"><summary aria-label="切换 Profile，当前 {text(current)}">'
            f'{text(current)}</summary><ul class="profile-options" aria-label="可选 Profiles">'
            + ''.join(rows) + '</ul></details>')


def _asset_items(ids, base, selected=None):
    return '<ul>' + ''.join(f'<li>{_nav(base + "/" + segment(key), key, key == selected)}</li>' for key in ids) + '</ul>' if ids else '<p>无条目</p>'


def platform_page(title, body, *, scope, profiles, current, unified, items, item_title,
                  active='runs', switch_to=HOME, crumbs=''):
    demo = ' · 演示数据' if current.startswith('demo-profile') else ''
    mode = '只读' if unified else '只读预览'
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{text(title)} · Evolis</title><style>{LAYOUT_CSS}{PROFILE_CSS}</style></head>
<body><div class="frame"><aside class="rail"><div class="brand">Evolis</div>
{profile_switcher(current, profiles, switch_to)}
<nav aria-label="主导航">{_nav(scope + HOME, '运行', active == 'runs')}{_nav(scope + WORKFLOWS, '资产', active == 'workflows')}</nav>
<nav aria-label="辅助入口" class="secondary">{link(scope + '/trajectory', '轨迹')}{link(scope + INTEGRATIONS, '集成配置') if unified else ''}<a href="/requests">诊断（服务级）</a><a href="/updates">版本更新</a></nav></aside>
<main class="main"><div class="top">
<span class="tag">{mode}{demo}</span></div><header><h1>{text(title)}</h1>{crumbs}</header>{body}</main>
<aside class="items" aria-labelledby="items-title"><h2 id="items-title">{text(item_title)}</h2>{items}</aside></div></body></html>'''.encode('utf-8')


def render_preview(queries, path, *, scope='', profiles=(), profile=None):
    def page(title, body, **kwargs):
        return platform_page(title, body, scope=scope, profiles=profiles, current=profile or queries.root.name,
                             unified=profile is not None, **kwargs)

    if path in (HOME, HOME + '/profiles'):  # The former entry shows the Runs page, not a separate Profiles page.
        body = '<p>从运行列表选择记录，查看当前步骤、等待原因和 Checkout。</p>'
        if profile is not None:
            body += f'<p>{link(scope + "/runs", "筛选运行记录")}</p>'
        return page('运行', body, items=run_items(queries, scope), item_title='运行列表')
    cards = path == CARDS or path.startswith(CARDS + '/')
    base = CARDS if cards else WORKFLOWS
    if path != base and not path.startswith(base + '/'):
        raise QueryNotFound('Page not found')
    key = None if path == base else unquote(path.removeprefix(base + '/'))
    title = '任务卡' if cards else '工作流'
    ids = queries.task_card_list()['task_cards'] if cards else queries.workflow_list()['workflows']
    if key is not None and key not in ids:
        raise QueryNotFound('Asset not found')
    if key is None:
        body = _card_index(queries, scope) if cards else _workflows(_workflow_index(queries), scope)
    elif cards:
        try:
            card = queries.task_card_show(key)['definition']
        except WorkflowNotFoundError as exc:
            raise QueryNotFound('Task card not found') from exc
        except WorkflowLoadError:
            detail = '<p>无法读取任务卡，请检查本机 YAML。</p>'
        else:
            detail = _card_detail(key, card, _workflow_index(queries), scope)
        body = _tabs(True, scope) + detail
    else:
        body = (_tabs(False, scope) + f'<h2>{text(key)}</h2>'
                + _workflow_detail(key, _workflow_index(queries).get(key), scope))
    return page(title, body, active='workflows', switch_to=base,
                items=_asset_items(ids, scope + base, key), item_title=title + '列表')
