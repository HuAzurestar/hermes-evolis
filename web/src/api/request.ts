import { dashboardBase } from "../route.js";

type Query = Readonly<Record<string, string | number | undefined>>;
export type ReadJson<
  Op extends {
    responses: { 200: { content: { "application/json": unknown } } };
  },
> = Op["responses"][200]["content"]["application/json"];

export function apiRoot(profile: string) {
  if (!/^[a-z0-9][a-z0-9_-]{0,63}$/.test(profile))
    throw new Error("Invalid Dashboard profile.");
  return `${dashboardBase()}/api/v1/profiles/${profile}`;
}

export function runPath(runId: string) {
  if (!/^[a-f0-9]{32}$/.test(runId)) throw new Error("Invalid Run ID.");
  return `/runs/${runId}`;
}

export class DashboardReadError extends Error {
  constructor(readonly status: number) {
    super(`Dashboard API unavailable (HTTP ${String(status)}).`);
  }
}

export async function readJson<T>(
  path: string,
  query: Query = {},
  media = "application/json",
  signal?: AbortSignal,
): Promise<T> {
  const params = new URLSearchParams();
  for (const [name, value] of Object.entries(query)) {
    if (value !== undefined) params.set(name, String(value));
  }
  const response = await fetch(`${path}${params.size ? `?${params}` : ""}`, {
    signal,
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

export function read<T>(
  profile: string,
  path: string,
  query?: Query,
  signal?: AbortSignal,
) {
  return readJson<T>(`${apiRoot(profile)}${path}`, query, undefined, signal);
}
