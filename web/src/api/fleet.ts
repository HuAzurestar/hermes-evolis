import { queryOptions } from "@tanstack/react-query";
import type { components, operations } from "../api.js";
import { apiRoot, read, DashboardReadError } from "./request.js";

type Schema = components["schemas"];
type FleetDetails = Schema["OverviewEntry"];
export type Car = Omit<Schema["FleetNode"], "automatic_stage" | "pack_run_id"> &
  Partial<Pick<Schema["FleetNode"], "automatic_stage" | "pack_run_id">> &
  Partial<Omit<Schema["OverviewNode"], "run_id" | "status">>;
export type Entry = Omit<Schema["FleetEntry"], "nodes"> &
  Partial<Omit<FleetDetails, "nodes">> & { nodes: Car[] };
export type Source = Schema["SourceItem"];
export type Catalog = Schema["Catalog"];
export type Workspace = Schema["Workspace"];
export type Candidate = Schema["Pick"];
export type Discovery = Schema["Query"];
export type Workflow = Schema["DraftIssue"]["workflow"];
export type DraftCommand =
  operations["editTrainDraft"]["requestBody"]["content"]["application/json"];
export type Command =
  | DraftCommand
  | operations["controlTrainFleet"]["requestBody"]["content"]["application/json"];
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
export async function detailedFleet(
  profile: string,
  signal: AbortSignal,
): Promise<Entry[]> {
  const rows = await fleet(profile, signal);
  if (!rows.length) return rows;
  // The operator-only overview must never replace the authoritative queue keys.
  const overview = await read<Schema["Overview"]>(
    profile,
    "/train/overview",
    { group: "all", limit: 30 },
    signal,
  ).catch(() => null);
  signal.throwIfAborted();
  if (
    !overview ||
    !Array.isArray(overview.trains) ||
    overview.repository !== repository
  )
    return rows;
  return rows.map((row) => {
    const details = overview.trains.find(
      (t) =>
        t.train_id === row.train_id &&
        t.revision === row.revision &&
        t.target === row.target,
    );
    if (!details || !Array.isArray(details.nodes)) return row;
    const nodes = new Map(details.nodes.map((n) => [n.run_id ?? n.node_id, n]));
    return {
      ...row,
      recent: details.recent,
      associations: details.associations,
      no_pack: details.no_pack,
      blockers: details.blockers,
      nodes: row.nodes.map((n) => {
        const extra = nodes.get(n.run_id);
        return extra?.status === n.status ? { ...extra, ...n } : n;
      }),
    };
  });
}
export function trainQuery(profile: string) {
  return queryOptions({
    queryKey: [profile, "train", "fleet"],
    queryFn: ({ signal }) => detailedFleet(profile, signal),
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

export async function catalog(
  profile: string,
  scope: Workspace | null,
  signal: AbortSignal,
) {
  const result = await read<Catalog>(
    profile,
    "/train/catalog",
    { ...scope },
    signal,
  );
  if (
    !Array.isArray(result.projects) ||
    !Array.isArray(result.profiles) ||
    !result.projects.every(
      (p) => uuid.test(p.project_id) && typeof p.name === "string",
    ) ||
    !Object.values(result.repositories).every(
      (branches) =>
        Array.isArray(branches) &&
        branches.every((b) => wire(b, "develop") || wire(b, "main")),
    ) ||
    (scope &&
      (result.workspace?.workspace_id !== scope.workspace_id ||
        result.workspace.connection !== scope.connection))
  )
    throw new Error("Invalid train catalog");
  return result;
}

export async function pick(
  profile: string,
  query: Discovery,
  signal: AbortSignal,
) {
  const {
    workspace,
    project_id,
    repository,
    hot_only,
    cursor,
    keyword,
    kind,
    limit,
  } = query;
  const result = await read<Schema["Page"]>(
    profile,
    "/train/pick",
    {
      ...workspace,
      kind,
      limit,
      keyword: keyword || undefined,
      cursor: cursor || undefined,
      repository: repository ?? undefined,
      project_id: project_id ?? undefined,
      hot_only: hot_only ? "true" : undefined,
    },
    signal,
  );
  if (
    !result.revalidate ||
    !Array.isArray(result.items) ||
    result.items.length > limit ||
    (result.next_cursor !== null &&
      (typeof result.next_cursor !== "string" ||
        !result.next_cursor ||
        result.next_cursor === cursor)) ||
    new Set(result.items.map((i) => i.key)).size !== result.items.length ||
    !result.items.every(
      (i) =>
        i.kind === kind &&
        i.native_id &&
        i.scope &&
        typeof i.title === "string" &&
        typeof i.number === "string" &&
        digest.test(i.key) &&
        digest.test(i.version) &&
        (!workspace || i.scope === workspace.workspace_id) &&
        (!repository || i.scope === repository) &&
        (!project_id || i.project_id === project_id) &&
        (kind !== "run" || runId.test(i.native_id)),
    )
  )
    throw new Error("Invalid train picker page");
  return result;
}

export async function submitFleet(
  profile: string,
  csrf: string,
  change: Command,
) {
  if (!csrf) throw new DashboardReadError(403);
  const endpoint = ["associate", "declare", "bind", "packing"].includes(
    change.action,
  )
    ? "draft"
    : "fleet";
  const response = await fetch(`${apiRoot(profile)}/train/${endpoint}`, {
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
