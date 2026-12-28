import { SourceLink } from "./SourceLink.js";
import { FleetOutcomes } from "./Outcomes.js";
import { useState } from "react";
import { useSelectedViewport } from "./useSelectedViewport.js";
import { runId, type Entry, type Car } from "../../api/fleet.js";
import { blocked, graph, groups, receiptFor, state } from "./layout.js";
import { useTrainLabels } from "./trainLabels.js";
import { Flow } from "./Lanes.js";
import { Receipt } from "./Receipt.js";
import { DependencyEditor } from "./DependencyEditor.js";

type View = {
  train: Entry;
  name: (id: string) => string;
  issue: (id: string) => string;
  pick: (n: Car) => void;
  selected?: Car;
};
function Dependencies({
  train,
  selected,
  name,
  pick,
  issue,
  focus,
}: View & { focus: boolean }) {
  const { points, width, height, depth, children, valid } = graph(train.nodes);
  const ref = useSelectedViewport(selected?.run_id, train.revision);
  if (!valid) return <p role="alert">依赖不完整或存在环，无法显示。</p>;
  const id = selected?.run_id;
  const near = new Set([
    id,
    ...(selected?.after ?? []),
    ...(children.get(id ?? "") ?? []).map((n) => n.run_id),
  ]);
  return (
    <div className="v10-map v10-dots" ref={ref}>
      <div style={{ minWidth: width * 0.68 }}>
        <div className="v10-row v10-caption">
          {depth === 1 ? (
            "独立工作项"
          ) : (
            <>
              <b>前置工作项</b>
              {depth > 2 && <b>本期工作项</b>}
              <b>后续工作项</b>
            </>
          )}
        </div>
        <div style={{ height, position: "relative" }}>
          <svg
            width="100%"
            viewBox={`0 0 ${width} ${height}`}
            preserveAspectRatio="none"
            height={height}
            aria-hidden="true"
          >
            <defs>
              <marker
                id="v10-arrow"
                viewBox="0 0 10 10"
                refX="9"
                refY="5"
                markerWidth="6"
                markerHeight="6"
                orient="auto"
              >
                <path d="M0 0L10 5L0 10Z" fill="currentColor" />
              </marker>
            </defs>
            {train.nodes.map((n) => {
              const to = points.get(n.run_id);
              return (
                to &&
                n.after.map((parent) => {
                  const from = points.get(parent);
                  const lit = !id || id === parent || id === n.run_id;
                  if (!from || (!lit && focus)) return null;
                  const x = from.x + 205,
                    y = from.y + 37,
                    r = to.x - 4,
                    z = to.y + 37;
                  return (
                    <path
                      key={parent}
                      data-from={parent}
                      data-to={n.run_id}
                      d={
                        r - x > 322
                          ? `M${x} ${y} H${x + 24} V8 H${r - 24} V${z} H${r}`
                          : `M${x} ${y} C${x + 61} ${y} ${r - 61} ${z} ${r} ${z}`
                      }
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="2"
                      opacity={lit ? 1 : 0.14}
                      markerEnd="url(#v10-arrow)"
                    />
                  );
                })
              );
            })}
          </svg>
          {train.nodes.map((n) => {
            const p = points.get(n.run_id);
            const lit = !id || near.has(n.run_id);
            return (
              p &&
              (lit || !focus) && (
                <button
                  className="v10-node"
                  key={n.run_id}
                  title={
                    name(n.run_id) + " · " + issue(n.run_id) + " · " + state(n)
                  }
                  style={{
                    left: `${(100 * p.x) / width}%`,
                    width: `${20500 / width}%`,
                    top: p.y,
                    opacity: lit ? 1 : 0.4,
                  }}
                  aria-pressed={selected === n}
                  onClick={() => {
                    pick(n);
                  }}
                >
                  <b>{name(n.run_id)}</b>
                  <small className={blocked(n) ? "warn" : "plan"}>
                    {issue(n.run_id)} · {blocked(n) ? "等待处理" : state(n)}
                    {(n.effective_no_pack || n.no_pack) && " · 单发"}
                  </small>
                </button>
              )
            );
          })}
        </div>
      </div>
    </div>
  );
}
export function Canvas({
  train,
  profile,
  root,
  dag,
  setDag,
  id,
  select,
  locked,
}: {
  train: Entry;
  profile: string;
  root: string;
  dag: boolean;
  setDag: (d: boolean) => void;
  id: string;
  select: (id: string) => void;
  locked?: boolean;
}) {
  const [only, focus] = useState(false);
  const { name, issue } = useTrainLabels(profile, train, id);
  const byId = new Map<string, Car>(train.nodes.map((n) => [n.run_id, n]));
  const selected = byId.get(id);
  const receipt = receiptFor(train, id);

  function pick(n: Car) {
    select(n.run_id);
  }
  const view = { train, name, issue, pick, selected };
  const editor = {
    profile,
    train,
    label: (key: string) => [...new Set([issue(key), name(key)])].join(" · "),
    locked,
  };
  const batch =
    !receipt &&
    selected &&
    selected.status !== "landed" &&
    groups(train)
      .find((g) => g.includes(selected))
      ?.map((n) => n.run_id);
  function statusOf(key: string) {
    const item = byId.get(key);
    return item ? state(item) : "未找到";
  }
  function links(ids: string[], empty: string) {
    return ids.length ? (
      ids.map((key) => (
        <button
          key={key}
          onClick={() => {
            select(key);
          }}
        >
          {name(key)} · {statusOf(key)}
        </button>
      ))
    ) : (
      <small>{empty}</small>
    );
  }
  return (
    <>
      {dag && (
        <div className="v10-row v10-tools">
          <small>实线箭头 前置 → 后续 · 合包不会增加前置依赖</small>
          <DependencyEditor {...editor} />
          <button
            aria-pressed={only}
            disabled={!selected}
            onClick={() => {
              focus(!only);
            }}
          >
            {only ? "显示全部" : "聚焦关系"}
          </button>
        </div>
      )}
      <div className={`v10-body ${dag || selected ? "split" : ""}`}>
        {dag ? (
          <Dependencies {...view} focus={only} />
        ) : (
          <Flow {...view} profile={profile} root={root} />
        )}
        {(dag || selected) && (
          <aside className="v10-info">
            <div className="v10-row">
              <b>{dag ? "节点详情" : "执行详情"}</b>
              {selected && (
                <button
                  onClick={() => {
                    select("");
                    focus(false);
                  }}
                >
                  收起 ×
                </button>
              )}
            </div>
            {selected ? (
              <>
                <h3>{name(id)}</h3>
                <SourceLink item={selected.source} />
                <small>
                  {issue(id)} · {state(selected)}
                  {(selected.effective_no_pack || selected.no_pack) &&
                    " · 单发"}
                </small>
                {selected.fixed_tag && (
                  <p className="pass">{selected.fixed_tag}</p>
                )}
                {selected.head && <small>{selected.head}</small>}
                {!dag && (
                  <FleetOutcomes
                    {...{ train, selected, profile, root, pick, name }}
                  />
                )}
                <Receipt train={train} selected={selected} root={root} />
                {selected.blocked_by.length > 0 && (
                  <p className="warn">
                    等待前置：{selected.blocked_by.map(name).join("、")}
                  </p>
                )}
                {selected.status === "ejected" && (
                  <p className="warn">已移出，请在 Runs 核对原因。</p>
                )}
                {dag ? (
                  <>
                    <DependencyEditor {...editor} key={id} node={selected} />
                    <p>前置条件</p>
                    {links(selected.after, "无前置")}
                    <p>影响下游</p>
                    {links(
                      train.nodes
                        .filter((n) => n.after.includes(id))
                        .map((n) => n.run_id),
                      "无下游",
                    )}
                  </>
                ) : (
                  batch &&
                  batch.length > 1 && (
                    <>
                      <p>计划合包</p>
                      {links(batch, "")}
                    </>
                  )
                )}
                <button
                  className="v10-primary"
                  onClick={() => {
                    setDag(!dag);
                  }}
                >
                  {dag ? "在四泳道定位 →" : "查看依赖 DAG →"}
                </button>
                {runId.test(id) && !selected.placeholder && (
                  <a
                    href={`${root}/runs?selected=${id}&train=${train.train_id}`}
                  >
                    在 Runs 中查看开发记录 →
                  </a>
                )}
              </>
            ) : (
              <>
                <h3>点击节点查看关系</h3>
                <small>箭头指向依赖它的工作项。</small>
              </>
            )}
          </aside>
        )}
      </div>
    </>
  );
}
