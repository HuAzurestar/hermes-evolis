import { useState, type ReactNode } from "react";
import { Modal } from "./Composer.js";
import "./v10.css";
import { Outcomes } from "./Outcomes.js";
import { Assembly } from "./Assembly.js";
import { Canvas, NodeInfo } from "./Graph.js";
import { Lanes, Inspector } from "./Lanes.js";
import { liveBoard } from "./projection.js";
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
  apply?: (edit: Edit) => void;
  demo?: () => void;
};
const views = ["四泳道", "依赖 DAG"] as const;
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
}: Props) {
  const [view, setView] = useState<(typeof views)[number]>("四泳道");
  const [assembling, assemble] = useState(false);
  const [choice, select] = useState<{ source: string; tile: string }>();
  const config = data?.config;
  const plan = consistent ? data?.plan : null;
  const board = graph ? liveBoard(graph, plan ?? null) : null;
  const selected = graph?.dag.nodes.find((n) => n.run_id === choice?.source);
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
  return (
    <div className="train-desk v10" aria-label="合并列车" role="region">
      <div className="v10-row v10-head">
        <div className="v10-row v10-identity">
          <b>
            {profile} / {graph?.target ?? "develop"}
          </b>
          {config && <small>{config.paused ? "不发车" : "运行中"}</small>}
        </div>
        <div className="v10-row v10-views">
          <div className="v10-row v10-tabs" role="group" aria-label="列车视图">
            {views.map((v) => (
              <button
                key={v}
                type="button"
                aria-pressed={view === v}
                onClick={() => {
                  setView(v);
                }}
              >
                {v}
              </button>
            ))}
          </div>
          <fieldset disabled={!consistent || busy}>
            <button
              type="button"
              className="plan"
              onClick={() => {
                assemble(true);
              }}
            >
              查看组装
            </button>
          </fieldset>
        </div>
        <button type="button" disabled={busy} onClick={reload}>
          刷新
        </button>
      </div>
      {status}
      {readOnly && <small className="v10-message">只读</small>}
      {!data && !busy && <p role="alert">读取失败，请刷新后核对。</p>}
      {data && !consistent && (
        <p role="alert" className="v10-message">
          数据版本不一致，请刷新后操作。
        </p>
      )}
      <div className={selected ? "v10-body split" : "v10-body"}>
        {view === "依赖 DAG" && graph ? (
          <Canvas
            graph={graph}
            batches={plan?.batches}
            selected={selected}
            select={pick}
          />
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
        {selected && (
          <aside className="v10-info">
            <button
              type="button"
              onClick={() => {
                select(undefined);
              }}
            >
              收起 ×
            </button>
            {tile && view === "四泳道" && (
              <Inspector tile={tile} simulation={false} />
            )}
            <NodeInfo node={selected} root={root} batches={plan?.batches} />
            {consistent && !busy && (
              <Outcomes
                graph={data?.graph}
                selected={selected}
                root={root}
                select={pick}
              />
            )}
          </aside>
        )}
      </div>
      {assembling && (
        <Modal
          label="当前组装"
          busy={false}
          close={() => {
            assemble(false);
          }}
        >
          <section className="v10-summary">
            {data && consistent ? (
              <Assembly
                {...data}
                selected={selected?.run_id}
                select={(id) => {
                  pick(id);
                  assemble(false);
                }}
              />
            ) : (
              <p>请刷新后核对组装。</p>
            )}
          </section>
        </Modal>
      )}
    </div>
  );
}
