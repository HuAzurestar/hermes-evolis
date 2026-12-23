import type { operations } from "../api.js";
import { apiRoot, type ReadJson } from "./request.js";

type Graph = ReadJson<operations["getTrainGraph"]>;
type Config = ReadJson<operations["getTrainConfig"]>;
type Input<K extends "editTrainGraph" | "setTrainPause" | "setTrainConfig"> =
  operations[K]["requestBody"]["content"]["application/json"];
export type Edit =
  | Extract<
      Input<"editTrainGraph">,
      { action: "dep" | "add" | "plan" | "attach" | "remove" | "replace" }
    >
  | Input<"setTrainPause">
  | (Input<"setTrainConfig"> & { action: "config" });

const target = "develop";
export function matches(edit: Edit, view: Graph | Config) {
  if (edit.action === "config")
    return "max_pack_size" in view && view.max_pack_size === edit.max_pack_size;
  if (edit.action === "remove")
    return (
      "dag" in view &&
      !view.dag.nodes.some(
        (n) => n.run_id === edit.run_id || n.after.includes(edit.run_id),
      )
    );
  if (edit.action === "replace")
    return (
      "dag" in view &&
      view.dag.nodes.some(
        (n) => n.run_id === edit.run_id && n.lifecycle === "replaced",
      ) &&
      view.dag.nodes.some(
        (n) =>
          n.run_id === edit.replacement && n.source_run_id === edit.replacement,
      )
    );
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
