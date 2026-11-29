"""Opt-in, read-only platform design proposal, rendered from local query models."""

from urllib.parse import unquote

from .dashboard import INTEGRATIONS
from .dashboard_runs import link, run_path, segment, task_path, text, timestamp, time_label
from .query import QueryNotFound
from .workflow import WorkflowLoadError, WorkflowNotFoundError

HOME = '/platform-preview'
WORKFLOWS = HOME + '/workflows'
CARDS = WORKFLOWS + '/tasks'


STATE = {'P': ('待认领', 'idle'), 'C': ('等待前序', 'idle'), 'R': ('执行中', 'active'),
         'Q': ('等待委派', 'wait'), 'B': ('等待输入', 'wait'), 'E': ('执行异常', 'fail'),
         'F': ('验收失败', 'fail'), 'S': ('已通过', 'good')}

CSS = """
:root{color-scheme:dark;--bg:#0e1118;--panel:#161b25;--outline:#2b3547;--text:#f0f3f9;--soft:#a9b5c9;--accent:#b7a8ff;--mono:ui-monospace,SFMono-Regular,monospace}
*{box-sizing:border-box}html{scroll-padding-top:1rem}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.55 system-ui,sans-serif}a{color:var(--accent);text-underline-offset:3px}a:hover{color:#e3dbff}:focus-visible{outline:2px solid #cfbdff;outline-offset:4px}p,h1,h2,h3{margin:0}code,time,.mono{font-family:var(--mono);font-size:.86rem;overflow-wrap:anywhere}small,.muted{color:var(--soft)}
.frame{display:grid;grid-template-columns:220px minmax(0,1fr);min-height:100vh}.rail{background:#111520;border-right:1px solid var(--outline);padding:30px 18px}.brand{display:flex;align-items:center;gap:12px;margin:0 8px 42px;font-size:20px;font-weight:760;letter-spacing:-.03em}.mark{height:33px;width:33px;border-radius:10px;display:grid;place-items:center;background:#bbabff;color:#1c1330;font:800 17px var(--mono)}.rail nav{display:grid;gap:5px}.nav-label,.eyebrow{font:700 .72rem/1.4 var(--mono);letter-spacing:.11em;text-transform:uppercase;color:var(--soft)}.nav-label{margin:18px 10px 4px}.rail a{display:block;padding:9px 10px;border-radius:8px;color:var(--soft);text-decoration:none}.rail a:hover,.rail a[aria-current="page"]{background:#231e38;color:#e0d5ff}.main{width:100%;max-width:1450px;margin-inline:auto;padding:24px clamp(16px,3.4vw,52px) 48px;overflow-wrap:anywhere}.top,.section-head,.card-head,.run-head{display:flex;gap:10px 18px;align-items:center;justify-content:space-between;flex-wrap:wrap}.top{margin-bottom:22px}.tag,.status{display:inline-flex;align-items:center;border:1px solid var(--outline);border-radius:999px;padding:3px 10px;font-size:.77rem;font-weight:680}.tag{background:#251e38;border-color:#4c4073;color:#dfd1ff}.hero{position:relative;isolation:isolate;overflow:hidden;padding:30px clamp(16px,4vw,46px);border:1px solid #3d3658;border-radius:16px;background:radial-gradient(ellipse at 94% 10%,#382751 0,transparent 52%),linear-gradient(105deg,#1e1e35,#151a29)}.hero .eyebrow{color:var(--accent)}h1{font-size:clamp(2rem,4vw,3.15rem);line-height:1.12;letter-spacing:-.055em;margin:10px 0}h2{font-size:1.3rem;letter-spacing:-.025em}h3{font-size:1rem}.hero p{max-width:47ch;color:#d2cce2}.actions{display:flex;flex-wrap:wrap;gap:10px;margin-top:20px}.button{display:inline-block;border:1px solid #51466d;border-radius:8px;padding:8px 13px;text-decoration:none;font-weight:700;color:#ebdfff;background:#241f36}.primary,.primary:hover{background:#c0aeff;border-color:#c0aeff;color:#211638}
.metrics{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin:16px 0 26px}.metric,.box,.workflow,.run-row,.empty{background:var(--panel);border:1px solid var(--outline);border-radius:12px;padding:14px 16px}.metric strong{display:block;font-size:1.7rem;font-variant-numeric:tabular-nums;line-height:1.2;margin:4px 0}.columns{display:grid;grid-template-columns:minmax(0,1fr) minmax(270px,.68fr);gap:22px}.section-head{margin-bottom:10px}.stack{display:grid;gap:10px}.workflow summary{cursor:pointer}.workflow summary strong{margin-left:5px}.workflow ol{margin:12px 0 0;padding:10px 0 0 1.3rem;border-top:1px solid var(--outline)}.workflow li+li{margin-top:7px}.workflow summary small{display:block;margin:3px 0 0 20px}.run-row h3>a{color:var(--text)}.run-row p{margin-top:6px}.run-row time{font-size:.75rem;color:var(--soft)}.status.active{color:#b9a8ff;background:#2a2140}.status.wait{color:#f4cc80;background:#382c1a}.status.good{color:#99e1c4;background:#17352e}.status.fail{color:#ffb4b6;background:#3b242d}.status.idle{color:#c1ccdc}.box{margin-top:15px}.box p{margin-top:5px}.checkpoint{margin-top:26px}.empty{color:var(--soft)}
@media(max-width:950px){.frame{grid-template-columns:170px minmax(0,1fr)}.columns{grid-template-columns:minmax(0,1fr)}}@media(max-width:660px){.frame{display:block}.rail{border:0;border-bottom:1px solid var(--outline);padding:10px 16px}.rail nav{display:flex;flex-wrap:wrap;gap:1px 4px}.rail a{padding:6px 7px}.brand{margin:0 0 5px;font-size:17px}.mark{height:26px;width:26px}.nav-label{display:none}.main{padding-top:15px}.metrics{gap:6px}.metric{padding:9px}.metric small{font-size:.72rem}.hero{padding-block:22px}}
.subnav{display:flex;gap:16px;margin:14px 0}.subnav [aria-current]{color:var(--text);font-weight:700}header{margin-bottom:15px}.card dl{margin-top:14px}.card dt{font-weight:700}.card dd{margin:4px 0 10px}.card pre,.workflow pre{white-space:pre-wrap;font:inherit}.secondary{margin-top:18px;font-size:.86rem}.stack .box{margin-top:0}
.rail .brand{margin-bottom:8px}.rail .profile-switch{display:block;margin:0 4px 12px}
"""

