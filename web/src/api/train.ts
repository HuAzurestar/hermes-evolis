import type { operations } from "../api.js";
import { apiRoot, read, type ReadJson } from "./request.js";

export type Graph = ReadJson<operations["getTrainGraph"]>;
export type Plan = ReadJson<operations["getTrainPlan"]>;
type Config = ReadJson<operations["getTrainConfig"]>;
export type Node = Graph["dag"]["nodes"][number];
type Input<K extends "editTrainGraph" | "setTrainPause" | "setTrainConfig"> =
  operations[K]["requestBody"]["content"]["application/json"];
export type Edit =
  | Extract<
      Input<"editTrainGraph">,
      { action: "dep" | "add" | "plan" | "attach" }
    >
  | Input<"setTrainPause">
  | (Input<"setTrainConfig"> & { action: "config" });

const target = "develop";

// Degrade older or partial projections to unavailable panels, not empty queues.
function isId(id: unknown) {
  return typeof id === "string" && /^[a-f0-9]{32}$/.test(id);
}
function hasDag(graph: Partial<Graph>) {
  return (
    Array.isArray(graph.nodes) &&
    graph.nodes.every(
      (n) => isId(n.run_id) && Array.isArray(n.after) && n.after.every(isId),
    ) &&
    Array.isArray(graph.dag?.startable) &&
    Array.isArray(graph.dag.nodes) &&
    graph.dag.nodes.every(
      (n) =>
        isId(n.run_id) &&
        (n.source_run_id === null || isId(n.source_run_id)) &&
        typeof n.lifecycle === "string" &&
        typeof n.no_pack === "boolean" &&
        Array.isArray(n.after) &&
        Array.isArray(n.downstream) &&
        Array.isArray(n.admission_wait_for) &&
        Array.isArray(n.unlanded_predecessors),
    )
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
export async function snapshot(
  profile: string,
  signal?: AbortSignal,
  preview?: (graph: Graph) => void,
) {
  const get = <T extends Omit<Config, "max_pack_size">>(leaf: string) =>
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
  const [graph, queue, plan, config] = await Promise.all([
    get<Graph>("graph").then((view) => {
      if (!view || !hasDag(view)) return null;
      if (!signal?.aborted) preview?.(view);
      return view;
    }),
    get<ReadJson<operations["getTrainQueue"]>>("queue"),
    get<Plan>("plan"),
    get<Config>("config"),
  ]);
  return {
    graph,
    queue:
      queue &&
      Array.isArray(queue.ready) &&
      Array.isArray(queue.blocked) &&
      queue.blocked.every((item) => Array.isArray(item.wait_for))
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

function matches(edit: Edit, view: Graph | Config) {
  if (edit.action === "config")
    return "max_pack_size" in view && view.max_pack_size === edit.max_pack_size;
  if (edit.action === "attach")
    return (
      "dag" in view &&
      !view.dag.nodes.some(
        (n) => n.run_id === edit.run_id || n.after.includes(edit.run_id),
      ) &&
      view.dag.nodes.some(
        (n) =>
          n.run_id === edit.replacement && n.source_run_id === edit.replacement,
      )
    );
  if (edit.action === "plan" || edit.action === "add")
    return (
      "dag" in view &&
      view.dag.nodes.some(
        (n) =>
          n.run_id === edit.run_id &&
          n.priority === edit.priority &&
          n.no_pack === edit.no_pack &&
          (edit.action === "plan"
            ? n.lifecycle === "not_created"
            : n.source_run_id === edit.run_id),
      )
    );
  if (edit.action === "dep")
    return (
      "dag" in view &&
      view.dag.nodes.some(
        (n) => n.run_id === edit.run_id && n.after.includes(edit.after),
      )
    );
  return edit.action === "resume"
    ? !view.paused && !view.pause_reason
    : view.paused && view.pause_reason === edit.reason;
}

export async function submit(profile: string, csrf: string, edit: Edit) {
  if (!csrf) return "unavailable";
  const leaf =
    edit.action === "config"
      ? "config"
      : edit.action === "pause" || edit.action === "resume"
        ? "pause"
        : "graph";
  const body =
    edit.action === "config"
      ? { revision: edit.revision, max_pack_size: edit.max_pack_size }
      : edit;
  const url = new URL(
    `${apiRoot(profile)}/train/${leaf}?target=${target}`,
    window.location.origin,
  );
  const response = await fetch(
    new Request(url, {
      method: "POST",
      credentials: "same-origin",
      mode: "same-origin",
      cache: "no-store",
      redirect: "error",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        "X-Evolis-CSRF": csrf,
      },
      body: JSON.stringify(body),
    }),
  );
  if (response.status === 409) return "conflict";
  if ([403, 404, 405].includes(response.status)) return "unavailable";
  if (
    response.status !== 200 ||
    !/^application\/json(?:;|$)/i.test(
      response.headers.get("content-type") ?? "",
    )
  )
    return null;
  const receipt = (await response.json()) as Graph | Config;
  return typeof receipt.paused === "boolean" &&
    receipt.target === target &&
    receipt.revision === edit.revision + 1 &&
    matches(edit, receipt)
    ? receipt.revision
    : null;
}

export async function reconcile(
  edit: Edit,
  write: () => ReturnType<typeof submit>,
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
