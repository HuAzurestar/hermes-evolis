// Development fixtures, not a scheduler or a wire format. Every snapshot carries
// its own gates, Run identities and actual sequence. Never imported by the live adapter.
import type { Board, Tile, Wire } from "./projection.js";

export const projects = [
  {
    name: "Hermes Evolis",
    trains: [
      { id: "TRN-007", label: "主线交付", keys: "BACD" },
      { id: "TRN-008", label: "维护补丁", keys: "KJLP" },
    ],
  },
  {
    name: "Atlas",
    trains: [
      { id: "TRN-012", label: "常规发布", keys: "RSTU" },
      { id: "TRN-016", label: "兼容性修复", keys: "WXYZ" },
    ],
  },
];
export const snapshots = [
  {
    label: "组合待发",
    pack: true,
    landed: [0],
    slot: "空闲",
    gate: false,
    order: [0],
  },
  {
    label: "组合晋级中",
    pack: true,
    landed: [0],
    slot: "M 占用",
    gate: false,
    order: [0, 4],
  },
  {
    label: "组合落地",
    pack: true,
    landed: [0, 1, 2],
    slot: "空闲",
    gate: true,
    order: [0, 4],
  },
  {
    label: "单发落地",
    pack: false,
    landed: [0, 2],
    slot: "空闲",
    gate: true,
    order: [0, 2],
  },
  {
    label: "组合失败",
    pack: true,
    landed: [0],
    slot: "空闲",
    gate: false,
    order: [0],
  },
];
export function example(keys: string, step: number): Board {
  const { pack, landed, slot, gate, order } = snapshots[step];
  const [b, a, c, d] = keys;
  const members = [a, c];
  const tiles: Tile[] = [];
  const edges: Wire[] = [
    { from: b, to: d, kind: "dependency" },
    { from: c, to: d, kind: "dependency" },
  ];
  for (const [row, id] of Array.from(keys).entries()) {
    const done = landed.includes(row);
    const last = id === d;
    const shared = pack && members.includes(id);
    const title = last
      ? gate
        ? "前置已满足"
        : `等 ${c} 落地`
      : done
        ? "已落地"
        : "待发车";
    const pair = members.join(" + ");
    tiles.push({
      key: id,
      lane: 0,
      row,
      title: `工单 ${id}`,
      status: title,
      tone: done ? "done" : last && !gate ? "wait" : "idle",
      sources: [id],
      detail: last
        ? `只等 ${b} 和 ${c} 落地；${a} 与 M 都不是前置。`
        : `工单 ${id} · 独立热测`,
    });
    tiles.push({
      key: `heat:${id}`,
      lane: 1,
      row,
      title: `${id} · 热测`,
      status: last ? (gate ? "验证中" : "等待前驱") : "热测通过",
      sources: [id],
      tone: last ? (gate ? "busy" : "idle") : "done",
      identity: last && !gate ? undefined : `HT-${id}`,
      detail: "evolis-development · 独立 Release，禁止合包",
    });
    edges.push({ from: id, to: `heat:${id}`, kind: "flow" });
    if (shared) {
      edges.push({ from: `heat:${id}`, to: "pack", kind: "member" });
      continue;
    }
    tiles.push({
      key: `dev:${id}`,
      lane: 3,
      row,
      title: `${id} · 单发`,
      status: done ? "已落地" : last ? "未创建" : "等待发车",
      sources: [id],
      tone: done ? "done" : "idle",
      identity: done ? `DEV-${id}` : undefined,
      detail: "evolis-release-promote · 独立晋级",
    });
    edges.push({ from: `heat:${id}`, to: `dev:${id}`, kind: "flow" });
    if (pack && last) {
      tiles.push({
        key: "pack",
        lane: 2,
        row: 1.5,
        title: `M · ${pair}`,
        sources: members,
        status:
          step === 4
            ? "集成热测失败"
            : step === 0
              ? "集成热测中"
              : "集成热测通过",
        tone: step === 4 ? "error" : step === 0 ? "busy" : "done",
        identity: "PK-M",
        detail: `evolis-train-pack · 同一 Run 执行归并及集成热测。来源 HT-${a}、HT-${c}，非工单前驱。`,
      });
      tiles.push({
        key: "send",
        lane: 3,
        row: 1.5,
        title: `${pair} · 共享`,
        sources: members,
        status: step === 2 ? "已落地" : step === 1 ? "晋级中" : "未创建",
        tone: step === 2 ? "done" : step === 1 ? "busy" : "idle",
        identity: step === 2 || step === 1 ? "DEV-M" : undefined,
        detail: `evolis-release-promote · 共享一次晋级，按 ${pair} 来源分别回写。`,
      });
      edges.push({ from: "pack", to: "send", kind: "flow" });
    }
  }
  return {
    origin: "simulation",
    slot,
    tiles,
    edges,
    sequence: order.map((i) => (i === 4 ? `M (${a} + ${c})` : keys[i])),
  };
}
