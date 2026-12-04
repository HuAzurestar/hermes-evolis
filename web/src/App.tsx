import {
  QueryClient,
  QueryClientProvider,
  useQueryClient,
} from "@tanstack/react-query";
import { lazy, Suspense, useEffect } from "react";
import { subscribe } from "./api/client.js";
import { parseRoute } from "./route.js";

const Runs = lazy(() => import("./pages/Runs.js"));
const Trace = lazy(() => import("./pages/Trace.js"));
const Insights = lazy(() => import("./pages/Insights.js"));
const Approvals = lazy(() => import("./pages/Approvals.js"));
const System = lazy(() => import("./pages/System.js"));
const client = new QueryClient({
  defaultOptions: { queries: { retry: false, staleTime: 15_000 } },
});

function LiveUpdates({ profile }: { profile: string }) {
  const queries = useQueryClient();
  useEffect(
    () =>
      subscribe(
        profile,
        () => {
          // There is no replay; a reconnect requires visible data to be fetched again.
          void queries.invalidateQueries({
            queryKey: [profile],
            refetchType: "active",
          });
        },
        (hint) => {
          const queryKey =
            hint.run_id === null
              ? [profile, hint.resource]
              : [profile, hint.resource, hint.run_id];
          void queries.invalidateQueries({ queryKey });
        },
      ),
    [profile, queries],
  );
  return null;
}

export default function App() {
  const route = parseRoute(window.location.pathname);
  if (!route)
    return (
      <main>
        <h1>Dashboard page not found</h1>
      </main>
    );
  const { profile, root, page, legacy } = route;
  const props = { profile, root };
  const nav = [
    ["runs", "Runs"],
    ["insights", "Insights"],
    ["approvals", "Approvals & input"],
    ["system", "System"],
  ] as const;
  return (
    <QueryClientProvider client={client}>
      <LiveUpdates profile={profile} />
      <a className="sr-only focus:not-sr-only" href="#dashboard-main">
        Skip to content
      </a>
      <header className="border-b border-slate-200 bg-white">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center gap-5 p-4">
          <strong>
            Evolis{" "}
            <span className="font-normal text-slate-600">/ {profile}</span>
          </strong>
          <nav aria-label="Dashboard" className="flex flex-wrap gap-4">
            {nav.map(([key, label]) => (
              <a
                key={key}
                href={`${root}/${key}`}
                aria-current={
                  key === (page === "trace" ? "runs" : page)
                    ? "page"
                    : undefined
                }
              >
                {label}
              </a>
            ))}
          </nav>
          <nav aria-label="Legacy Dashboard" className="flex flex-wrap gap-4">
            <a href={legacy}>Legacy page</a>
            <a href={`/p/${profile}/projects`}>Projects</a>
            <a href={`/p/${profile}/integrations`}>Integrations</a>
            <a href={`/p/${profile}/updates`}>Updates</a>
            <a href={`/p/${profile}/platform-preview`}>Platform preview</a>
          </nav>
        </div>
      </header>
      <main id="dashboard-main" className="mx-auto max-w-7xl p-4 sm:p-6">
        <p className="mb-4 rounded border border-slate-300 bg-white p-3 text-sm">
          Opt-in Dashboard. If the v1 API is not available in this installation,
          use the <a href={legacy}>legacy page</a>.
        </p>
        <Suspense fallback={<p role="status">Loading Dashboard…</p>}>
          {page === "runs" ? (
            <Runs {...props} />
          ) : page === "trace" ? (
            <Trace {...props} runId={route.runId} />
          ) : page === "insights" ? (
            <Insights {...props} />
          ) : page === "approvals" ? (
            <Approvals {...props} />
          ) : (
            <System {...props} />
          )}
        </Suspense>
      </main>
    </QueryClientProvider>
  );
}
