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

async function read<T>(
  profile: string,
  path: string,
  query: Query = {},
): Promise<T> {
  const params = new URLSearchParams();
  for (const [name, value] of Object.entries(query)) {
    if (value !== undefined) params.set(name, String(value));
  }
  const response = await fetch(
    `${apiRoot(profile)}${path}${params.size ? `?${params}` : ""}`,
    {
      headers: { Accept: "application/json" },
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
  ) {
    throw new Error(
      `Dashboard API unavailable (HTTP ${String(response.status)}).`,
    );
  }
  return (await response.json()) as T;
}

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
export const getRun = (profile: string, runId: string, revision?: number) =>
  read<ReadJson<operations["getRun"]>>(profile, runPath(runId), { revision });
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
export const getSystem = (profile: string) =>
  read<ReadJson<operations["getSystem"]>>(profile, "/system");
export const getReleaseNotice = (profile: string) =>
  read<ReadJson<operations["getReleaseNotice"]>>(profile, "/release-notice");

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
