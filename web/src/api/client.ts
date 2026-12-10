import type { components, operations } from "../api.js";
import { dashboardBase } from "../route.js";

type Query = Readonly<Record<string, string | number | undefined>>;
type ListParams = operations["listRuns"]["parameters"]["query"];
type ReadJson<
  Op extends {
    responses: { 200: { content: { "application/json": unknown } } };
  },
> = Op["responses"][200]["content"]["application/json"];

export function apiRoot(profile: string) {
  if (!/^[a-z0-9][a-z0-9_-]{0,63}$/.test(profile))
    throw new Error("Invalid Dashboard profile.");
  return `${dashboardBase()}/api/v1/profiles/${profile}`;
}

function runPath(runId: string) {
  if (!/^[a-f0-9]{32}$/.test(runId)) throw new Error("Invalid Run ID.");
  return `/runs/${runId}`;
}

export class DashboardReadError extends Error {
  constructor(readonly status: number) {
    super(`Dashboard API unavailable (HTTP ${String(status)}).`);
  }
}

async function readJson<T>(
  path: string,
  query: Query = {},
  media = "application/json",
): Promise<T> {
  const params = new URLSearchParams();
  for (const [name, value] of Object.entries(query)) {
    if (value !== undefined) params.set(name, String(value));
  }
  const response = await fetch(`${path}${params.size ? `?${params}` : ""}`, {
    headers: { Accept: media },
    credentials: "same-origin",
    redirect: "error",
    cache: "no-store",
  });
  if (
    !response.ok ||
    response.headers
      .get("content-type")
      ?.split(";")[0]
      ?.trim()
      .toLowerCase() !== media
  ) {
    throw new DashboardReadError(response.status);
  }
  return (await response.json()) as T;
}

function read<T>(profile: string, path: string, query?: Query) {
  return readJson<T>(`${apiRoot(profile)}${path}`, query);
}

export const listProfiles = (current: string) =>
  readJson<ReadJson<operations["listProfiles"]>>(
    `${dashboardBase()}/api/v1/profiles`,
    { current },
  );

export async function answerInteraction(
  profile: string,
  runId: string,
  interactionId: string,
  answer: operations["answerInteraction"]["requestBody"]["content"]["application/json"],
  csrf: string,
) {
  const response = await fetch(
    `${apiRoot(profile)}${runPath(runId)}/interactions/${encodeURIComponent(interactionId)}/answer`,
    {
      method: "POST",
      body: JSON.stringify(answer),
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        "X-Evolis-CSRF": csrf,
      },
      credentials: "same-origin",
      redirect: "error",
      cache: "no-store",
    },
  );
  if (response.status === 409)
    throw new Error(
      "This interaction changed, expired, or was already answered. Reload before making a decision.",
    );
  if (
    !response.ok ||
    !/^application\/json(?:;|$)/i.test(
      response.headers.get("content-type") ?? "",
    )
  ) {
    throw new Error(
      `No receipt received (HTTP ${String(response.status)}). Check the current Run before trying again.`,
    );
  }
  return (await response.json()) as ReadJson<operations["answerInteraction"]>;
}

export const listRuns = (profile: string, params?: ListParams) =>
  read<ReadJson<operations["listRuns"]>>(profile, "/runs", params);
export const listProjects = (profile: string) =>
  read<ReadJson<operations["listProjects"]>>(profile, "/projects");
export const getProjectEditor = (profile: string, project?: string) =>
  read<ReadJson<operations["getProjectEditor"]>>(profile, "/projects/editor", {
    project,
  });

export type ProjectEdit =
  operations["editProject"]["requestBody"]["content"]["application/json"];

export async function projectResources(
  profile: string,
  body: operations["projectResources"]["requestBody"]["content"]["application/json"],
  csrf: string,
) {
  const response = await fetch(`${apiRoot(profile)}/projects/resources`, {
    method: "POST",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      "X-Evolis-CSRF": csrf,
    },
    body: JSON.stringify(body),
    credentials: "same-origin",
    redirect: "error",
    cache: "no-store",
  });
  if (
    !response.ok ||
    !/^application\/json(?:;|$)/i.test(
      response.headers.get("content-type") ?? "",
    )
  ) {
    throw new Error(
      `Resource request failed (HTTP ${String(response.status)}). Reopen the editor before retrying.`,
    );
  }
  return (await response.json()) as ReadJson<operations["projectResources"]>;
}

