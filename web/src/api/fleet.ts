import { queryOptions } from "@tanstack/react-query";
import type { components, operations } from "../api.js";
import { apiRoot, read, DashboardReadError } from "./request.js";

type Schema = components["schemas"];
export type Entry = Schema["FleetEntry"];
export type Car = Schema["FleetNode"];
export type Source = Schema["SourceItem"];
export type Command =
  operations["controlTrainFleet"]["requestBody"]["content"]["application/json"];
export type Settings = Pick<Entry, "name" | "target" | "projects" | "profiles">;
export type Search = {
  project?: string;
  issue?: string;
  keyword?: string;
  cursor?: string;
};
export const uuid = /^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
export const runId = /^[a-f0-9]{32}$/;
const digest = /^[a-f0-9]{64}$/;
export const repository = "HuAzurestar/hermes-evolis";

// Literal discriminators are not runtime guarantees at the JSON boundary.
function wire(value: unknown, expected: string) {
  return value === expected;
}
export async function fleet(profile: string, signal?: AbortSignal) {
  const view = await read<Schema["FleetView"]>(
    profile,
    "/train/fleet",
    {},
    signal,
  );
  if (
    !wire(view.repository, repository) ||
    !Array.isArray(view.trains) ||
    new Set(view.trains.map((t) => t.train_id)).size !== view.trains.length ||
    !view.trains.every(
      (t) =>
        (runId.test(t.train_id) ||
          ["default-main", "default-develop"].includes(t.train_id)) &&
        Number.isSafeInteger(t.revision) &&
        t.revision >= 0 &&
        typeof t.paused === "boolean" &&
        typeof t.legacy === "boolean" &&
        Array.isArray(t.projects) &&
        Array.isArray(t.profiles) &&
        Array.isArray(t.ready) &&
        Array.isArray(t.batches) &&
        Array.isArray(t.nodes) &&
        t.nodes.every(
          (n) =>
            typeof n.run_id === "string" &&
            Array.isArray(n.after) &&
            Array.isArray(n.blocked_by),
        ),
    )
  )
    throw new Error("Invalid fleet");
  return view.trains;
}
export function trainQuery(profile: string) {
  return queryOptions({
    queryKey: [profile, "train", "fleet"],
    queryFn: ({ signal }) => fleet(profile, signal),
    retry: false,
    staleTime: 1000,
    refetchOnWindowFocus: false,
  });
}
export async function sources(
  profile: string,
  filters: Search,
  signal: AbortSignal,
) {
  const result = await read<Schema["SourcePage"]>(
    profile,
    "/train/sources",
    { ...filters, limit: 5 },
    signal,
  );
  if (
    !wire(result.capabilities.search_scope, "profile") ||
    !result.capabilities.revalidate ||
    !digest.test(result.source_version) ||
    (result.next_cursor !== null && !digest.test(result.next_cursor)) ||
    !result.items.every(
      (i) =>
        wire(i.kind, "run") &&
        wire(i.repository, repository) &&
        runId.test(i.run_id) &&
        digest.test(i.version) &&
        uuid.test(i.project_id),
    )
  )
    throw new Error("Invalid source page");
  return result;
}

export async function submitFleet(
  profile: string,
  csrf: string,
  change: Command,
) {
  if (!csrf) throw new DashboardReadError(403);
  const response = await fetch(`${apiRoot(profile)}/train/fleet`, {
    method: "POST",
    mode: "same-origin",
    credentials: "same-origin",
    cache: "no-store",
    redirect: "error",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      "X-Evolis-CSRF": csrf,
    },
    body: JSON.stringify(change),
  });
  if (
    response.status !== 200 ||
    !/^application\/json(?:;|$)/i.test(
      response.headers.get("content-type") ?? "",
    )
  )
    throw new DashboardReadError(response.status);
  const receipt = (await response.json()) as Schema["FleetReceipt"];
  if (
    receipt.action !== change.action ||
    receipt.operation_id !== change.idempotency_key ||
    receipt.revision !== change.expected_revision + 1 ||
    (change.action === "create"
      ? !runId.test(receipt.train_id)
      : receipt.train_id !== change.train_id)
  )
    throw new Error("Invalid receipt");
  return receipt;
}