PROFILE_CSS = """
.profile-switch{position:relative;display:inline-block;min-width:0;max-width:100%;margin:0 0 .6rem;font: .82rem/1.4 system-ui,sans-serif;overflow-wrap:anywhere}
.profile-switch summary{display:flex;align-items:center;justify-content:space-between;gap:.5rem;min-height:2rem;padding:.3rem .6rem;border:1px solid var(--outline,gray);border-radius:6px;background:var(--panel,Canvas);color:var(--text,CanvasText);list-style:none;cursor:pointer}
.profile-switch summary::-webkit-details-marker{display:none}.profile-switch summary::after{content:'▾';flex:none}.profile-switch[open] summary::after{content:'▴'}
.profile-options{position:absolute;z-index:5;inset:calc(100% + .25rem) 0 auto;min-width:min(11rem,100%);max-height:45vh;overflow:auto;padding:.25rem;margin:0;border:1px solid var(--outline,gray);border-radius:6px;background:var(--panel,Canvas);color:var(--text,CanvasText);box-shadow:0 6px 20px #0004;list-style:none}
.profile-options li{margin:0;padding:0}.profile-options :is(a,span){display:block;padding:.3rem .4rem}.profile-options a{border-radius:4px}.profile-options a:hover,.profile-options a:focus-visible{background:var(--bg,ButtonFace)}.profile-options [aria-current]{font-weight:650}
"""


def _nav(path, label, selected):
    current = ' aria-current="page"' if selected else ''
    return f'<a href="{path}"{current}>{label}</a>'


def _tabs(cards, scope):
    return ('<nav class="subnav" aria-label="工作流目录">' + _nav(scope + WORKFLOWS, '流程列表', not cards)
            + _nav(scope + CARDS, '任务卡', cards) + '</nav>')


def _instruction(label, value):
    return f'<dt>{label}</dt><dd><pre>{text(value)}</pre></dd>' if value else ''


def _workflows(queries, scope):
    rows = []
    for workflow_id in queries.workflow_list()['workflows']:
        try:
            definition = queries.workflow_show(workflow_id)['definition']
        except WorkflowLoadError:
            rows.append(f'<p class="workflow"><strong>{text(workflow_id)}</strong> · 无法读取定义；请在本机检查 YAML。</p>')
            continue
        items = []
        for node in definition['tasks']:
            instructions = _instruction('Prompt', node['prompt']) + _instruction('Hint', node['hint'])
            detail = f'<details><summary>步骤指令</summary><dl>{instructions}</dl></details>' if instructions else ''
            target = scope + CARDS + '/' + segment(node['uses'])
            items.append(f'<li><strong>{text(node["task"]["title"])}</strong> · <code>{text(node["id"])}</code>'
                         f' · {link(target, "任务卡：" + node["uses"])}{detail}</li>')
        workspace = 'Git 工作区' if definition.get('workspace') == 'git' else '无需 Git 工作区'
        rows.append(f'<details class="workflow"><summary><strong>{text(workflow_id)}</strong>'
                    f'<small>{len(items)} 个步骤 · {workspace}</small></summary><ol>{"".join(items)}</ol></details>')
    return _tabs(False, scope) + '<div class="stack">' + (''.join(rows) or '<p class="empty">还没有工作流定义。</p>') + '</div>'


