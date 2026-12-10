import { WorkbenchShell } from "../WorkbenchShell.js";
import { useInfiniteQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { OpenSession } from "./OpenSession.js";
import { RunHeading } from "./RunHeading.js";
import { listRuns } from "../api/client.js";
import type { operations } from "../api.js";
import {
  Activity,
  ReadError,
  Timestamp,
  TaskStateLabel,
  buttonClass,
  cellClass,
  fieldClass,
  linkClass,
} from "./readViews.js";

type Filters = Omit<
  NonNullable<operations["listRuns"]["parameters"]["query"]>,
  "cursor" | "limit"
>;
const statuses = ["active", "completed", "inactive"] as const;
const states = ["C", "P", "R", "Q", "B", "E", "F", "S"] as const;
const sorts = {
  active_first: "Active first",
  created_desc: "Newest created",
  updated_desc: "Recently updated",
} as const;

function readFilters(): Filters {
  const params = new URLSearchParams(window.location.search);
  const status = statuses.find((value) => value === params.get("status"));
  const state = states.find((value) => value === params.get("state"));
  const sort = (Object.keys(sorts) as (keyof typeof sorts)[]).find(
    (value) => value === params.get("sort"),
  );
  const workflow_id = params.get("workflow_id")?.trim();
  return {
    ...(status && { status }),
    ...(state && { state }),
    ...(sort && { sort }),
    ...(workflow_id && { workflow_id }),
  };
}

export default function Runs({
  profile,
  root,
}: {
  profile: string;
  root: string;
}) {
  const [filters] = useState(readFilters);
  const end = useRef<HTMLDivElement>(null);
  const runs = useInfiniteQuery({
    queryKey: [profile, "runs", "infinite", filters],
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) =>
      listRuns(profile, { ...filters, cursor: pageParam }),
    getNextPageParam: (last, _pages, _param, used) =>
      last.next_cursor !== null && !used.includes(last.next_cursor)
        ? last.next_cursor
        : undefined,
  });
  const { fetchNextPage, hasNextPage, isFetching, isFetchNextPageError } = runs;
  const canAutoLoad = hasNextPage && !isFetching && !runs.isError;
  useEffect(() => {
    const target = end.current;
    if (!target || !canAutoLoad || typeof IntersectionObserver === "undefined")
      return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          void fetchNextPage({ cancelRefetch: false });
        }
      },
      { rootMargin: "240px" },
    );
    observer.observe(target);
    return () => {
      observer.disconnect();
    };
  }, [canAutoLoad, fetchNextPage]);

  const totals = runs.data?.pages[0];
  const seen = new Set<string>();
  const items =
    runs.data?.pages.flatMap((page) =>
      page.items.filter((item) => {
        if (seen.has(item.run_id)) return false;
        seen.add(item.run_id);
        return true;
      }),
    ) ?? [];

  return (
    <section className="space-y-4">
      <h1 className="text-2xl font-semibold">Runs</h1>
      <WorkbenchShell
        railLabel="Run filters"
        contextLabel="Run totals"
        rail={
          <div className="space-y-3">
            <h2>Filters</h2>{" "}
            <form
              method="get"
              action={`${root}/runs`}
              className="grid gap-3"
              onSubmit={(event) => {
                event.preventDefault();
                const params = new URLSearchParams();
                for (const [key, value] of new FormData(event.currentTarget)) {
                  if (typeof value === "string" && value.trim())
                    params.set(key, value.trim());
                }
                window.history.pushState(
                  null,
                  "",
                  `${root}/runs${params.size ? `?${params}` : ""}`,
                );
                window.dispatchEvent(new PopStateEvent("popstate"));
              }}
            >
              <label className="grid gap-1">
                Status
                <select
                  className={fieldClass}
                  name="status"
                  defaultValue={filters.status ?? ""}
                >
                  <option value="">All</option>
                  {statuses.map((status) => (
                    <option key={status} value={status}>
                      {status}
                    </option>
                  ))}
                </select>
              </label>
              <label className="grid gap-1">
                Task state
                <select
                  className={fieldClass}
                  name="state"
                  defaultValue={filters.state ?? ""}
                >
                  <option value="">All</option>
                  {states.map((state) => (
                    <option key={state}>{state}</option>
                  ))}
                </select>
              </label>
              <label className="grid gap-1">
                Workflow
                <input
                  className={fieldClass}
                  name="workflow_id"
                  defaultValue={filters.workflow_id ?? ""}
                />
              </label>
              <label className="grid gap-1">
                Sort
                <select
                  className={fieldClass}
                  name="sort"
                  defaultValue={filters.sort ?? "active_first"}
                >
                  {Object.entries(sorts).map(([value, label]) => (
                    <option key={value} value={value}>
                      {label}
                    </option>
                  ))}
                </select>
              </label>
              <button className={buttonClass} type="submit">
                Apply filters
              </button>
              <a className={linkClass} href={`${root}/runs`}>
                Clear
              </a>
            </form>
          </div>
        }
        context={
          <div className="space-y-3">
            <h2>Run overview</h2>{" "}
            {totals?.total != null && (
              <p className="text-sm" role="status">
                {items.length.toLocaleString()} of{" "}
                {totals.total.toLocaleString()} matching Runs
                {totals.active != null &&
                  ` · ${totals.active.toLocaleString()} active`}
                {totals.awaiting_human != null &&
                  ` · ${totals.awaiting_human.toLocaleString()} awaiting human input`}
              </p>
            )}
            <nav
              aria-label="Quick Run filters"
              className="flex flex-wrap gap-3 text-sm"
            >
              <a className={linkClass} href={`${root}/runs?status=active`}>
                Active Runs
              </a>
              <a className={linkClass} href={`${root}/approvals`}>
                Pending approvals
              </a>
            </nav>
          </div>
        }
      >
        <div className="space-y-4">
          {runs.isPending && <p role="status">Loading runs…</p>}
          {runs.isError && (
            <ReadError
              message={
                isFetchNextPageError
                  ? "Could not load more runs."
                  : "Could not load runs."
              }
              retry={() => {
                if (isFetchNextPageError)
                  void fetchNextPage({ cancelRefetch: false });
                else void runs.refetch();
              }}
            />
          )}
          {runs.isSuccess && items.length === 0 && (
            <p>No runs match these filters.</p>
          )}
          {items.length > 0 && (
            <div className="overflow-x-auto">
              <table aria-label="Runs" className="w-full text-left text-sm">
                <thead>
                  <tr>
                    <th scope="col" className={cellClass}>
                      Run
                    </th>
                    <th
                      scope="col"
                      className={`${cellClass} hidden lg:table-cell`}
                    >
                      Workflow
                    </th>
                    <th scope="col" className={cellClass}>
                      Status
                    </th>
                    <th
                      scope="col"
                      className={`${cellClass} hidden sm:table-cell`}
                    >
                      Task
                    </th>
                    <th
                      scope="col"
                      className={`${cellClass} hidden md:table-cell`}
                    >
                      Updated
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((run) => (
                    <tr key={run.run_id}>
                      <th scope="row" className={`${cellClass} font-normal`}>
                        <RunHeading
                          run={run}
                          href={`${root}/runs/${encodeURIComponent(run.run_id)}`}
                        />
                        <OpenSession {...run} />
                      </th>
                      <td className={`${cellClass} hidden lg:table-cell`}>
                        {run.workflow_id}
                      </td>
                      <td className={cellClass}>
                        <span className="inline-block rounded-full bg-slate-100 px-2 py-1 text-xs">
                          <Activity value={run.activity} />
                        </span>
                        <div className="mt-1 text-xs text-slate-600">
                          {run.control_state.replaceAll("_", " ")}
                        </div>
                      </td>
                      <td className={`${cellClass} hidden sm:table-cell`}>
                        {run.current_task ?? "—"}{" "}
                        <TaskStateLabel value={run.state} />
                      </td>
                      <td className={`${cellClass} hidden md:table-cell`}>
                        <Timestamp value={run.updated_at} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <div ref={end} className="flex flex-wrap items-center gap-3">
            {runs.isFetchingNextPage && (
              <span role="status">Loading more runs…</span>
            )}
            {hasNextPage && !isFetchNextPageError && (
              <button
                className={buttonClass}
                type="button"
                disabled={isFetching}
                onClick={() => {
                  void fetchNextPage({ cancelRefetch: false });
                }}
              >
                Load more runs
              </button>
            )}
          </div>
        </div>
      </WorkbenchShell>
    </section>
  );
}
