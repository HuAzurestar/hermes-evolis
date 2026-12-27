import { useId, useState } from "react";
import { runId, type Car, type Entry } from "../../api/fleet.js";
import {
  groups,
  state,
  receiptFor,
  dispatchStatus,
  blocked,
} from "./layout.js";
import {
  useFleetRuns,
  runProgress,
  prLabel,
  type FleetRun,
} from "./Outcomes.js";
import { useSelectedViewport } from "./useSelectedViewport.js";
import "./train.css";
import type { Board, Tile } from "./projection.js";

const headings = ["工单依赖", "热测", "归并与集成热测", "发车"];
const modes = ["全部", "硬依赖", "批次成员", "聚焦"] as const;
export function Lanes({
  board,
  selected,
  choose,
}: {
  board: Board;
  selected?: Tile;
  choose: (n: Tile) => void;
}) {
  const [mode, setMode] = useState<(typeof modes)[number]>("全部");
  const marker = useId();
  const height = board.tiles.reduce(
    (h, t) => Math.max(h, (t.row + 1) * 100),
    180,
  );
  const positions = new Map(
    board.tiles.map((t) => [
      t.key,
      { x: t.lane * 220 + 44, y: t.row * 100 + 50 },
    ]),
  );
  const focus = new Set(selected?.sources);
  for (const e of board.edges) {
    if (selected?.sources.includes(e.from)) focus.add(e.to);
    if (selected?.sources.includes(e.to)) focus.add(e.from);
  }
  const visible = new Set(
    board.tiles
      .filter(
        (t) =>
          mode !== "聚焦" || !selected || t.sources.some((id) => focus.has(id)),
      )
      .map((t) => t.key),
  );
  return (
    <section className="tw-board dashboard-panel">
      <div className="tw-toolbar">
        <h2>工作流编排</h2>
        <div role="group" aria-label="关系过滤">
          {modes.map((m) => (
            <button
              type="button"
              className="segment"
              key={m}
              aria-pressed={mode === m}
              onClick={() => {
                setMode(m);
              }}
            >
              {m}
            </button>
          ))}
        </div>
      </div>
      <div className="tw-legend">
        <span>━━▶ 硬依赖</span>
        <span>┄┄ 批次成员，不是前置</span>
        <span>── 流程关联</span>
      </div>
      <div className="tw-scroll" role="region" aria-label="四泳道画布">
        <div className="tw-grid">
          <div className="tw-heads">
            {headings.map((name, i) => (
              <div key={name}>
                <small>0{i + 1}</small>
                {name}
              </div>
            ))}
          </div>
          {board.tiles.length === 0 ? (
            <p className="p-6">没有可展示的节点</p>
          ) : (
            <div className="tw-map" style={{ height }}>
              <svg
                aria-hidden="true"
                width="100%"
                height={height}
                viewBox={`0 0 880 ${height}`}
                preserveAspectRatio="none"
              >
                <defs>
                  <marker
                    id={marker}
                    markerWidth="6"
                    markerHeight="6"
                    refX="5"
                    refY="3"
                    orient="auto"
                  >
                    <path d="M0 0L6 3L0 6Z" fill="var(--dashboard-action)" />
                  </marker>
                </defs>
                {board.edges.map((e, i) => {
                  const a = positions.get(e.from),
                    b = positions.get(e.to);
                  if (!a || !b || !visible.has(e.from) || !visible.has(e.to))
                    return null;
                  const hard = e.kind === "dependency";
                  if (
                    (mode === "硬依赖" && !hard) ||
                    (mode === "批次成员" && e.kind !== "member")
                  )
                    return null;
                  const bend = 10 + (i % 5) * 5;
                  const x = a.x + 168;
                  const d = hard
                    ? `M${a.x} ${a.y} H${bend} V${b.y} H${b.x - 2}`
                    : `M${x} ${a.y} C${x + 32} ${a.y} ${b.x - 32} ${b.y} ${b.x} ${b.y}`;
                  return (
                    <path
                      key={`${e.from}/${e.to}`}
                      data-edge={e.kind}
                      d={d}
                      fill="none"
                      vectorEffect="non-scaling-stroke"
                      markerEnd={hard ? `url(#${marker})` : undefined}
                    />
                  );
                })}
              </svg>
              {board.tiles
                .filter((t) => visible.has(t.key))
                .map((t) => (
                  <button
                    key={t.key}
                    type="button"
                    data-lane={t.lane}
                    data-tone={t.tone}
                    className="tw-tile"
                    aria-pressed={selected?.key === t.key}
                    title={`${t.title} · ${t.status}`}
                    style={{
                      left: `${(t.lane * 220 + 44) / 8.8}%`,
                      top: t.row * 100 + 14,
                    }}
                    onClick={() => {
                      choose(t);
                    }}
                  >
                    <strong>{t.title}</strong>
                    <span>{t.status}</span>
                  </button>
                ))}
            </div>
          )}
        </div>
      </div>
      {board.sequence?.length ? (
        <div className="tw-sequence">
          <b>
            {board.origin === "simulation" ? "模拟晋级序列" : "实际晋级序列"}
          </b>
          {board.sequence.join(" → ")}
        </div>
      ) : null}
    </section>
  );
}
export function Inspector({
  tile,
  simulation,
}: {
  tile: Tile;
  simulation: boolean;
}) {
  return (
    <section className="tw-inspector">
      <small>
        {simulation ? "模拟数据 · " : ""}
        {headings[tile.lane]}
      </small>
      <h2>{tile.title}</h2>
      <b data-tone={tile.tone}>{tile.status}</b>
      <p>{tile.detail}</p>
      {tile.identity && <code>{tile.identity}</code>}
    </section>
  );
}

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
type Tone = "warn" | "plan" | "pass" | "idle";
type Stage = [string, Tone];

