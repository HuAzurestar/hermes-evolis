"""Opt-in, read-only platform design proposal, rendered from local query models."""

from .dashboard_runs import link, run_path, task_path, text, timestamp, time_label
from .workflow import WorkflowLoadError

STATE = {'P': ('待认领', 'idle'), 'C': ('等待前序', 'idle'), 'R': ('执行中', 'active'),
         'Q': ('等待委派', 'wait'), 'B': ('等待输入', 'wait'), 'E': ('执行异常', 'fail'),
         'F': ('验收失败', 'fail'), 'S': ('已通过', 'good')}

CSS = """
:root{color-scheme:dark;--bg:#0e1118;--panel:#161b25;--outline:#2b3547;--text:#f0f3f9;--soft:#a9b5c9;--accent:#b7a8ff;--mono:ui-monospace,SFMono-Regular,monospace}
*{box-sizing:border-box}html{scroll-padding-top:1rem}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.55 system-ui,sans-serif}a{color:var(--accent);text-underline-offset:3px}a:hover{color:#e3dbff}:focus-visible{outline:2px solid #cfbdff;outline-offset:4px}p,h1,h2,h3{margin:0}code,time,.mono{font-family:var(--mono);font-size:.86rem;overflow-wrap:anywhere}small,.muted{color:var(--soft)}
.frame{display:grid;grid-template-columns:220px minmax(0,1fr);min-height:100vh}.rail{background:#111520;border-right:1px solid var(--outline);padding:30px 18px}.brand{display:flex;align-items:center;gap:12px;margin:0 8px 42px;font-size:20px;font-weight:760;letter-spacing:-.03em}.mark{height:33px;width:33px;border-radius:10px;display:grid;place-items:center;background:#bbabff;color:#1c1330;font:800 17px var(--mono)}.rail nav{display:grid;gap:5px}.nav-label,.eyebrow{font:700 .72rem/1.4 var(--mono);letter-spacing:.11em;text-transform:uppercase;color:var(--soft)}.nav-label{margin:18px 10px 4px}.rail a{display:block;padding:9px 10px;border-radius:8px;color:var(--soft);text-decoration:none}.rail a:hover,.rail a[aria-current="page"]{background:#231e38;color:#e0d5ff}.main{width:100%;max-width:1450px;margin-inline:auto;padding:24px clamp(16px,3.4vw,52px) 48px;overflow-wrap:anywhere}.top,.section-head,.card-head,.run-head{display:flex;gap:10px 18px;align-items:center;justify-content:space-between;flex-wrap:wrap}.top{margin-bottom:22px}.tag,.status{display:inline-flex;align-items:center;border:1px solid var(--outline);border-radius:999px;padding:3px 10px;font-size:.77rem;font-weight:680}.tag{background:#251e38;border-color:#4c4073;color:#dfd1ff}.hero{position:relative;isolation:isolate;overflow:hidden;padding:30px clamp(16px,4vw,46px);border:1px solid #3d3658;border-radius:16px;background:radial-gradient(ellipse at 94% 10%,#382751 0,transparent 52%),linear-gradient(105deg,#1e1e35,#151a29)}.hero .eyebrow{color:var(--accent)}h1{font-size:clamp(2rem,4vw,3.15rem);line-height:1.12;letter-spacing:-.055em;margin:10px 0}h2{font-size:1.3rem;letter-spacing:-.025em}h3{font-size:1rem}.hero p{max-width:47ch;color:#d2cce2}.actions{display:flex;flex-wrap:wrap;gap:10px;margin-top:20px}.button{display:inline-block;border:1px solid #51466d;border-radius:8px;padding:8px 13px;text-decoration:none;font-weight:700;color:#ebdfff;background:#241f36}.primary,.primary:hover{background:#c0aeff;border-color:#c0aeff;color:#211638}
.metrics{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin:16px 0 26px}.metric,.box,.workflow,.run-row,.empty{background:var(--panel);border:1px solid var(--outline);border-radius:12px;padding:14px 16px}.metric strong{display:block;font-size:1.7rem;font-variant-numeric:tabular-nums;line-height:1.2;margin:4px 0}.columns{display:grid;grid-template-columns:minmax(0,1fr) minmax(270px,.68fr);gap:22px}.section-head{margin-bottom:10px}.stack{display:grid;gap:10px}.workflow summary{cursor:pointer}.workflow summary strong{margin-left:5px}.workflow ol{margin:12px 0 0;padding:10px 0 0 1.3rem;border-top:1px solid var(--outline)}.workflow li+li{margin-top:7px}.workflow summary small{display:block;margin:3px 0 0 20px}.run-row h3>a{color:var(--text)}.run-row p{margin-top:6px}.run-row time{font-size:.75rem;color:var(--soft)}.status.active{color:#b9a8ff;background:#2a2140}.status.wait{color:#f4cc80;background:#382c1a}.status.good{color:#99e1c4;background:#17352e}.status.fail{color:#ffb4b6;background:#3b242d}.status.idle{color:#c1ccdc}.box{margin-top:15px}.box p{margin-top:5px}.checkpoint{margin-top:26px}.empty{color:var(--soft)}
@media(max-width:950px){.frame{grid-template-columns:170px minmax(0,1fr)}.columns{grid-template-columns:minmax(0,1fr)}}@media(max-width:660px){.frame{display:block}.rail{border:0;border-bottom:1px solid var(--outline);padding:10px 16px}.rail nav{display:flex;flex-wrap:wrap;gap:1px 4px}.rail a{padding:6px 7px}.brand{margin:0 0 5px;font-size:17px}.mark{height:26px;width:26px}.nav-label{display:none}.main{padding-top:15px}.metrics{gap:6px}.metric{padding:9px}.metric small{font-size:.72rem}.hero{padding-block:22px}}
"""