export async function editProject(
  profile: string,
  body: ProjectEdit,
  csrf: string,
) {
  const response = await fetch(`${apiRoot(profile)}/projects/editor`, {
    method: "POST",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      "X-Evolis-CSRF": csrf,
    },
    body: JSON.stringify(body),
    credentials: "same-origin",
    redirect: "error",
    cache: "no-store",
  });
  if (response.status === 409)
    throw new Error("Registry changed. Reopen the editor before saving.");
  if (
    !response.ok ||
    !/^application\/json(?:;|$)/i.test(
      response.headers.get("content-type") ?? "",
    )
  ) {
    throw new Error(
      `No save receipt (HTTP ${String(response.status)}). Check the registry before retrying.`,
    );
  }
  return (await response.json()) as ReadJson<operations["editProject"]>;
}
export const getRun = (profile: string, runId: string, revision?: number) =>
  read<ReadJson<operations["getRun"]>>(profile, runPath(runId), { revision });
export const getRunActions = (profile: string, runId: string) =>
  read<ReadJson<operations["getRunActions"]>>(
    profile,
    `${runPath(runId)}/actions`,
  );

type RunActionBody = {
  [
    K in "wake" | "retry-ready" | "pause" | "resume"
  ]: components["schemas"]["RunRevisionRequest"];
} & {
  cancel: components["schemas"]["CancelRunRequest"];
  "interaction-recover": components["schemas"]["RecoverInteractionRequest"];
  "rsi/feedback": operations["recordFeedback"]["requestBody"]["content"]["application/json"];
};

type RunActionResult<K extends keyof RunActionBody> = K extends "rsi/feedback"
  ? ReadJson<operations["recordFeedback"]>
  : ReadJson<operations["cancelRun"]>;

export async function submitRunAction<K extends keyof RunActionBody>(
  profile: string,
  runId: string,
  action: K,
  body: RunActionBody[K],
  csrf: string,
) {
  const response = await fetch(
    `${apiRoot(profile)}${runPath(runId)}/${action}`,
    {
      method: "POST",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        "X-Evolis-CSRF": csrf,
      },
      body: JSON.stringify(body),
      credentials: "same-origin",
      redirect: "error",
      cache: "no-store",
    },
  );
  if (
    !response.ok ||
    !/^application\/json(?:;|$)/i.test(
      response.headers.get("content-type") ?? "",
    )
  )
    throw new Error(
      `No receipt received (HTTP ${String(response.status)}). Reload the Run before trying again.`,
    );
  return (await response.json()) as RunActionResult<K>;
}
const taskPath = (runId: string, task: string) =>
  `${runPath(runId)}/tasks/${encodeURIComponent(task)}`;
export const getRunTask = (profile: string, runId: string, task: string) =>
  read<ReadJson<operations["getRunTask"]>>(profile, taskPath(runId, task));
export const getEvidencePreview = (
  profile: string,
  runId: string,
  task: string,
  query: operations["getEvidencePreview"]["parameters"]["query"],
) =>
  read<ReadJson<operations["getEvidencePreview"]>>(
    profile,
    `${taskPath(runId, task)}/evidence`,
    query,
  );
export const getTree = (profile: string, runId: string, cursor?: string) =>
  read<ReadJson<operations["getTrajectoryTree"]>>(
    profile,
    `${runPath(runId)}/trajectory/tree`,
    { cursor },
  );
export const getEvents = (profile: string, runId: string, cursor?: string) =>
  read<ReadJson<operations["listTrajectoryEvents"]>>(
    profile,
    `${runPath(runId)}/trajectory/events`,
    { cursor },
  );
export const getInsights = (profile: string) =>
  read<ReadJson<operations["getInsights"]>>(profile, "/insights");
