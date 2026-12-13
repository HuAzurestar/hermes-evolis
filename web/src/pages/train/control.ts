import type { operations } from "../../api.js";
import { apiRoot, read, type ReadJson } from "../../api/request.js";

export type Graph = ReadJson<operations["getTrainGraph"]>;
export type Plan = ReadJson<operations["getTrainPlan"]>;
type Config = ReadJson<operations["getTrainConfig"]>;
export type Node = Graph["dag"]["nodes"][number];
type Input<K extends "editTrainGraph" | "setTrainPause"> =
  operations[K]["requestBody"]["content"]["application/json"];
export type Edit =
  Extract<Input<"editTrainGraph">, { action: "dep" }> | Input<"setTrainPause">;
// The shell supplies transport only when the operator API is mounted.
export type Send = (request: Request) => Promise<Response>;

const target = "develop";

// Degrade older or partial projections to unavailable panels, not empty queues.
function hasDag(graph: Partial<Graph>) {
  return (
    Array.isArray(graph.nodes) &&
    Array.isArray(graph.dag?.startable) &&
    Array.isArray(graph.dag.nodes) &&
    graph.dag.nodes.every(
      (n) =>
        typeof n.run_id === "string" &&
        Array.isArray(n.after) &&
        Array.isArray(n.downstream) &&
        Array.isArray(n.admission_wait_for) &&
        Array.isArray(n.unlanded_predecessors),
    )
  );
}
function hasAssembly(plan: Partial<Plan>) {
  return (
    Array.isArray(plan.assembly?.batches) &&
    plan.assembly.batches.every(
      (batch) =>
        typeof batch.can_prepack === "boolean" &&
        Array.isArray(batch.cars) &&
        Array.isArray(batch.waiting_for_landing) &&
        (!batch.split || Array.isArray(batch.split.related_run_ids)),
    )
  );
}
export async function snapshot(profile: string, signal?: AbortSignal) {
  const get = <T extends Omit<Config, "max_pack_size">>(leaf: string) =>
    read<T>(profile, `/train/${leaf}`, { target }, signal).then(
      (value) =>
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
    get<Graph>("graph"),
    get<ReadJson<operations["getTrainQueue"]>>("queue"),
    get<Plan>("plan"),
    get<Config>("config"),
  ]);
  return {
    graph: graph && hasDag(graph) ? graph : null,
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
  if (edit.action === "dep")
    return (
      "dag" in view &&
      view.dag.nodes.some(
        (n) => n.run_id === edit.run_id && n.after.includes(edit.after),
      )
    );
  return edit.action === "resume"
    ? !view.paused
    : view.paused && view.pause_reason === edit.reason;
}

export async function submit(
  profile: string,
  csrf: string,
  send: Send,
  edit: Edit,
) {
  const leaf = edit.action === "dep" ? "graph" : "pause";
  const url = new URL(
    `${apiRoot(profile)}/train/${leaf}?target=${target}`,
    window.location.origin,
  );
  const response = await send(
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
      body: JSON.stringify(edit),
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
  const view = edit.action === "dep" ? latest?.graph : latest?.config;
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
