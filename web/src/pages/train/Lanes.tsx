import { useId, useState } from "react";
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
              {!board.tiles.some((t) => t.lane === 2) && (
                <div className="tw-empty">
                  {board.origin === "simulation" ? "本轮单发" : "暂无合包投影"}
                </div>
              )}
            </div>
          )}
        </div>
      </div>
      <div className="tw-sequence">
        <b>{board.origin === "simulation" ? "模拟晋级序列" : "实际晋级序列"}</b>
        {board.sequence?.join(" → ") ?? "未接入 · 不以批次预演代替"}
      </div>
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
