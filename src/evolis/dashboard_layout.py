"""Shared platform shell styles and state labels for Run and asset views."""

STATE = {'P': ('待认领', 'idle'), 'C': ('等待前序', 'idle'), 'R': ('执行中', 'active'),
         'Q': ('等待委派', 'wait'), 'B': ('等待输入', 'wait'), 'E': ('执行异常', 'fail'),
         'F': ('验收失败', 'fail'), 'S': ('已通过', 'good')}

LAYOUT_CSS = """
:root{color-scheme:dark;--bg:#0c1017;--panel:#151b26;--active:#222d46;--outline:#465570;--rule:#303c50;--text:#eef2f8;--soft:#a7b4ca;--accent:#c8b9ff;--wait:#f0b35a;--fail:#ff8992;--good:#70deb3;--mono:ui-monospace,SFMono-Regular,monospace}
*,*::before,*::after{box-sizing:border-box;border-radius:0}
html{scrollbar-gutter:stable}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.55 system-ui,sans-serif}
a{color:var(--accent);text-underline-offset:.18em}a:hover{color:var(--text)}:focus-visible{outline:2px solid var(--accent);outline-offset:-2px}
code,time,.mono{font: .84rem/1.5 var(--mono);font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.frame{display:grid;grid-template-columns:minmax(11rem,13rem) minmax(0,1fr) minmax(16rem,21rem);min-height:100vh}
.frame.no-items{grid-template-columns:minmax(11rem,13rem) minmax(0,1fr)}
.title-line{display:flex;align-items:baseline;gap:.3rem .65rem;flex-wrap:wrap}
.rail,.items{min-width:0;overflow-wrap:anywhere;background:var(--panel)}
.rail{border-right:1px solid var(--outline)}.items{border-left:1px solid var(--outline)}
.brand{font:750 1.06rem/1.4 var(--mono);letter-spacing:.12em}.brand::before{content:'▰';color:var(--accent);margin-right:.5rem}
.rail-head{display:grid;gap:.65rem;padding:1.2rem .85rem .65rem}.rail-head .profile-switch{margin:0;min-width:0}
.main{padding:1.3rem clamp(1rem,3vw,2.7rem) 3rem;min-width:0;overflow-wrap:anywhere}.main>*{max-width:66rem}
.rail nav{display:grid;padding:.65rem .6rem;border-top:1px solid var(--rule);gap:.2rem}.nav-caption{color:var(--soft);font:.74rem var(--mono);padding:.35rem .6rem}
.rail nav a,.item-list a{display:block;padding:.5rem .65rem;text-decoration:none;color:var(--text);border-inline-start:2px solid transparent}
.rail nav a:hover,.item-list a:hover{background:#1c2536}.rail nav [aria-current=page],.item-list [aria-current=page]{background:var(--active);border-inline-start-color:var(--accent)}
.page-heading{padding:.2rem 0 .75rem}.page-heading h1{margin:.18rem 0 .35rem;letter-spacing:-.025em}
h1{font-size:clamp(1.35rem,3vw,2.1rem);line-height:1.2}h2{font-size:1.08rem}h3{font-size:.98rem;margin:0}
.eyebrow,.tag{font:.75rem/1.45 var(--mono);letter-spacing:.06em;color:var(--soft)}
.items h2,.drawer-items summary{margin:0;padding:.8rem .8rem;border-bottom:1px solid var(--outline);font-size:.95rem}
.item-count{color:var(--soft);font:.8rem var(--mono);margin-inline-start:.5rem}.item-list{list-style:none;padding:0;margin:0}.item-list li+li{border-top:1px solid var(--rule)}
.item-list a{padding:.65rem .8rem}.item-caption,.step-caption{display:flex;gap:.35rem .8rem;justify-content:space-between;align-items:baseline;flex-wrap:wrap}.item-caption strong{min-width:0}.item-list small{display:block;margin-top:.18rem}.empty{padding:.55rem .8rem}
small,.muted{color:var(--soft)}.status{display:inline-block;padding:.08rem .34rem;border:1px solid currentColor;color:var(--soft);font:.74rem/1.35 system-ui,sans-serif;white-space:nowrap}
.status.active{color:var(--accent)}.status.wait{color:var(--wait)}.status.fail{color:var(--fail)}.status.good{color:var(--good)}
.page-meta{display:flex;gap:.36rem .75rem;flex-wrap:wrap;align-items:baseline;margin:.5rem 0;color:var(--soft)}
.main section,.timeline li{border-top:1px solid var(--rule);padding:.6rem 0}.main section h2{margin:.15rem 0 .55rem}
.main .run-summary,.main [role=alert],.main .references{background:var(--panel);border:1px solid var(--outline);padding:.65rem .9rem;margin-bottom:.85rem;border-inline-start:2px solid var(--accent)}
.main .run-summary.wait,.main [role=alert]{border-inline-start-color:var(--wait)}.main .run-summary.fail{border-inline-start-color:var(--fail)}.main .run-summary.good{border-inline-start-color:var(--good)}
.run-summary dl,.key-values,.overview{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.55rem 1rem;margin:0}.run-summary .reason{grid-column:1/-1;border-top:1px solid var(--rule);padding-top:.45rem}.run-summary dd{margin:0}.run-summary dt,.key-values dt{color:var(--soft);font-size:.85rem}
.overview{border-block:1px solid var(--outline);padding:.7rem 0}.overview strong{display:block;font:700 1.5rem/1.35 var(--mono)}
.step-list,.reference-list{list-style:none;padding:0;margin:.55rem 0}.step-list>li{padding:.48rem .3rem;border-block-start:1px solid var(--rule)}.step-list>li:last-child{border-bottom:1px solid var(--rule)}
.step-list .current-step{border-inline-start:2px solid var(--accent);background:var(--panel);padding-inline-start:.48rem}.step-index{color:var(--soft);margin-inline-end:.65rem}.step-caption a,.step-card a{text-decoration:none}.step-caption a:hover,.step-card a:hover{text-decoration:underline}
.step-list details{margin:.25rem 0 0 .65rem}.reference-list{display:flex;gap:.45rem;flex-wrap:wrap}.reference-list a{display:block;border:1px solid var(--outline);padding:.15rem .45rem;text-decoration:none}.reference-list a:hover{background:var(--active)}
summary{cursor:pointer}pre{white-space:pre-wrap;overflow-wrap:anywhere}.guide{white-space:pre-wrap;max-width:72ch;font:inherit;line-height:1.65;border-inline-start:1px solid var(--outline);padding-inline-start:.75rem}
dd{margin:0 0 .45rem}dt{font-weight:650}main pre:not(.guide){background:var(--panel);border:1px solid var(--rule);padding:.65rem}
.controls,.pager,.event-summary{display:flex;flex-wrap:wrap;align-items:center;gap:.35rem .8rem}
.controls{align-items:end}.controls label{display:grid;gap:.2rem;min-width:0;max-width:100%}
.table-scroll{max-width:100%;overflow-x:auto}.table-scroll table{width:100%;border-collapse:collapse}.table-scroll :is(th,td){text-align:start;padding:.32rem .48rem;border-block-end:1px solid var(--rule)}
main :is(input,select,button,textarea){min-width:0;max-width:100%;font:inherit;padding:.35rem;background:var(--panel);color:var(--text);border:1px solid var(--outline)}
.key-values{grid-template-columns:minmax(7rem,9rem) minmax(0,1fr)}.key-values ul{padding-inline-start:1rem;margin:0}
.timeline{padding:0;list-style:none}.timeline summary{padding:.25rem .2rem}.event-summary{display:inline-flex;vertical-align:top;max-width:94%}
.trajectory-row{padding:.65rem 0}.trajectory-row p,.run-row p{margin:.3rem 0}.trajectory-summary{white-space:pre-wrap}
.drawer-items{display:none}
@media(max-width:1119px){.frame{grid-template-columns:minmax(0,1fr) minmax(13rem,29%);grid-template-rows:auto minmax(0,1fr)}.frame.no-items{grid-template-columns:minmax(0,1fr)}.rail{grid-column:1/-1;border-right:0;border-bottom:1px solid var(--outline)}.rail-head{grid-template-columns:minmax(0,1fr) minmax(0,12rem);align-items:center;padding:.55rem .8rem}.rail nav{display:flex;align-items:center;flex-wrap:wrap;padding:.15rem .55rem;margin:0}.rail nav a{border-inline-start:0;border-block-end:2px solid transparent}.rail nav [aria-current=page]{border-block-end-color:var(--accent)}.rail nav.secondary a{padding:.25rem .4rem;font-size:.82rem}.nav-caption{display:none}}
@media(max-width:639px){.frame{display:block}.items{display:none}.drawer-items{display:block;background:var(--panel);border:1px solid var(--outline);margin-bottom:.8rem}.drawer-items summary{border-bottom:0;padding:.5rem .65rem}.drawer-items[open] summary{border-bottom:1px solid var(--outline)}.drawer-items .item-list{max-height:45vh;overflow:auto}.main{padding:.8rem .8rem 1.5rem}.page-heading{padding-bottom:.55rem}.run-summary dl,.key-values{gap:.5rem .65rem}.key-values{grid-template-columns:minmax(0,1fr)}}
"""
