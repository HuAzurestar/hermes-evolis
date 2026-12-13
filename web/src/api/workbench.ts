import type { operations } from "../api.js";
import {
  apiRoot,
  DashboardReadError,
  read,
  readJson,
  runPath,
  type ReadJson,
} from "./request.js";

type ListParams = operations["listRuns"]["parameters"]["query"];

type RunList = operations["listRuns"];
const liteMedia = "application/vnd.evolis.run-lite+json";
export const listRunsLite = (
  profile: string,
  query: Omit<NonNullable<ListParams>, "view"> = {},
) =>
  readJson<RunList["responses"][200]["content"][typeof liteMedia]>(
    `${apiRoot(profile)}/runs`,
    { ...query, view: "lite" },
    liteMedia,
  );

export const getRunSummary = (
  profile: string,
  runId: string,
  signal?: AbortSignal,
) =>
  read<ReadJson<operations["getRunSummary"]>>(
    profile,
    `${runPath(runId)}/summary`,
    undefined,
    signal,
  );
export const getRunMilestones = (
  profile: string,
  runId: string,
  query: operations["getRunMilestones"]["parameters"]["query"],
) =>
  read<ReadJson<operations["getRunMilestones"]>>(
    profile,
    `${runPath(runId)}/milestones`,
    query,
  );

function blobPath(runId: string, blobId: string) {
  if (!/^[a-f0-9]{64}$/.test(blobId))
    throw new Error("Invalid blob reference.");
  return `${runPath(runId)}/blobs/${blobId}`;
}
export const getBlobPreview = (
  profile: string,
  runId: string,
  blobId: string,
) =>
  read<ReadJson<operations["getRunBlobPreview"]>>(
    profile,
    `${blobPath(runId, blobId)}/preview`,
  );

// One explicit user action per chunk. Never buffer an unbounded original in JS.
export async function downloadBlobPart(
  profile: string,
  runId: string,
  blobId: string,
  offset: number,
  length: number,
) {
  const response = await fetch(
    `${apiRoot(profile)}${blobPath(runId, blobId)}/content?${new URLSearchParams({ offset: String(offset), limit: String(Math.max(1, length)) })}`,
    {
      headers: { "X-Evolis-Blob-Action": "download" },
      credentials: "same-origin",
      redirect: "error",
      cache: "no-store",
    },
  );
  if (
    (response.status !== 200 && response.status !== 206) ||
    response.headers.get("content-type") !== "application/octet-stream" ||
    response.headers.get("content-length") !== String(length) ||
    (response.status === 206 &&
      !response.headers
        .get("content-range")
        ?.startsWith(
          `bytes ${String(offset)}-${String(offset + length - 1)}/`,
        )) ||
    (response.status === 200 && offset !== 0)
  ) {
    await response.body?.cancel();
    throw new DashboardReadError(response.status);
  }
  return response.blob();
}

type InsightOperation = operations["getInsights"];
export type InsightQuery = NonNullable<InsightOperation["parameters"]["query"]>;
const rollupMedia = "application/vnd.evolis.daily-insights+json";
const hotspotMedia = "application/vnd.evolis.hotspot-runs+json";
export const getDailyRollups = (
  profile: string,
  query: Pick<
    InsightQuery,
    "window" | "dim" | "workflow_id" | "evolis_version"
  >,
) =>
  readJson<InsightOperation["responses"][200]["content"][typeof rollupMedia]>(
    `${apiRoot(profile)}/insights`,
    { ...query, view: "rollups" },
    rollupMedia,
  );
export const getHotspotRuns = (
  profile: string,
  query: Pick<
    InsightQuery,
    | "window"
    | "repository"
    | "workflow_id"
    | "task"
    | "subtype"
    | "cursor"
    | "since"
    | "until"
  >,
) =>
  readJson<InsightOperation["responses"][200]["content"][typeof hotspotMedia]>(
    `${apiRoot(profile)}/insights`,
    { ...query, view: "hotspot" },
    hotspotMedia,
  );
export const getInventory = (profile: string) =>
  read<ReadJson<operations["getExtensions"]>>(profile, "/extensions");
export const getProviders = (profile: string) =>
  read<ReadJson<operations["getIntegrationProviders"]>>(
    profile,
    "/integrations/providers",
  );

type MulticaActions = {
  test: operations["testMulticaConnection"];
  workspaces: operations["discoverMulticaWorkspaces"];
  agents: operations["discoverMulticaAgents"];
};
export async function multicaDiagnostic<K extends keyof MulticaActions>(
  profile: string,
  action: K,
  body: MulticaActions[K]["requestBody"]["content"]["application/json"],
  csrf: string,
): Promise<ReadJson<MulticaActions[K]>> {
  const response = await fetch(
    `${apiRoot(profile)}/integrations/multica/${action}`,
    {
      method: "POST",
      credentials: "same-origin",
      redirect: "error",
      cache: "no-store",
      headers: { "Content-Type": "application/json", "X-Evolis-CSRF": csrf },
      body: JSON.stringify(body),
    },
  );
  if (
    !response.ok ||
    !/^application\/json(?:;|$)/i.test(
      response.headers.get("content-type") ?? "",
    )
  )
    throw new DashboardReadError(response.status);
  return (await response.json()) as ReadJson<MulticaActions[K]>;
}