function dispatchStage(
  train: Entry,
  members: Car[],
  ready: Set<string>,
  promotion?: FleetRun,
): Stage {
  const first = members[0];
  const receipt = receiptFor(train, first.run_id);
  if (receipt && receipt.status !== "released") {
    if (receipt.status === "promotion_bound" && promotion) {
      const progress = runProgress(promotion);
      if (progress) return progress;
    }
    return [
      dispatchStatus(receipt),
      receipt.status === "completed"
        ? "pass"
        : receipt.status === "post_smoke_failed" ||
            receipt.status === "rollback_reconciled"
          ? "warn"
          : "plan",
    ];
  }
  if (members.every((n) => n.status === "landed")) return ["已落地", "pass"];
  if (receipt) return ["已释放", "idle"];
  if (first.automatic_stage === "unconfirmed") return ["提交待核对", "warn"];
  if (promotion && first.automatic_stage)
    return runProgress(promotion) ?? ["晋级中", "plan"];
  if (first.automatic_stage === "failed") return ["发车失败", "warn"];
  if (first.automatic_stage === "promotion") return ["等待晋级回执", "plan"];
  if (members.some(blocked)) return ["等待处理", "warn"];
  if (!train.target) return ["待补全目标", "warn"];
  if (members.some((n) => n.status !== "completed")) return ["待热测", "idle"];
  if (train.paused) return ["不发车", "idle"];
  if (!members.every((n) => ready.has(n.run_id))) return ["待调度", "idle"];
  if (train.reservation) return ["目标已预留", "plan"];
  if (train.target_busy) return ["目标占用", "warn"];
  return [members.length > 1 ? "待归并" : "待发车", "plan"];
}

function heatStage(n: Car, run?: FleetRun): Stage {
  if (n.status === "ejected" || n.status === "replaced")
    return [state(n), "warn"];
  if (n.fixed_tag)
    return [`✓ ${n.fixed_tag.replace(/\.\d{14}\./, ".….")}`, "pass"];
  if (n.status === "completed" || n.status === "landed")
    return ["热测完成", "pass"];
  if (n.placeholder || !runId.test(n.run_id)) return ["待绑定 Run", "idle"];
  return runProgress(run) ?? [state(n), "idle"];
}

