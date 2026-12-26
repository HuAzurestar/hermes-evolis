import type { Car } from "../../api/fleet.js";
import type { components } from "../../api.js";

// UI projection only. No proposed POLA-246 fields are sent to v1.
type Schema = components["schemas"];
export type Graph = Schema["TrainGraph"];
export type Plan = Schema["TrainPlan"];
export type Lane = 0 | 1 | 2 | 3;
export type Tone = "done" | "busy" | "wait" | "idle" | "error";
export interface Tile {
  key: string;
  lane: Lane;
  row: number;
  title: string;
  status: string;
  tone: Tone;
  sources: string[];
  detail: string;
  identity?: string;
}
export interface Wire {
  from: string;
  to: string;
  kind: "dependency" | "member" | "flow";
}
export interface Board {
  origin: "live" | "simulation";
  tiles: Tile[];
  edges: Wire[];
  sequence: string[] | null;
  slot: string | null;
}
export const life: Record<Schema["TrainDAGNode"]["lifecycle"], [string, Tone]> =
  {
    not_created: ["未创建", "idle"],
    missing_run: ["来源缺失", "error"],
    running: ["运行中", "busy"],
    awaiting_pin: ["等待固定版本", "wait"],
    failed: ["失败", "error"],
    cancelled: ["已取消", "idle"],
    ready_to_board: ["就绪待上车", "busy"],
    waiting_for_predecessors: ["等待前驱", "wait"],
    landed: ["已落地", "done"],
    ejected: ["已隔离", "error"],
    replaced: ["已替换", "idle"],
  };
export function short(id: string) {
  return id.slice(0, 8);
}
export function liveBoard(graph: Graph, plan: Plan | null): Board {
  const tiles: Tile[] = [];
  const edges: Wire[] = [];
  const pins = new Map(graph.nodes.map((n) => [n.run_id, n]));
  const rows = new Map(graph.dag.nodes.map((n, i) => [n.run_id, i]));
  const eligible = new Set(graph.dag.startable);
  graph.dag.nodes.forEach((n, row) => {
    const id = n.run_id;
    const sources = [id];
    const pin = pins.get(id);
    const [status, tone] = life[n.lifecycle];
    const wait = n.unlanded_predecessors.map(short).join("、");
    const gate = eligible.has(id)
      ? "可启动 · 未创建"
      : wait
        ? `等待 ${wait}`
        : status;
    tiles.push({
      key: id,
      lane: 0,
      row,
      title: short(id),
      sources,
      status: gate,
      tone: wait ? "wait" : tone,
      identity: id,
      detail: `${n.source_run_id ? "来源 Run" : "计划节点"} · 优先级 ${n.priority}${n.no_pack ? " · no_pack" : ""}。工单映射未接入。`,
    });
    for (const from of n.after)
      edges.push({ from, to: id, kind: "dependency" });
    tiles.push({
      key: `heat:${id}`,
      lane: 1,
      row,
      title: pin?.fixed_tag ? "固定产物" : "热测",
      sources,
      status: pin?.fixed_tag ?? "未接入",
      tone: pin?.fixed_tag ? "done" : "idle",
      identity: pin?.head_sha ?? undefined,
      detail: `${pin?.branch ?? "无固定分支"} · ${pin?.fixed_tag ?? "暂无固定标签"}。热测工作流进度未接入。`,
    });
    edges.push({ from: id, to: `heat:${id}`, kind: "flow" });
    tiles.push({
      key: `dev:${id}`,
      lane: 3,
      row,
      title: short(id),
      sources,
      status,
      tone,
      identity: n.workflow_id,
      detail: "服务端节点状态。请在「执行核对」查看来源与回执缺口。",
    });
  });
  // Use backend group membership verbatim. No sorting, eligibility or dispatch decisions.
  plan?.assembly.batches.forEach((batch, index) => {
    const sources = batch.cars.map((c) => c.run_id);
    const row = rows.get(sources[0]);
    if (row === undefined || !sources.length) return;
    const key = `batch:${sources.join(":")}`;
    const pack = sources.length > 1;
    if (!pack) {
      edges.push({
        from: `heat:${sources[0]}`,
        to: `dev:${sources[0]}`,
        kind: "flow",
      });
      return;
    }
    tiles.push({
      key,
      lane: 2,
      row,
      sources,
      title: `批次 ${index + 1} · ${sources.length} 项候选`,
      status: batch.can_prepack ? "可预合 · 仅预演" : "预合受阻 · 仅预演",
      tone: batch.can_prepack ? "idle" : "wait",
      detail: `服务端分批 · ${sources.map(short).join(" + ")}。归并与集成热测共用一个节点，不代表已合包。`,
    });
    for (const id of sources) {
      edges.push(
        { from: `heat:${id}`, to: key, kind: "member" },
        { from: key, to: `dev:${id}`, kind: "member" },
      );
    }
  });
  return { origin: "live", tiles, edges, sequence: null, slot: null };
}

// Keep history available for deep links and dependency edits on the original entry.
export function isArchived(node: Car) {
  if (node.group === "history" || node.group === "active")
    return node.group === "history";
  return (
    node.status === "landed" ||
    node.status === "replaced" ||
    node.status === "ejected"
  );
}

export function partitionTrain(nodes: readonly Car[]) {
  const active: Car[] = [];
  const archive: Car[] = [];
  for (const node of nodes) {
    (isArchived(node) ? archive : active).push(node);
  }
  // Legacy fleet-only responses have no archive classification. Keep a
  // completed train inspectable when it has no current work.
  const current =
    active.length || archive.some((n) => n.group === "history")
      ? active
      : archive;
  return { active, archive, current };
}
