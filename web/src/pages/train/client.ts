import { matches, type Edit } from "../../api/train.js";
export type { Edit } from "../../api/train.js";
import { life } from "./projection.js";
import type { operations } from "../../api.js";
import type { TrainRun } from "./types.js";
import { read, runPath, type ReadJson } from "../../api/request.js";

export type Graph = ReadJson<operations["getTrainGraph"]>;
export type Plan = ReadJson<operations["getTrainPlan"]>;
type Config = ReadJson<operations["getTrainConfig"]>;
export type Node = Graph["dag"]["nodes"][number];
const target = "develop";

// Degrade older or partial projections to unavailable panels, not empty queues.
function isId(id: unknown) {
  return typeof id === "string" && /^[a-f0-9]{32}$/.test(id);
}
// v1 uses the same exact key in nodes and dag.nodes. Never match on a
// branch, a time, an array position or a shortened display ID.
function pairedNodes(nodes: Graph["nodes"], dag: Node[]) {
  const byId = new Map(nodes.map((n) => [n.run_id, n]));
  if (byId.size !== nodes.length || nodes.length !== dag.length) return false;
  for (const node of dag) {
    const pin = byId.get(node.run_id);
    if (
      !pin ||
      (pin.status === "landed") !== (node.lifecycle === "landed") ||
      (node.source_run_id !== null && node.source_run_id !== node.run_id) ||
      (node.lifecycle === "landed" && !node.source_run_id)
    )
      return false;
    byId.delete(node.run_id);
  }
  return true;
}
function isObject(value: unknown) {
  return value !== null && typeof value === "object";
}
function hasDag(graph: Partial<Graph>) {
  return (
    Array.isArray(graph.nodes) &&
    graph.nodes.every(
      (n) =>
        isObject(n) &&
        isId(n.run_id) &&
        Array.isArray(n.after) &&
        n.after.every(isId) &&
        ["pending", "completed", "landed", "ejected", "replaced"].includes(
          n.status,
        ) &&
        (n.head_sha === null ||
          (typeof n.head_sha === "string" &&
            /^[a-f0-9]{40}$/.test(n.head_sha))) &&
        (n.fixed_tag === null || typeof n.fixed_tag === "string") &&
        (n.branch === null || typeof n.branch === "string"),
    ) &&
    Array.isArray(graph.dag?.startable) &&
    graph.dag.startable.every(isId) &&
    Array.isArray(graph.dag.nodes) &&
    graph.dag.nodes.every(
      (n) =>
        isObject(n) &&
        isId(n.run_id) &&
        (n.source_run_id === null || isId(n.source_run_id)) &&
        typeof n.lifecycle === "string" &&
        Object.prototype.hasOwnProperty.call(life, n.lifecycle) &&
        typeof n.no_pack === "boolean" &&
        [
          n.after,
          n.downstream,
          n.admission_wait_for,
          n.unlanded_predecessors,
        ].every((list) => Array.isArray(list) && list.every(isId)),
    ) &&
    pairedNodes(graph.nodes, graph.dag.nodes)
  );
}
function hasAssembly(plan: Partial<Plan>) {
  return (
    Array.isArray(plan.batches) &&
    plan.batches.every((ids) => Array.isArray(ids) && ids.every(isId)) &&
    Array.isArray(plan.assembly?.batches) &&
    plan.assembly.batches.every(
      (batch) =>
        typeof batch.can_prepack === "boolean" &&
        Array.isArray(batch.cars) &&
        batch.cars.length > 0 &&
        batch.cars.every(
          (c) =>
            isId(c.run_id) &&
            typeof c.head_sha === "string" &&
            typeof c.fixed_tag === "string",
        ) &&
        Array.isArray(batch.waiting_for_landing) &&
        (!batch.split || Array.isArray(batch.split.related_run_ids)),
    )
  );
}
function reader(profile: string, signal?: AbortSignal) {
  return <T extends Omit<Config, "max_pack_size">>(leaf: string) =>
    read<T | null>(profile, `/train/${leaf}`, { target }, signal).then(
      (value) =>
        value &&
        value.target === target &&
        Number.isSafeInteger(value.revision) &&
        value.revision >= 0 &&
        typeof value.paused === "boolean" &&
        typeof value.pause_reason === "string"
          ? value
          : null,
      () => null,
    );
}
export async function previewGraph(profile: string, signal?: AbortSignal) {
  const view = await reader(profile, signal)<Graph>("graph");
  return view && hasDag(view) ? view : null;
}
export async function snapshot(
  profile: string,
  signal?: AbortSignal,
  preview?: (graph: Graph) => void,
) {
  const get = reader(profile, signal);
  // Give the first read-only projection priority over the heavier plan on
  // initial navigation. On writes/refetches a coherent snapshot is required.
  const first = previewGraph(profile, signal).then((view) => {
    if (view && !signal?.aborted) preview?.(view);
    return view;
  });
  if (preview) await first;
  signal?.throwIfAborted();
  const [graph, queue, plan, config] = await Promise.all([
    first,
    get<ReadJson<operations["getTrainQueue"]>>("queue"),
    get<Plan>("plan"),
    get<Config>("config"),
  ]);
  return {
    graph,
    queue:
      queue &&
      Array.isArray(queue.ready) &&
      queue.ready.every(isId) &&
      Array.isArray(queue.blocked) &&
      queue.blocked.every(
        (item) =>
          isId(item.run_id) &&
          Array.isArray(item.wait_for) &&
          item.wait_for.every(isId),
      )
        ? queue
        : null,
    plan: plan && hasAssembly(plan) ? plan : null,
    config: config && Number.isInteger(config.max_pack_size) ? config : null,
  };
}
export type Snapshot = Awaited<ReturnType<typeof snapshot>>;
export function coherent({ graph, queue, plan, config }: Snapshot) {
  return (
    !!config &&
    [graph, queue, plan].every(
      (view) =>
        view?.revision === config.revision &&
        view.paused === config.paused &&
        view.pause_reason === config.pause_reason,
    )
  );
}

export async function reconcile(
  edit: Edit,
  write: () => Promise<number | "conflict" | "unavailable" | null>,
  refresh: () => Promise<Snapshot>,
) {
  const result = await write().catch(() => null);
  const latest = await refresh().catch(() => null);
  const view = "run_id" in edit ? latest?.graph : latest?.config;
  const verified =
    latest &&
    coherent(latest) &&
    view &&
    view.revision === result &&
    matches(edit, view);
  const message =
    result === "conflict"
      ? "Revision conflict. Review current data before confirming again."
      : result === "unavailable"
        ? "Operation unavailable. Check operator access and reload."
        : verified
          ? `Verified at revision ${view.revision}.`
          : "Change not verified. Check current state before another edit.";
  return { message, denied: result === "unavailable" };
}

// Workbench rows are paginated. Resolve only missing IDs from the visible
// train, with bounded concurrency and no writes to the global Runs cache.
export async function readTrainRuns(
  profile: string,
  ids: readonly string[],
  signal: AbortSignal,
) {
  const pending = Array.from(new Set(ids.filter(isId))).reverse();
  const rows: TrainRun[] = [];
  async function worker() {
    while (pending.length) {
      signal.throwIfAborted();
      const id = pending.pop();
      if (!id) return;
      const run = await read<ReadJson<operations["getRun"]>>(
        profile,
        runPath(id),
        undefined,
        signal,
      ).catch(() => null);
      signal.throwIfAborted();
      if (run?.run_id === id) rows.push(run);
    }
  }
  await Promise.all(
    Array.from({ length: Math.min(4, pending.length) }, worker),
  );
  return rows;
}
