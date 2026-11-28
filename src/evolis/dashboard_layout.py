"""Shared platform shell styles for Run and asset views."""

LAYOUT_CSS = """
:root{color-scheme:dark;--bg:#101319;--panel:#151920;--outline:#38414f;--text:#f0f3f9;--soft:#a9b5c9;--accent:#c6b7ff;--mono:ui-monospace,SFMono-Regular,monospace}
*,*::before,*::after{box-sizing:border-box;border-radius:0}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,sans-serif}
a{color:var(--accent);text-underline-offset:.18em}:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
code,time,.mono{font-family:var(--mono);font-size:.85rem;overflow-wrap:anywhere}
.frame{display:grid;grid-template-columns:minmax(10rem,13rem) minmax(0,1fr) minmax(12rem,19rem);min-height:100vh}
.rail,.items{background:var(--panel);padding:1rem;min-width:0;overflow-wrap:anywhere}
.rail{border-right:1px solid var(--outline)}.items{border-left:1px solid var(--outline)}
.brand{font-size:1.15rem;font-weight:750;margin:0 0 .65rem}.main{padding:1rem clamp(1rem,3vw,2.5rem) 3rem;min-width:0;overflow-wrap:anywhere}
.rail nav{display:grid;gap:.25rem;margin:.75rem 0}.rail a,.items a{display:block;padding:.35rem .5rem;text-decoration:none}
.rail a:hover,.items a:hover,[aria-current=page]{background:#282638;color:var(--text)}
h1{font-size:1.75rem;line-height:1.2;margin:.25rem 0 .65rem}h2{font-size:1.1rem}h3{font-size:1rem;margin:0}
.items h2{margin:0 0 .5rem}.items ul{list-style:none;padding:0;margin:0}.items li{border-top:1px solid var(--outline)}
small,.muted,.tag{color:var(--soft)}.tag,.status{font-size:.8rem;display:inline-block}.status.wait,.status.fail{color:#ffcb87}
.run-head{display:flex;justify-content:space-between;flex-wrap:wrap;align-items:center;gap:.2rem}
.subnav{display:flex;gap:.8rem;margin:.65rem 0}.subnav a{padding:.25rem .4rem}
.stack>*,main section,.timeline li{border-top:1px solid var(--outline);padding:.65rem 0}
summary{cursor:pointer}pre{white-space:pre-wrap}dd{margin:0 0 .45rem}dt{font-weight:650}
.run-summary h2{margin:0 0 .4rem}.run-summary dl{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:.3rem .8rem;margin:0}
.run-summary dd{margin:0}.run-summary{border-bottom:1px solid var(--outline)}
.controls,.pager,.event-summary{display:flex;flex-wrap:wrap;align-items:center;gap:.35rem .8rem}
.controls{align-items:end}.controls label{display:grid;gap:.2rem;min-width:0;max-width:100%}
.controls :is(input,select,button){min-width:0;max-width:100%;font:inherit;padding:.35rem}
.timeline{padding:0;list-style:none}.timeline summary{padding:.25rem .2rem}.event-summary{display:inline-flex;vertical-align:top;max-width:94%}
.trajectory-row{padding:.65rem 0}.trajectory-row p,.run-row p{margin:.3rem 0}.trajectory-summary{white-space:pre-wrap}
@media(max-width:800px){.frame{grid-template-columns:minmax(0,1fr) minmax(11rem,30%)}.rail{grid-column:1/-1;border-right:0;border-bottom:1px solid var(--outline)}.rail nav{display:flex;flex-wrap:wrap;margin:.35rem 0}}
@media(max-width:520px){.frame{display:block}.items{border-left:0;border-top:1px solid var(--outline)}.main{padding-bottom:1.5rem}.run-summary dl{display:block}.run-summary dd{margin-bottom:.4rem}}
"""
