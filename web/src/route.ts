export type Page = "runs" | "trace" | "insights" | "approvals" | "system";

type Route = { profile: string; root: string; legacy: string } & (
  { page: "trace"; runId: string } | { page: Exclude<Page, "trace"> }
);

export function parseRoute(pathname: string): Route | null {
  const segments: (string | undefined)[] = pathname.split("/");
  const [, namespace, profile, mode, page = "runs", runId] = segments;
  if (
    namespace !== "p" ||
    profile === undefined ||
    !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(profile) ||
    mode !== "next" ||
    segments.length > 6 ||
    segments[0] !== ""
  )
    return null;
  const root = `/p/${profile}/next`;
  const legacy = `/p/${profile}/legacy`;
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
      page === "insights" ||
      page === "approvals" ||
      page === "system"
    )
  )
    return null;
  return { profile, root, page, legacy: `${legacy}/${page}` };
}