export const getBenchmark = (
  profile: string,
  runId: string,
  query: operations["getBenchmark"]["parameters"]["query"],
) =>
  read<ReadJson<operations["getBenchmark"]>>(
    profile,
    `${runPath(runId)}/rsi/benchmark`,
    query,
  );
export const getFeedbackHistory = (
  profile: string,
  runId: string,
  task: string,
) =>
  read<ReadJson<operations["getFeedbackHistory"]>>(
    profile,
    `${runPath(runId)}/rsi/feedback`,
    task ? { task } : {},
  );
export const getSystem = (profile: string) =>
  read<ReadJson<operations["getSystem"]>>(profile, "/system");
export const getReleaseNotice = (profile: string) =>
  read<ReadJson<operations["getReleaseNotice"]>>(profile, "/release-notice");

export async function restartDaemon(profile: string, csrf: string) {
  const response = await fetch(`${apiRoot(profile)}/system/restart`, {
    method: "POST",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      "X-Evolis-CSRF": csrf,
    },
    body: JSON.stringify({
      component: "daemon",
    } satisfies operations["restartDaemon"]["requestBody"]["content"]["application/json"]),
    credentials: "same-origin",
    redirect: "error",
    cache: "no-store",
  });
  if (
    response.status !== 202 ||
    !/^application\/json(?:;|$)/i.test(
      response.headers.get("content-type") ?? "",
    )
  ) {
    throw new Error(
      `No restart receipt (HTTP ${String(response.status)}). Check the daemon before retrying.`,
    );
  }
  return (await response.json()) as operations["restartDaemon"]["responses"][202]["content"]["application/json"];
}
export const listAssets = (profile: string) =>
  read<ReadJson<operations["listAssets"]>>(profile, "/assets");
export const getAssetDefinition = (
  profile: string,
  kind: operations["getAssetDefinition"]["parameters"]["path"]["kind"],
  name: string,
) =>
  read<ReadJson<operations["getAssetDefinition"]>>(
    profile,
    `/assets/${kind}/${encodeURIComponent(name)}`,
  );
const assetUpgradePath = (name: string) =>
  `/assets/workflow/${encodeURIComponent(name)}/upgrade`;
export const previewAssetUpgrade = (profile: string, name: string) =>
  read<ReadJson<operations["previewAssetUpgrade"]>>(
    profile,
    assetUpgradePath(name),
  );

export async function applyAssetUpgrade(
  profile: string,
  name: string,
  revision: string,
  csrf: string,
) {
  const response = await fetch(`${apiRoot(profile)}${assetUpgradePath(name)}`, {
    method: "POST",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      "X-Evolis-CSRF": csrf,
    },
    body: JSON.stringify({
      revision,
      confirm: "apply",
    } satisfies operations["applyAssetUpgrade"]["requestBody"]["content"]["application/json"]),
    credentials: "same-origin",
    redirect: "error",
    cache: "no-store",
  });
  if (
    !response.ok ||
    !/^application\/json(?:;|$)/i.test(
      response.headers.get("content-type") ?? "",
    )
  ) {
    throw new Error(
      `No asset receipt (HTTP ${String(response.status)}). Preview again before retrying.`,
    );
  }
  return (await response.json()) as ReadJson<operations["applyAssetUpgrade"]>;
}

export const getIntegrations = (profile: string) =>
  read<ReadJson<operations["getIntegrations"]>>(profile, "/integrations");
export const getUpdates = (profile: string) =>
  read<ReadJson<operations["getUpdates"]>>(profile, "/updates");

export async function checkUpdates(
  profile: string,
  includeTest: boolean,
  csrf: string,
) {
  const response = await fetch(`${apiRoot(profile)}/updates/check`, {
    method: "POST",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      "X-Evolis-CSRF": csrf,
    },
    body: JSON.stringify({
      include_test: includeTest,
    } satisfies operations["checkUpdates"]["requestBody"]["content"]["application/json"]),
    credentials: "same-origin",
    redirect: "error",
    cache: "no-store",
  });
  if (
    !response.ok ||
    !/^application\/json(?:;|$)/i.test(
      response.headers.get("content-type") ?? "",
    )
  )
    throw new Error("Could not request a release check.");
}

