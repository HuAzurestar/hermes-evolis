import { useState } from "react";
import { useSelectedViewport } from "./useSelectedViewport.js";
import type { BoardNode } from "./board-wire.js";
import type { Live } from "./commands.js";
export const life = {
  declared: "已声明",
  bound: "已绑定",
  ready: "已就绪",
  reserved: "已预留",
  landed: "已落地",
  unavailable: "不可用",
};
export const kind = (n: BoardNode) =>
  n.workflow_id === "evolis-development" ? "热测" : "晋级";
export function layout(nodes: BoardNode[], fold: boolean) {
  const depth = new Map<string, number>();
  const groups = new Map<string, BoardNode[]>();
  const index = new Map(nodes.map((n) => [n.node_id, n]));
  function rank(id: string): number {
    const known = depth.get(id);
    if (known !== undefined) return known;
    depth.set(id, 0);
    const level = 1 + Math.max(-1, ...(index.get(id)?.after ?? []).map(rank));
    depth.set(id, level);
    return level;
  }
  for (const node of nodes) {
    const key =
      fold && node.after.length
        ? [node.workflow_id, ...[...node.after].sort()].join(":")
        : node.node_id;
    const group = groups.get(key) ?? [];
    group.push(node);
    groups.set(key, group);
  }
  const heights = new Map<number, number>();
  const cards = [...groups.values()].map((group) => {
    const level = rank(group[0].node_id);
    const row = heights.get(level) ?? 0;
    heights.set(level, row + 1);
    return { group, x: level * 264, y: row * 144 };
  });
  const positions = new Map(
    cards.flatMap((card) => card.group.map((n) => [n.node_id, card] as const)),
  );
  return {
    cards,
    positions,
    width: Math.max(264, ...cards.map((c) => c.x + 264)),
    height: Math.max(144, ...cards.map((c) => c.y + 144)),
  };
}
export function WorkflowMap({
  data,
  node,
  choose,
}: {
  data: Live;
  node?: BoardNode;
  choose: (id: string) => void;
}) {
  const [fold, setFold] = useState(false),
    [focus, setFocus] = useState(false),
    [filter, setFilter] = useState("全部");
  const viewport = useSelectedViewport(node?.node_id);
  const all = data.dag.nodes;
  const selected = new Set(
    all.filter((n) => n.issue_id === node?.issue_id).map((n) => n.node_id),
  );
  const peers = new Set(selected);
  for (const edge of data.dag.edges)
    if (selected.has(edge.predecessor) || selected.has(edge.successor)) {
      peers.add(edge.predecessor);
      peers.add(edge.successor);
    }
  const batches = data.view.batches.map((b) => b.members.map((m) => m.node_id));
  for (const batch of batches)
    if (batch.some((x) => selected.has(x)))
      batch.forEach((id) => peers.add(id));
  const { cards, positions, width, height } = layout(
    all.filter(
      (n) =>
        n.project_id === node?.project_id && (!focus || peers.has(n.node_id)),
    ),
    fold,
  );
  function line(from: string, to: string, hard: boolean) {
    const a = positions.get(from),
      b = positions.get(to);
    if (!a || !b || a === b) return null;
    const x = a.x + 208,
      y = a.y + 60,
      toX = b.x + (hard ? 0 : 208),
      toY = b.y + 60;
    return (
      <path
        key={`${hard}:${from}:${to}`}
        d={`M${x},${y} C${x + 44},${y} ${toX + (hard ? -44 : 44)},${toY} ${toX},${toY}`}
        fill="none"
        stroke={hard ? "var(--dashboard-action)" : "var(--dashboard-warning)"}
        strokeWidth="2"
        strokeDasharray={hard ? undefined : "5 5"}
        markerEnd={hard ? "url(#workflow-arrow)" : undefined}
      />
    );
  }
  return (
    <section className="dashboard-panel" aria-label="Workflow 依赖画布">
      <div className="tw-toolbar">
        <h2>Workflow DAG</h2>
        <select
          aria-label="聚焦节点"
          value={node?.node_id ?? ""}
          onChange={(e) => {
            choose(e.target.value);
          }}
        >
          {all.map((n) => (
            <option key={n.node_id} value={n.node_id}>
              {kind(n)} · {n.issue_id} / {n.project_id}
            </option>
          ))}
        </select>
        <select
          aria-label="关系"
          value={filter}
          onChange={(e) => {
            setFilter(e.target.value);
          }}
        >
          {["全部", "硬依赖", "批次成员"].map((f) => (
            <option key={f}>{f}</option>
          ))}
        </select>
        <button
          type="button"
          aria-pressed={focus}
          onClick={() => {
            setFocus(!focus);
          }}
        >
          聚焦工单
        </button>
        <button
          type="button"
          aria-pressed={fold}
          onClick={() => {
            setFold(!fold);
          }}
        >
          折叠相同前驱
        </button>
      </div>
      <p className="tw-muted">
        实线箭头：全部硬前驱 · 虚线：预演同批，不解锁下游。
        {node ? `项目 ${node.project_id}` : "暂无声明，先添加热测节点。"}
      </p>
      {node && (
        <div ref={viewport} className="train-canvas">
          <div style={{ position: "relative", width, height }}>
            <svg width={width} height={height} aria-hidden="true">
              <defs>
                <marker
                  id="workflow-arrow"
                  viewBox="0 0 10 10"
                  refX="10"
                  refY="5"
                  markerWidth="5"
                  markerHeight="5"
                  orient="auto"
                >
                  <path d="M0 0L10 5L0 10Z" fill="var(--dashboard-action)" />
                </marker>
              </defs>
              {filter !== "批次成员" &&
                data.dag.edges.map((e) =>
                  line(e.predecessor, e.successor, true),
                )}
              {filter !== "硬依赖" &&
                batches.flatMap((ids) =>
                  ids.slice(1).map((id, i) => line(ids[i], id, false)),
                )}
            </svg>
            {cards.map(({ group, x, y }) => {
              const n =
                group.find((item) => item.node_id === node.node_id) ?? group[0];
              const blocked = n.eligibility.blocked_by.length;
              return (
                <button
                  type="button"
                  key={n.node_id}
                  className="train-node tw-flow"
                  style={{ left: x, top: y }}
                  aria-pressed={n.node_id === node.node_id}
                  title={n.issue_id}
                  onClick={() => {
                    choose(n.node_id);
                    if (group.length > 1) setFold(false);
                  }}
                >
                  <b>
                    {kind(n)} · {n.issue_id.slice(-10)}{" "}
                    {group.length > 1 ? `×${group.length}` : ""}
                  </b>
                  <span
                    className={
                      blocked
                        ? "train-warn"
                        : n.lifecycle === "landed"
                          ? "tw-start"
                          : ""
                    }
                  >
                    {life[n.lifecycle]}{" "}
                    {blocked ? `· 等 ${blocked} 个前驱` : ""}
                  </span>
                  <small>
                    P{n.priority} · g{n.generation}{" "}
                    {n.no_pack ? "· 禁止合包" : ""}
                  </small>
                </button>
              );
            })}
          </div>
        </div>
      )}
    </section>
  );
}