def _runs(queries, scope):
    def creation_key(run):
        created = timestamp(run['created_at'])
        return created is not None, created

    ordered = sorted(queries.run_list()['runs'],
                     key=lambda run: (run.get('control_state', 'active') == 'active', creation_key(run)),
                     reverse=True)
    rows = []
    for run in ordered:
        name = run['current_task']
        run_id = run['run_id']
        control = run.get('control_state', 'active')
        label, tone = STATE.get(run['state'], ('未知状态', 'idle'))
        if control != 'active':
            label = run.get('display_status') or label
            if control in ('paused', 'logged_out', 'session_ended'):
                tone = 'idle'
        task = ('当前步骤：' + link(scope + task_path(run_id, name), name)) if name is not None else '全部步骤通过'
        permission = ' · 当前无执行许可' if run['execution_allowed'] is False and name is not None else ''
        title = run.get('summary') or run['workflow_id']
        rows.append(f'<article class="run-row"><div class="run-head"><h3>{link(scope + run_path(run_id), title)}</h3>'
                    f'<span class="status {tone}">{text(label)}</span></div>'
                    f'<p class="muted">{task}{permission}</p><p class="mono muted">'
                    f'{text(run["workflow_id"])} · {time_label(timestamp(run["created_at"]))} · '
                    f'r{run["revision"]} · {text(run_id[:8])}</p></article>')
    if not rows:
        return ('<div class="box"><h2>还没有运行记录</h2><p class="muted">目前从 Hermes 会话发起运行。</p>'
                f'<p>{link(scope + WORKFLOWS, "查看工作流")}</p></div>')
    return '<div class="stack">' + ''.join(rows) + '</div>'


def _refs(values):
    return '、'.join(f'<code>{text(v)}</code>' for v in values) or '未配置'


def _card_detail(card_id, card):
    rules = []
    for action, spec in card['checkout']:
        requirements = [f'{name}: {kind}' for name, kind in (*spec['metadata'], *spec['evidence'])]
        rules.append(f'<li>{text(action)}：{_refs([*requirements, *spec["methods"]])}</li>')
    return (f'<article class="box card"><h2>{text(card["title"])}</h2><code>{text(card_id)}</code><dl>'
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
        rows.append(f'<article class="box"><h2>{link(target, card["title"])}</h2><small>{text(card_id)}</small></article>')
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


def _page(title, body, *, scope, profiles, current, unified, active='runs', switch_to=HOME):
    demo = ' · 演示数据' if current.startswith('demo-profile') else ''
    mode = '只读' if unified else '只读预览'
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Evolis</title><style>{CSS}{PROFILE_CSS}</style></head>
<body><div class="frame"><aside class="rail"><div class="brand"><span class="mark" aria-hidden="true">E</span>Evolis</div>
{profile_switcher(current, profiles, switch_to)}
<nav aria-label="主导航">{_nav(scope + HOME, '运行', active == 'runs')}{_nav(scope + WORKFLOWS, '工作流', active == 'workflows')}</nav>
<nav aria-label="辅助入口" class="secondary">{link(scope + '/trajectory', '轨迹')}{link(scope + INTEGRATIONS, '集成配置') if unified else ''}<a href="/requests">诊断（服务级）</a><a href="/updates">版本更新</a></nav></aside>
<main class="main"><div class="top">
<span class="tag">{mode}{demo}</span></div><header><h1>{title}</h1></header>{body}</main></div></body></html>'''.encode('utf-8')


def render_preview(queries, path, *, scope='', profiles=(), profile=None):
    def page(title, body, **kwargs):
        return _page(title, body, scope=scope, profiles=profiles, current=profile or queries.root.name,
                     unified=profile is not None, **kwargs)

    if path in (HOME, HOME + '/profiles'):  # The former entry shows the Runs page, not a separate Profiles page.
        runs = _runs(queries, scope)
        if profile is not None:
            runs = f'<p class="section-head">{link(scope + "/runs", "筛选运行记录")}</p>' + runs
        return page('运行', runs)
    if path == WORKFLOWS:
        return page('工作流', _workflows(queries, scope), active='workflows', switch_to=WORKFLOWS)
    if path == CARDS:
        return page('任务卡', _card_index(queries, scope), active='workflows', switch_to=CARDS)
    if path.startswith(CARDS + '/'):
        card_id = unquote(path.removeprefix(CARDS + '/'))
        if card_id not in queries.task_card_list()['task_cards']:
            raise QueryNotFound('Task card not found')
        try:
            card = queries.task_card_show(card_id)['definition']
        except WorkflowNotFoundError as exc:
            raise QueryNotFound('Task card not found') from exc
        except WorkflowLoadError:
            return page('任务卡', _tabs(True, scope) + '<p class="box">无法读取任务卡，请检查本机 YAML。</p>',
                        active='workflows', switch_to=CARDS)
        return page('任务卡', _tabs(True, scope) + _card_detail(card_id, card), active='workflows', switch_to=CARDS)
    raise QueryNotFound('Page not found')
