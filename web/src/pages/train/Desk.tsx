import { useState, type ReactNode } from "react";
import { WorkbenchShell } from "../../WorkbenchShell.js";
import { Board } from "./Board.js";
import { Outcomes } from "./Outcomes.js";
import { Actions } from "./Actions.js";
import { Assembly } from "./Assembly.js";
import { Canvas, NodeInfo } from "./Graph.js";
import { Lanes, Inspector } from "./Lanes.js";
import { liveBoard, short } from "./projection.js";
import type { Graph, Snapshot, Edit } from "./types.js";
import "./train.css";

type Props = {
  profile: string;
  root: string;
  graph?: Graph | null;
  data?: Snapshot;
  consistent: boolean;
  busy: boolean;
  readOnly: boolean;
  status: ReactNode;
  reload: () => void;
  apply: (edit: Edit) => void;
  demo: () => void;
};
const views = ["四泳道", "依赖 DAG", "发车组装台", "执行核对"] as const;
export function Desk({
  profile,
  root,
  graph,
  data,
  consistent,
  busy,
  readOnly,
  status,
  reload,
  apply,
  demo,
}: Props) {
  const [view, setView] = useState<(typeof views)[number]>("四泳道");
  const [showBoard, openBoard] = useState(false);
  const [choice, select] = useState<{ source: string; tile: string }>();
  if (showBoard)
    return (
      <Board
        readOnly={readOnly}
        profile={profile}
        root={root}
        back={() => {
          openBoard(false);
          reload();
        }}
      />
    );
  const config = data?.config;
  const plan = consistent ? data?.plan : null;
  const board = graph ? liveBoard(graph, plan ?? null) : null;
  const selected =
    graph?.dag.nodes.find((n) => n.run_id === choice?.source) ??
    graph?.dag.nodes[0];
  const tile =
    board?.tiles.find(
      (t) =>
        t.key === choice?.tile &&
        selected &&
        t.sources.includes(selected.run_id),
    ) ?? board?.tiles.find((t) => t.key === selected?.run_id);
  const pick = (source: string) => {
    select({ source, tile: source });
  };
  const showPlan = () => {
    setView("发车组装台");
  };
  const side = (
    <>
      {status}
      {readOnly && (
        <p className="tw-muted">只读 · 写入接口或操作员权限不可用</p>
      )}
      {!data && !busy && <p role="alert">读取失败，请刷新后核对。</p>}
      {tile && view === "四泳道" && (
        <Inspector tile={tile} simulation={false} />
      )}
      {view !== "发车组装台" && view !== "执行核对" && (
        <section className="tw-summary">
          <div className="tw-toolbar">
            <h3>分批预演</h3>
            <button type="button" onClick={showPlan}>
              查看组装台
            </button>
          </div>
          {plan ? (
            plan.assembly.batches.length ? (
              plan.assembly.batches.map((batch, i) => (
                <div
                  className="tw-group"
                  key={batch.cars.map((c) => c.run_id).join(":")}
                >
                  <small>
                    #{i + 1} ·{" "}
                    {batch.cars.length === 1
                      ? "单发预演"
                      : batch.can_prepack
                        ? "可预合"
                        : "预合受阻"}
                  </small>
                  <div>
                    {batch.cars.map((c) => (
                      <button
                        key={c.run_id}
                        type="button"
                        className="segment"
                        title={c.run_id}
                        aria-pressed={selected?.run_id === c.run_id}
                        onClick={() => {
                          pick(c.run_id);
                        }}
                      >
                        {short(c.run_id)}
                        {c.no_pack ? " · 单发" : ""}
                      </button>
                    ))}
                  </div>
                </div>
              ))
            ) : (
              <p>暂无计划批次</p>
            )
          ) : (
            <p>分批数据不可用</p>
          )}
        </section>
      )}
      {selected && (
        <>
          <NodeInfo node={selected} root={root} batches={plan?.batches} />
          {graph?.dag.startable.includes(selected.run_id) && (
            <p className="tw-start">服务端允许启动 · 尚未创建 Run</p>
          )}
        </>
      )}
      <hr className="my-4 border-slate-200" />
      {graph && config && (
        <Actions
          key={`${view}:${graph.revision}:${selected?.run_id ?? ""}:${tile?.key ?? ""}:${consistent ? "ready" : "blocked"}`}
          config={config}
          graph={graph}
          selected={selected}
          disabled={busy || readOnly || !consistent}
          apply={apply}
        />
      )}
    </>
  );
  return (
    <div className="train-desk">
      <WorkbenchShell
        context={side}
        contextLabel="节点与操作"
        railLabel="列车工作台"
        rail={
          <>
            <div>
              <span className="tw-muted">{profile} / develop</span>
              <h1>合并列车</h1>
            </div>
            <div className="tw-modes" role="group" aria-label="工作台视图">
              <button
                type="button"
                className="segment"
                disabled={busy}
                onClick={() => {
                  openBoard(true);
                }}
              >
                Workflow DAG
              </button>
              {views.map((v) => (
                <button
                  key={v}
                  className="segment"
                  type="button"
                  aria-pressed={v === view}
                  onClick={() => {
                    setView(v);
                  }}
                >
                  {v}
                </button>
              ))}
            </div>
            {config && (
              <div>
                <b className={config.paused ? "train-warn" : "tw-start"}>
                  {config.paused ? "已暂停" : "未暂停"}
                </b>{" "}
                · r{config.revision} · 上限 {config.max_pack_size}
                {config.pause_reason && <p>{config.pause_reason}</p>}
              </div>
            )}
            <div className="tw-modes">
              <button disabled={busy} type="button" onClick={reload}>
                刷新
              </button>
              <button
                className="train-warn"
                type="button"
                disabled={busy}
                onClick={demo}
              >
                模拟演示
              </button>
            </div>
          </>
        }
      >
        <div className="tw-scope">
          <b>当前接口 · {profile} / develop</b>
          {!data && graph && <span>只读预览 · 正在核对队列版本</span>}
          <span>
            队列与控制 · 前往 Workflow DAG 编排、预合包、发车与核对回执
          </span>
        </div>
        {data && !consistent && (
          <p role="alert" className="dashboard-alert">
            接口数据缺失或版本不一致，请刷新后操作。
            {Object.entries(data)
              .map(
                ([name, value]) =>
                  `${name}: ${value ? `r${value.revision}` : "不可用"}`,
              )
              .join(" · ")}
          </p>
        )}
        {view === "执行核对" ? (
          <Outcomes
            graph={consistent && !busy ? data?.graph : null}
            selected={selected}
            root={root}
            select={pick}
          />
        ) : view === "发车组装台" ? (
          <section className="dashboard-panel">
            <h2>发车组装台</h2>
            <p className="tw-muted">沿用服务端分批 · 仅预演，不占用发车位</p>
            {data && consistent ? (
              <Assembly {...data} selected={selected?.run_id} select={pick} />
            ) : (
              <p>等待同一版本的队列、依赖、预演和策略。</p>
            )}
            <div className="tw-sequence">
              <button
                type="button"
                disabled={busy}
                onClick={() => {
                  openBoard(true);
                }}
              >
                预合包与发车预留
              </button>
              <button
                type="button"
                onClick={() => {
                  setView("执行核对");
                }}
              >
                核对所选节点的执行结果
              </button>
            </div>
          </section>
        ) : view === "依赖 DAG" && graph ? (
          <section className="dashboard-panel">
            <h2>Workflow 依赖</h2>
            <Canvas
              graph={graph}
              batches={plan?.batches}
              selected={selected}
              select={pick}
            />
          </section>
        ) : board ? (
          <Lanes
            board={board}
            selected={tile}
            choose={(t) => {
              select({ source: t.sources[0], tile: t.key });
            }}
          />
        ) : (
          <p role="status">{busy ? "正在读取依赖…" : "依赖数据不可用"}</p>
        )}
      </WorkbenchShell>
    </div>
  );
}
