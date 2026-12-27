import {
  QueryClient,
  QueryClientProvider,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { lazy, Suspense, useEffect, useState } from "react";
import { listProfiles, subscribe } from "./api/client.js";
import { ApprovalLabel } from "./ApprovalLabel.js";
import { Disclosure } from "./Disclosure.js";
import { CurrentSession } from "./pages/OpenSession.js";
import ReleaseNotice from "./ReleaseNotice.js";
import { parseRoute, profileRunsPath, profileScope } from "./route.js";
import { ThemePicker } from "./ThemePicker.js";
import Train, { trainQuery, trainPreview } from "./pages/Train.js";

const Gateway = lazy(() => import("./pages/gateway/Gateway.js"));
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

function currentLocation() {
  return window.location.pathname + window.location.search;
}

function useDashboardLocation() {
  const [location, setLocation] = useState(currentLocation);
  useEffect(() => {
    const onPop = () => {
      setLocation(currentLocation());
    };
    const onClick = (event: MouseEvent) => {
      if (
        event.defaultPrevented ||
        event.button !== 0 ||
        event.metaKey ||
        event.ctrlKey ||
        event.shiftKey ||
        event.altKey ||
        !(event.target instanceof Element)
      )
        return;
      const anchor = event.target.closest("a[href]");
      if (
        !(anchor instanceof HTMLAnchorElement) ||
        anchor.target ||
        anchor.hasAttribute("download")
      )
        return;
      const url = new URL(anchor.href);
      const source = parseRoute(window.location.pathname);
      const destination = parseRoute(url.pathname);
      if (
        url.origin !== window.location.origin ||
        url.hash ||
        !source ||
        !destination ||
        source.root !== destination.root
      )
        return;
      event.preventDefault();
      const next = url.pathname + url.search;
      if (next !== currentLocation()) {
        window.history.pushState(null, "", next);
        window.scrollTo(0, 0);
        setLocation(next);
        document
          .getElementById("dashboard-main")
          ?.focus({ preventScroll: true });
      }
    };
    window.addEventListener("popstate", onPop);
    document.addEventListener("click", onClick);
    return () => {
      window.removeEventListener("popstate", onPop);
      document.removeEventListener("click", onClick);
    };
  }, []);
  return location;
}

export default function App() {
  const location = useDashboardLocation();
  const route = parseRoute(location.split("?", 1)[0]);
  // Only warm the scoped read-only fleet, never operator sources or commands.
  const fromRuns = route?.page === "runs" ? route.profile : undefined;
  useEffect(() => {
    if (fromRuns && !document.hidden)
      void client.query(trainPreview(fromRuns)).catch(() => undefined);
  }, [fromRuns]);
  if (!route)
    return (
      <main>
        <h1>Dashboard page not found</h1>
      </main>
    );
  const { profile, root, page } = route;
  // The existing Runs shell supports deep links and reloads under both mounts.
  const gateway =
    page === "runs" &&
    new URLSearchParams(window.location.search).get("desk") === "gateway";
  const scope = profileScope(root);
  const props = { profile, root };
  const previewTrain = () => {
    if (page !== "train")
      void client.query(trainQuery(profile)).catch(() => undefined);
  };
  const nav = [
    ["runs", "Runs"],
    ["train", "Train"],
    ["insights", "Insights"],
    ["approvals", "Approvals & input"],
    ["gateway", "Gateway"],
    ["system", "System"],
    ["projects", "Projects"],
  ] as const;
  return (
    <QueryClientProvider client={client}>
      <LiveUpdates profile={profile} />
      <a className="sr-only focus:not-sr-only" href="#dashboard-main">
        Skip to content
      </a>
      <header className="workbench-header">
        <div className="flex flex-wrap items-center gap-x-5 gap-y-2 px-4 py-3 sm:px-6">
          <strong>Evolis</strong>
          <ProfilePicker {...props} />
          <ThemePicker />
          <nav aria-label="Dashboard" className="flex flex-wrap gap-1">
            {nav.map(([key, label]) => (
              <a
                key={key}
                aria-label={key === "approvals" ? label : undefined}
                aria-describedby={
                  key === "approvals" ? "pending-approval-count" : undefined
                }
                onPointerEnter={key === "train" ? previewTrain : undefined}
                onFocus={key === "train" ? previewTrain : undefined}
                href={
                  key === "gateway"
                    ? `${root}/runs?desk=gateway`
                    : key === "projects"
                      ? `${scope}/next/projects`
                      : `${root}/${key}`
                }
                className="rounded-md px-3 py-2 text-sm font-medium text-slate-700 no-underline hover:bg-slate-100 aria-[current=page]:bg-slate-100"
                aria-current={
                  key ===
                  (gateway ? "gateway" : page === "trace" ? "runs" : page)
                    ? "page"
                    : undefined
                }
              >
                {key === "approvals" ? (
                  <ApprovalLabel profile={profile} />
                ) : (
                  label
                )}
              </a>
            ))}
          </nav>
          <Disclosure
            className="text-sm"
            title="Hermes Dashboard · Session history"
          >
            <p className="max-w-sm py-2">
              No verified Dashboard home or history index for this Profile. Use
              Open Session on a Run with a verified link to view its
              conversation. Viewing does not resume the Run.
            </p>
            {page === "trace" &&
              !new URLSearchParams(window.location.search).has("revision") && (
                <CurrentSession profile={profile} runId={route.runId} />
              )}
          </Disclosure>
          <ReleaseNotice profile={profile} />
        </div>
      </header>
      <main id="dashboard-main" tabIndex={-1} className="min-w-0 p-4 sm:p-6">
        <Suspense
          key={location}
          fallback={<p role="status">Loading Dashboard…</p>}
        >
          {gateway ? (
            <Gateway {...props} />
          ) : page === "runs" ? (
            <Runs {...props} />
          ) : page === "train" ? (
            <Train {...props} />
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
