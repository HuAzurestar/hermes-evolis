import {
  QueryClient,
  QueryClientProvider,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { lazy, Suspense, useEffect } from "react";
import { listProfiles, subscribe } from "./api/client.js";
import ReleaseNotice from "./ReleaseNotice.js";
import { parseRoute, profileRunsPath, profileScope } from "./route.js";
import { ThemePicker } from "./ThemePicker.js";

const Runs = lazy(() => import("./pages/Runs.js"));
const Trace = lazy(() => import("./pages/Trace.js"));
const Insights = lazy(() => import("./pages/Insights.js"));
const Approvals = lazy(() => import("./pages/Approvals.js"));
const System = lazy(() => import("./pages/System.js"));
const Projects = lazy(() => import("./pages/Projects.js"));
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

function ProfilePicker({ profile, root }: { profile: string; root: string }) {
  const { data } = useQuery({
    queryKey: ["dashboard-profiles", profile],
    queryFn: () => listProfiles(profile),
  });
  const available = data?.profiles.filter((name) =>
    profileRunsPath(root, name),
  );
  return available?.includes(profile) && available.length > 1 ? (
    <label className="flex items-center gap-2 text-sm text-slate-600">
      Profile
      <select
        className="max-w-44"
        value={profile}
        onChange={(event) => {
          const path = profileRunsPath(root, event.currentTarget.value);
          if (path) window.location.assign(path);
        }}
      >
        {available.map((name) => (
          <option key={name} value={name}>
            {name === data?.default_profile ? `${name} (default)` : name}
          </option>
        ))}
      </select>
    </label>
  ) : (
    <span className="text-sm text-slate-600">Profile: {profile}</span>
  );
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
  const scope = profileScope(root);
  const props = { profile, root };
  const nav = [
    ["runs", "Runs"],
    ["insights", "Insights"],
    ["approvals", "Approvals & input"],
    ["system", "System"],
    ["projects", "Projects"],
  ] as const;
  return (
    <QueryClientProvider client={client}>
      <LiveUpdates profile={profile} />
      <a className="sr-only focus:not-sr-only" href="#dashboard-main">
        Skip to content
      </a>
      <header className="border-b border-slate-200 bg-white">
        <div className="flex flex-wrap items-center gap-x-5 gap-y-2 px-4 py-3 sm:px-6">
          <strong>Evolis</strong>
          <ProfilePicker {...props} />
          <ThemePicker />
          <nav aria-label="Dashboard" className="flex flex-wrap gap-1">
            {nav.map(([key, label]) => (
              <a
                key={key}
                href={
                  key === "projects"
                    ? `${scope}/next/projects`
                    : `${root}/${key}`
                }
                className="rounded-md px-3 py-2 text-sm font-medium text-slate-700 no-underline hover:bg-slate-100 aria-[current=page]:bg-slate-100"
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
          <details className="relative text-sm sm:ml-auto">
            <summary className="cursor-pointer rounded-md px-3 py-2 hover:bg-slate-100">
              Legacy tools
            </summary>
            <nav
              aria-label="Legacy Dashboard"
              className="absolute z-10 grid min-w-40 gap-2 rounded border border-slate-200 bg-white p-3 shadow-md sm:right-0"
            >
              <a href={legacy}>Legacy page</a>
              <a href={`${scope}/projects`}>Projects</a>
              <a href={`${scope}/integrations`}>Integrations</a>
              <a href={`${scope}/updates`}>Updates</a>
              <a href={`${scope}/platform-preview`}>Platform preview</a>
            </nav>
          </details>
          <ReleaseNotice profile={profile} />
        </div>
      </header>
      <main id="dashboard-main" className="min-w-0 p-4 sm:p-6">
        <Suspense fallback={<p role="status">Loading Dashboard…</p>}>
          {page === "runs" ? (
            <Runs {...props} />
          ) : page === "trace" ? (
            <Trace {...props} runId={route.runId} />
          ) : page === "insights" ? (
            <Insights {...props} />
          ) : page === "approvals" ? (
            <Approvals {...props} />
          ) : page === "projects" ? (
            <Projects {...props} />
          ) : (
            <System {...props} />
          )}
        </Suspense>
      </main>
    </QueryClientProvider>
  );
}
