import type { Entry, Car } from "../../api/fleet.js";

// Batches describe a plan, never a reservation or a landed package.
export function groups(train: Entry) {
  const left = new Map(train.nodes.map((n) => [n.run_id, n]));
  const result: Car[][] = [];
  for (const ids of train.batches) {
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
  for (const n of left.values()) result.push([n]);
  return result;
}
export function graph(nodes: Car[]) {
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
    layer.forEach((node, index) => {
      points.set(node.run_id, { x: 26 + depth * 322, y: 16 + index * 96 });
      for (const child of children.get(node.run_id) ?? []) {
        const count = (remaining.get(child.run_id) ?? 0) - 1;
        remaining.set(child.run_id, count);
        if (!count) next.push(child);
      }
    });
    height = Math.max(height, layer.length * 96 + 16);
    depth++;
    layer = next;
  }
  return {
    points,
    children,
    width: Math.max(900, depth * 322 - 66),
    height: Math.max(400, height),
    depth,
    valid: points.size === nodes.length,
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
  return n.blocked_by.length > 0 || n.status === "ejected";
}
