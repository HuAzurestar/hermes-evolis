export type Page =
  "runs" | "train" | "trace" | "insights" | "approvals" | "system" | "projects";

type Route = { profile: string; root: string; legacy: string } & (
  { page: "trace"; runId: string } | { page: Exclude<Page, "trace"> }
);

export function dashboardMeta(name: "base" | "csrf"): string {
  if (typeof document === "undefined") return "";
  return (
    document.querySelector<HTMLMetaElement>(`meta[name="evolis-${name}"]`)
      ?.content ?? ""
  );
}

export function dashboardBase(): string {
  const prefix = dashboardMeta("base");
  return /^(?:\/[A-Za-z0-9_-]+)*$/.test(prefix) ? prefix : "";
}

export function profileScope(root: string): string {
  return root.replace(/(\/p\/[^/]+)\/next$/, "$1");
}

export function profileRunsPath(root: string, profile: string): string | null {
  if (!/^[a-z0-9][a-z0-9_-]{0,63}$/.test(profile)) return null;
  const next = root !== profileScope(root) ? "/next" : "";
  return `${dashboardBase()}/p/${profile}${next}/runs`;
}

export function parseRoute(
  pathname: string,
  prefix = dashboardBase(),
): Route | null {
  if (!pathname.startsWith(`${prefix}/`)) return null;
  const segments: (string | undefined)[] = pathname
    .slice(prefix.length)
    .split("/");
  const [, namespace, profile] = segments;
  const next = segments[3] === "next";
  const [page = "runs", runId, ...extra] = segments.slice(next ? 4 : 3);
  if (
    namespace !== "p" ||
    profile === undefined ||
    !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(profile) ||
    extra.length > 0 ||
    segments[0] !== ""
  )
    return null;
  const scope = `${prefix}/p/${profile}`;
  const root = next && !dashboardMeta("csrf") ? `${scope}/next` : scope;
  const legacy = `${scope}/legacy`;
  if (page === "runs" && runId && /^[a-f0-9]{32}$/.test(runId)) {
    return {
      profile,
      root,
      page: "trace" as const,
      runId,
      legacy: `${legacy}/runs/${runId}`,
    };
  }
  if (
    runId !== undefined ||
    !(
      page === "runs" ||
      page === "train" ||
      page === "insights" ||
      page === "approvals" ||
      page === "projects" ||
      page === "system"
    )
  )
    return null;
  return { profile, root, page, legacy: `${legacy}/${page}` };
}