export async function installUpdate(
  profile: string,
  payload: operations["installUpdate"]["requestBody"]["content"]["application/json"],
  csrf: string,
) {
  const response = await fetch(`${apiRoot(profile)}/updates/install`, {
    method: "POST",
    credentials: "same-origin",
    redirect: "error",
    cache: "no-store",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      "X-Evolis-CSRF": csrf,
    },
    body: JSON.stringify(payload),
  });
  if (response.status !== 202)
    throw new Error("No install receipt. Recheck the release before retrying.");
}

type WorkflowOverride = components["schemas"]["WorkflowConfiguration"];
const workflowConfigPath = (name: string) =>
  `/assets/workflow/${encodeURIComponent(name)}/configuration`;
export const getWorkflowOverride = (profile: string, name: string) =>
  read<WorkflowOverride>(profile, workflowConfigPath(name));
export async function saveWorkflowOverride(
  profile: string,
  name: string,
  body: WorkflowOverride,
  csrf: string,
) {
  const response = await fetch(apiRoot(profile) + workflowConfigPath(name), {
    method: "POST",
    credentials: "same-origin",
    redirect: "error",
    cache: "no-store",
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      "X-Evolis-CSRF": csrf,
    },
    body: JSON.stringify(body),
  });
  if (response.status === 409)
    throw new Error("The override changed. Reopen it before saving again.");
  if (!response.ok)
    throw new Error("Save not confirmed. Check the override before retrying.");
  return (await response.json()) as WorkflowOverride;
}

type IntegrationSettings = components["schemas"]["IntegrationConfiguration"];
export const getIntegrationSettings = (profile: string) =>
  read<IntegrationSettings>(profile, "/integrations/configuration");
export async function saveIntegrationSettings(
  profile: string,
  body: IntegrationSettings,
  csrf: string,
) {
  const response = await fetch(
    `${apiRoot(profile)}/integrations/configuration`,
    {
      method: "POST",
      credentials: "same-origin",
      redirect: "error",
      cache: "no-store",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        "X-Evolis-CSRF": csrf,
      },
      body: JSON.stringify(body),
    },
  );
  if (response.status === 409)
    throw new Error(
      "Settings changed. Close and reopen the editor before saving.",
    );
  if (!response.ok)
    throw new Error(
      "Save not confirmed. Check the saved settings before retrying.",
    );
  return (await response.json()) as IntegrationSettings;
}

export function decodeInvalidation(
  raw: unknown,
): components["schemas"]["Invalidation"] | null {
  if (typeof raw !== "string") return null;
  let event: unknown;
  try {
    event = JSON.parse(raw);
  } catch {
    return null;
  }
  if (
    typeof event !== "object" ||
    event === null ||
    !("resource" in event) ||
    !("run_id" in event)
  )
    return null;
  const { resource, run_id } = event;
  switch (resource) {
    case "runs":
    case "insights":
    case "system":
      return run_id === null ? { resource, run_id } : null;
    case "run":
    case "trajectory":
      return typeof run_id === "string" && /^[a-f0-9]{32}$/.test(run_id)
        ? { resource, run_id }
        : null;
    default:
      return null;
  }
}

export function subscribe(
  profile: string,
  onOpen: () => void,
  onHint: (hint: components["schemas"]["Invalidation"]) => void,
) {
  const stream = new EventSource(`${apiRoot(profile)}/events`);
  stream.addEventListener("open", onOpen);
  stream.addEventListener("invalidate", (event: Event) => {
    if (!(event instanceof MessageEvent)) return;
    const hint = decodeInvalidation(event.data);
    if (hint) onHint(hint);
  });
  return () => {
    stream.close();
  };
}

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

export const getRunSummary = (profile: string, runId: string) =>
  read<ReadJson<operations["getRunSummary"]>>(
    profile,
    `${runPath(runId)}/summary`,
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
