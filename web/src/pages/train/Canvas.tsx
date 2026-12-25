import { useState, useEffect, useRef } from "react";
import { runId, type Entry, type Car } from "../../api/fleet.js";
import {
  blocked,
  graph,
  groups,
  dispatchStatus,
  receiptFor,
  state,
} from "./layout.js";
import { useRunWorkset, worksetRows } from "../RunWorkset.js";
import { Receipt } from "./Receipt.js";
import { runIdentity } from "../RunHeading.js";

type View = {
  train: Entry;
  name: (id: string) => string;
  issue: (id: string) => string;
  pick: (n: Car) => void;
  selected?: Car;
};
function Wire({
  a,
  b,
  y,
  z,
  solid,
}: {
  a: number;
  b: number;
  y: number;
  z: number;
  solid: boolean;
}) {
  const left = a * 25.925 + 22.225,
    right = b * 25.925,
    m = (left + right) / 2;
  return (
    <path
      d={`M${left} ${y} C${m} ${y} ${m} ${z} ${right} ${z}`}
      fill="none"
      vectorEffect="non-scaling-stroke"
      stroke={solid ? "#64d3ba" : "#496684"}
      strokeWidth="2"
      strokeDasharray={solid ? undefined : "5 4"}
    />
  );
}
function Flow({ train, name, issue, pick, selected }: View) {
  const ready = new Set(train.ready);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    ref.current
      ?.querySelector("[aria-pressed=true]")
      ?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [selected]);
  return (
    <div className="v10-flow v10-dots" ref={ref}>
      <div className="v10-labels">
        {["工单", "独立热测", "归并与集成热测", "发车"].map((title, i) => (
          <b key={title}>
            0{i + 1} {title}
          </b>
        ))}
      </div>
      {groups(train).map((members) => {
        const first = members[0],
          multi = members.length > 1,
          h = members.length * 100,
          mid = h / 2;
        const active = members.some((n) => n.run_id === selected?.run_id);
        const hot = members.every((n) => ready.has(n.run_id));
        const receipt = receiptFor(train, first.run_id);
        const landed = first.status === "landed";
        const recorded = landed || (receipt && receipt.status !== "released");
        const ship =
          receipt && receipt.status !== "released"
            ? dispatchStatus(receipt)
            : first.status === "landed"
              ? "已落地"
              : members.some(blocked)
                ? "等待处理"
                : first.status !== "completed"
                  ? state(first)
                  : !train.target
                    ? "待补全目标"
                    : train.paused
                      ? "不发车"
                      : !hot
                        ? "待调度"
                        : train.target_busy
                          ? "目标占用"
                          : multi
                            ? "待归并"
                            : "待发车";
        function tile(
          n: Car,
          col: number,
          y: number,
          title: string,
          sub: string,
          color: string,
        ) {
          return (
            <button
              key={`${col}:${n.run_id}`}
              data-lane={col}
              className={`v10-tile ${color}`}
              style={{ left: `${col * 25.925}%`, top: y - 40 }}
              title={`${title} · ${sub}`}
              aria-pressed={col < 2 ? selected === n : active}
              onClick={() => {
                pick(n);
              }}
            >
              <b>{title}</b>
              <small>{sub}</small>
            </button>
          );
        }
        return (
          <div className="v10-group" style={{ height: h }} key={first.run_id}>
            <svg
              aria-hidden="true"
              width="100%"
              height={h}
              viewBox={`0 0 100 ${h}`}
              preserveAspectRatio="none"
            >
              {members.map((n, i) => {
                const y = i * 100 + 50;
                return (
                  <g key={n.run_id}>
                    <Wire a={0} b={1} y={y} z={y} solid={!!n.fixed_tag} />
                    <Wire
                      a={1}
                      b={multi ? 2 : 3}
                      y={y}
                      z={mid}
                      solid={ready.has(n.run_id) || n.status === "landed"}
                    />
                  </g>
                );
              })}
              {multi && <Wire a={2} b={3} y={mid} z={mid} solid={landed} />}
            </svg>
            {members.flatMap((n, i) => {
              const y = i * 100 + 50;
              const tone = blocked(n) ? "warn" : n.fixed_tag ? "pass" : "idle";
              return [
                tile(n, 0, y, name(n.run_id), issue(n.run_id), tone),
                tile(
                  n,
                  1,
                  y,
                  n.fixed_tag
                    ? `✓ ${n.fixed_tag.replace(/\.\d{14}\./, ".….")}`
                    : state(n),
                  blocked(n)
                    ? `阻塞 · ${state(n)}`
                    : `${state(n)} · ${n.run_id.slice(-8)}`,
                  tone,
                ),
              ];
            })}
            {multi &&
              tile(
                first,
                2,
                mid,
                `${recorded ? "合包" : "计划合包"} · ${members.length} 项`,
                recorded
                  ? (receipt?.pack_id ?? first.promotion_run_id ?? "")
                  : "待集成验证",
                recorded ? "pass" : "plan",
              )}
            {tile(
              first,
              3,
              mid,
              ship,
              `${recorded ? (receipt?.version ?? "落地回执") : multi ? "计划批次" : first.no_pack ? "单发" : "独立项"} → ${train.target ?? "未设置"}`,
              first.status === "landed"
                ? "pass"
                : members.some(blocked)
                  ? "warn"
                  : "idle",
            )}
          </div>
        );
      })}
      <small>实线表示已通过的路径 · 虚线表示计划路径 · 计划不代表已发车</small>
    </div>
  );
}
function Dependencies({
  train,
  selected,
  name,
  pick,
  focus,
}: View & { focus: boolean }) {
  const { points, width, height, depth, children, valid } = graph(train.nodes);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    ref.current
      ?.querySelector("[aria-pressed=true]")
      ?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [selected]);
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
                  title={name(n.run_id)}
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
                    {issueLabel(n)}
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
function issueLabel(n: Car) {
  return `${n.run_id.slice(-8)} · ${blocked(n) ? "等待处理" : state(n)}`;
}
export function Canvas({
  train,
  profile,
  root,
  dag,
  setDag,
  id,
  select,
}: {
  train: Entry;
  profile: string;
  root: string;
  dag: boolean;
  setDag: (d: boolean) => void;
  id: string;
  select: (id: string) => void;
}) {
  const [only, focus] = useState(false);
  const rows = useRunWorkset(profile, "", true);
  const labels = new Map(
    worksetRows(rows.data?.pages).map((r) => [r.run_id, runIdentity(r)]),
  );
  const byId = new Map(train.nodes.map((n) => [n.run_id, n]));
  const selected = byId.get(id);
  const receipt = receiptFor(train, id);

  const name = (key: string) =>
    labels.get(key)?.title || (runId.test(key) ? `Run ${key.slice(-8)}` : key);
  const issue = (key: string) =>
    labels.get(key)?.issue?.identifier ||
    (runId.test(key) ? `Run · ${key.slice(-8)}` : key);
  function pick(n: Car) {
    select(n.run_id);
  }
  const view = { train, name, issue, pick, selected };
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
          <button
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
        {dag ? <Dependencies {...view} focus={only} /> : <Flow {...view} />}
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
                <small>
                  {id} · {state(selected)}
                </small>
                {selected.fixed_tag && (
                  <p className="pass">{selected.fixed_tag}</p>
                )}
                {selected.head && <small>{selected.head}</small>}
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
                {runId.test(id) && (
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