def _workflows(queries, ids):
    rows = []
    for workflow_id in ids:
        try:
            definition = queries.workflow_show(workflow_id)['definition']
        except WorkflowLoadError:
            rows.append(f'<p class="workflow"><strong>{text(workflow_id)}</strong> · 无法读取定义；请在本机检查 YAML。</p>')
            continue
        nodes = definition['tasks']
        items = ''.join(f'<li>{text(node["task"]["title"])} <small>· <code>{text(node["id"])}</code></small></li>'
                        for node in nodes)
        workspace = 'Git worktree' if definition.get('workspace') == 'git' else '无需 Git 工作区'
        rows.append(f'<details class="workflow"><summary><strong>{text(workflow_id)}</strong>'
                    f'<small>{len(nodes)} 个步骤 · {workspace} · 未检查宿主能力</small></summary><ol>{items}</ol></details>')
    return ''.join(rows) or '<p class="empty">当前 Profile 暂无 Workflow 模板。</p>'


def _recent(runs):
    ordered = sorted(runs, key=lambda run: (timestamp(run['created_at']) is not None,
                                           timestamp(run['created_at'])), reverse=True)
    rows = []
    for run in ordered[:5]:
        name = run['current_task']
        run_id = run['run_id']
        label, tone = STATE.get(run['state'], ('未知状态', 'idle'))
        task = ('当前：' + link(task_path(run_id, name), name)) if name is not None else '无待办步骤'
        permission = ' · 执行未授权' if run['execution_allowed'] is False and name is not None else ''
        rows.append(f'<article class="run-row"><div class="run-head"><h3>{link(run_path(run_id), run["workflow_id"])}</h3>'
                    f'<span class="status {tone}">{label}</span></div>'
                    f'<p class="muted">{task}{permission}</p><p class="mono muted">'
                    f'{time_label(timestamp(run["created_at"]))} · r{run["revision"]} · {text(run_id[:8])}</p></article>')
    return ''.join(rows) or '<p class="empty">当前 Profile 暂无 Run。运行可通过现有 Hermes 会话发起。</p>'


def render_preview(queries):
    ids = queries.workflow_list()['workflows']
    runs = queries.run_list()['runs']
    attention = sum(r['state'] in ('B', 'E', 'F') or
                    (r['state'] != 'S' and r['execution_allowed'] is False) for r in runs)
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>工作流控制台 · Evolis</title><style>{CSS}</style></head>
<body><div class="frame"><aside class="rail"><div class="brand"><span class="mark" aria-hidden="true">E</span>Evolis</div>
<nav aria-label="控制台"><span class="nav-label">工作台</span><a href="/platform-preview" aria-current="page">总览</a>
<a href="#workflows">模板目录</a><a href="#recent">最近运行</a><a href="#scope">方案边界</a>
<span class="nav-label">现有视图</span><a href="/runs">Run 列表</a><a href="/requests">Hook 诊断</a></nav></aside>
<main class="main"><div class="top"><span class="mono muted">Evolis / Profile: {text(queries.root.name)}</span><span class="tag">设计预览 · 只读</span></div>
<header class="hero"><div class="eyebrow">Workflow console</div><h1>工作流控制台</h1>
<p>从模板找到流程，从运行找到卡点，从验收记录追到证据。</p>
<div class="actions"><a class="button primary" href="#workflows">浏览模板</a><a class="button" href="#recent">查看最近运行</a></div></header>
<section class="metrics" aria-label="Profile 统计"><div class="metric"><small>Workflow 模板</small><strong>{len(ids)}</strong><small>当前 Profile</small></div>
<div class="metric"><small>已记录 Run</small><strong>{len(runs)}</strong><small>本地已提交记录</small></div>
<div class="metric"><small>需关注 Run</small><strong>{attention}</strong><small>待输入、异常、失败或未授权</small></div></section>
<div class="columns"><section id="workflows" aria-labelledby="workflow-title"><div class="section-head"><h2 id="workflow-title">模板目录</h2><small>查看线性步骤</small></div>
<div class="stack">{_workflows(queries, ids)}</div><div class="box"><h3>运行从哪里发起？</h3><p class="muted">当前仍由 Hermes 主会话发起；本页不执行、编辑或发布模板。</p></div></section>
<section id="recent" aria-labelledby="recent-title"><div class="section-head"><h2 id="recent-title">最近运行</h2><a href="/runs">查看全部 →</a></div>
<div class="stack">{_recent(runs)}</div></section></div>
<section id="scope" class="box checkpoint"><h2>方案边界</h2><p>第一期：把模板、Run、Task、Checkout 和 Evidence 串在同一个控制台里。</p>
<p class="muted">后续再评估浏览器发起、权限和人工待办。Hook 是诊断记录，不是验收回执；网页不显示或推断主会话在线状态。</p></section>
</main></div></body></html>'''.encode('utf-8')