export function Flow({
  train,
  name,
  issue,
  pick,
  selected,
  profile,
}: View & { profile: string; root: string }) {
  const runs = useFleetRuns(profile, train);
  const ready = new Set(train.ready);
  const ref = useSelectedViewport(selected?.run_id, train.revision);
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
        const current = members.find((n) => n.run_id === selected?.run_id);
        const receipt = receiptFor(train, first.run_id);
        const bound = receipt && receipt.status !== "released" ? receipt : null;
        const landed = members.every((n) => n.status === "landed");
        const promotion = runs.get(
          (receipt ? bound?.promotion_run_id : first.promotion_run_id) ?? "",
        );
        const packRun = runs.get(first.pack_run_id ?? "");
        const packStage = packRun && runProgress(packRun);
        const [ship, color] = dispatchStage(train, members, ready, promotion);
        const identity = [
          prLabel(promotion),
          bound?.version,
          bound?.smoke_status === "passed"
            ? "冒烟通过"
            : bound?.rollback_merge_sha?.slice(0, 8),
        ]
          .filter(Boolean)
          .join(" · ");
        const caption =
          identity ||
          (landed
            ? first.landing_sha?.slice(0, 8)
            : multi
              ? "计划批次"
              : first.effective_no_pack || first.no_pack
                ? "单发"
                : "独立项");
        function tile(
          n: Car,
          col: number,
          y: number,
          title: string,
          sub: string,
          tone: Tone,
        ) {
          return (
            <button
              key={`${col}:${n.run_id}`}
              type="button"
              data-lane={col}
              className={`v10-tile ${tone}`}
              style={{ left: `${col * 25.925}%`, top: y - 40 }}
              title={`${title} · ${sub}`}
              aria-pressed={col < 2 ? current === n : !!current}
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
                      solid={ready.has(n.run_id) || !!bound || landed}
                    />
                  </g>
                );
              })}
              {multi && (
                <Wire a={2} b={3} y={mid} z={mid} solid={!!bound || landed} />
              )}
            </svg>
            {members.flatMap((n, i) => {
              const y = i * 100 + 50,
                run = n.placeholder ? undefined : runs.get(n.run_id);
              const [heat, tone] = heatStage(n, run);
              const detail = [
                prLabel(run),
                n.fixed_tag
                  ? "已固定"
                  : run?.current_task === heat
                    ? issue(n.run_id)
                    : run?.current_task,
                n.effective_no_pack || n.no_pack ? "单发" : "",
              ]
                .filter(Boolean)
                .join(" · ");
              return [
                tile(
                  n,
                  0,
                  y,
                  name(n.run_id),
                  issue(n.run_id),
                  blocked(n) ? "warn" : tone,
                ),
                tile(
                  n,
                  1,
                  y,
                  heat,
                  n.blocked_by.length
                    ? `等待 ${n.blocked_by.length} 项前置`
                    : detail || state(n),
                  tone,
                ),
              ];
            })}
            {multi &&
              tile(
                current ?? first,
                2,
                mid,
                bound?.pack_id ??
                  (landed
                    ? "共同晋级"
                    : (packStage?.[0] ??
                      (first.automatic_stage === "pack"
                        ? "合包中"
                        : "计划合包"))),
                `${members.length} 项 · ${bound ? bound.version : landed ? "已落地" : "待集成验证"}`,
                bound || landed ? "pass" : (packStage?.[1] ?? "plan"),
              )}
            {tile(
              current ?? first,
              3,
              mid,
              ship,
              [caption, train.target ?? "未设置"].filter(Boolean).join(" → "),
              color,
            )}
          </div>
        );
      })}
      <small>实线表示已就绪的路径 · 虚线表示计划路径</small>
    </div>
  );
}
