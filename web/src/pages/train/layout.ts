import { partitionTrain } from "./projection.js";
import type { Entry, Car } from "../../api/fleet.js";

// A target lock alone is never proof that this train owns a dispatch.
export function receiptFor(train: Entry, id: string) {
  const r = train.dispatch_receipt;
  return train.legacy &&
    r?.target === train.target &&
    r.source_run_ids.includes(id)
    ? r
    : undefined;
}
export function dispatchStatus(
  receipt: NonNullable<Entry["dispatch_receipt"]>,
) {
  return {
    reserved: "已预留",
    promotion_bound: "已绑定晋级",
    released: "已释放",
    completed: "已落地",
    post_smoke_failed: "冒烟失败",
    rollback_reconciled: "已回滚",
  }[receipt.status];
}
export function receiptLabel(train: Entry, node: Car) {
  const receipt = receiptFor(train, node.run_id);
  if (receipt) {
    return `${dispatchStatus(receipt)} · ${receipt.version} · ${receipt.pack_id}`;
  }
  return node.status === "landed" && node.landing_sha
    ? `已落地 · ${node.landing_sha}`
    : "";
}
// Preserve historical groups after the scheduler removes landed cars from the plan.
export function groups(
  train: Entry,
  view: "current" | "archive" | "all" = "current",
) {
  const { current, archive } = partitionTrain(train.nodes);
  const nodes =
    view === "archive" ? archive : view === "all" ? train.nodes : current;
  const left = new Map(nodes.map((n) => [n.run_id, n]));
  const result: Car[][] = [];
  const receipt = train.legacy ? train.dispatch_receipt : null;
  const locked =
    receipt && receipt.status !== "released" && receipt.target === train.target;
  const batches = locked
    ? [receipt.source_run_ids, ...train.batches]
    : train.batches;
  for (const ids of batches) {
    const members: Car[] = [];
    for (const id of ids) {
      const node = left.get(id);
      if (node) {
        members.push(node);
        left.delete(id);
      }
    }
    if (members.length) result.push(members);
  }
  const landed = new Map<string, Car[]>();
  for (const n of left.values()) {
    if (n.status !== "landed" || !n.promotion_run_id || !n.landing_sha) {
      result.push([n]);
      continue;
    }
    const key = JSON.stringify([n.promotion_run_id, n.landing_sha]);
    const batch = landed.get(key);
    if (batch) batch.push(n);
    else {
      const pair = [n];
      landed.set(key, pair);
      result.push(pair);
    }
  }
  return result;
}
export function graph(nodes: Car[]) {
  // Validate every edge for the editor, even those hidden on the active canvas.
  const { current, archive } = partitionTrain(nodes);
  const hidden = new Set(
    current === archive ? [] : archive.map((n) => n.run_id),
  );
  const remaining = new Map(nodes.map((n) => [n.run_id, n.after.length]));
  const children = new Map<string, Car[]>();
  for (const n of nodes)
    for (const parent of n.after) {
      const list = children.get(parent) ?? [];
      list.push(n);
      children.set(parent, list);
    }
  const points = new Map<string, { x: number; y: number }>();
  let layer = nodes.filter((n) => !n.after.length),
    depth = 0,
    height = 0;
  while (layer.length) {
    const next: Car[] = [];
    let visible = 0;
    for (const node of layer) {
      if (!hidden.has(node.run_id)) {
        points.set(node.run_id, { x: 26 + depth * 322, y: 16 + visible * 96 });
        visible++;
      }
      remaining.delete(node.run_id);
      for (const child of children.get(node.run_id) ?? []) {
        const count = (remaining.get(child.run_id) ?? 0) - 1;
        remaining.set(child.run_id, count);
        if (!count) next.push(child);
      }
    }
    height = Math.max(height, visible * 96 + 16);
    if (visible) depth++;
    layer = next;
  }
  return {
    points,
    children,
    width: Math.max(900, depth * 322 - 66),
    height: Math.max(400, height),
    depth,
    valid: remaining.size === 0 && points.size + hidden.size === nodes.length,
  };
}
export function state(n: Car) {
  return {
    pending: "待热测",
    completed: "热测完成",
    landed: "已落地",
    ejected: "已移出",
    replaced: "已替换",
  }[n.status];
}
export function blocked(n: Car) {
  return (
    n.group !== "history" && (n.blocked_by.length > 0 || n.status === "ejected")
  );
}
