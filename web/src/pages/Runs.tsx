import { WorkbenchShell } from "../WorkbenchShell.js";
import {
  readFilters,
  sorts,
  states,
  statuses,
  statusLabels,
  useRunWorkset,
  worksetRows,
  worksetSearch,
} from "./RunWorkset.js";
import { useEffect, useLayoutEffect, useRef } from "react";
import { RunAttention } from "./RunAttention.js";
import { OpenSession } from "./OpenSession.js";
import { RunHeading } from "./RunHeading.js";
import {
  ReadError,
  Timestamp,
  TaskStateLabel,
  buttonClass,
  cellClass,
  fieldClass,
  linkClass,
} from "./readViews.js";

// Keep the main-list scroll separate from the detail and rail scroll.
const listScroll = new Map<string, number>();

export default function Runs({
  profile,
  root,
}: {
  profile: string;
  root: string;
}) {
  const search = worksetSearch(window.location.search);
  const filters = readFilters(search);
  const end = useRef<HTMLDivElement>(null);
  const runs = useRunWorkset(profile, search);
  const listKey = `${root}/runs${search}`;
  const selected = new URLSearchParams(window.location.search).get("selected");
  useLayoutEffect(() => {
    window.scrollTo(0, listScroll.get(listKey) ?? 0);
    const remember = () => {
      listScroll.set(listKey, window.scrollY);
    };
    window.addEventListener("scroll", remember);
    return () => {
      window.removeEventListener("scroll", remember);
    };
  }, [listKey]);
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
  const items = worksetRows(runs.data?.pages);

  return (
    <section className="space-y-4">
      <h1 className="text-2xl font-semibold">Runs</h1>
      <nav
        aria-label="Quick Run filters"
        className="flex flex-wrap items-center gap-2 text-sm"
      >
        {(["", ...statuses] as const).map((status) => {
          const params = new URLSearchParams(search);
          if (status) params.set("status", status);
          else params.delete("status");
          return (
            <a
              key={status}
              className="rounded-full border border-slate-500/40 px-3 py-1 hover:underline aria-[current=page]:bg-blue-700 aria-[current=page]:text-white"
              aria-current={
                (filters.status ?? "") === status ? "page" : undefined
              }
              href={`${root}/runs${worksetSearch(params.toString())}`}
            >
              {status ? statusLabels[status] : "All"}
            </a>
          );
        })}
        <a className={linkClass} href={`${root}/approvals`}>
          Pending approvals &amp; input
        </a>
      </nav>
      <p className="text-sm">
        Active is a Run filter, not proof of model execution. Inactive Runs may
        still need your input. Completed Runs are separate.
      </p>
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
                      {statusLabels[status]}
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
                  ` · ${totals.active.toLocaleString()} Active`}
                {totals.awaiting_human != null &&
                  ` · ${totals.awaiting_human.toLocaleString()} awaiting human input`}
              </p>
            )}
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
          {totals?.complete === false && (
            <p role="status">The Run index is still catching up.</p>
          )}
          {runs.isSuccess &&
            totals?.complete !== false &&
            items.length === 0 && <p>No runs match these filters.</p>}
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
                    <tr
                      key={run.run_id}
                      data-selected={
                        run.run_id === selected ? "true" : undefined
                      }
                      className="data-[selected=true]:bg-slate-500/10"
                    >
                      <th scope="row" className={`${cellClass} font-normal`}>
                        <RunHeading
                          run={run}
                          href={`${root}/runs/${encodeURIComponent(run.run_id)}${search}`}
                          current={run.run_id === selected}
                          onOpen={(event) => {
                            if (
                              event.button !== 0 ||
                              event.metaKey ||
                              event.ctrlKey ||
                              event.shiftKey ||
                              event.altKey
                            )
                              return;
                            listScroll.set(listKey, window.scrollY);
                            const params = new URLSearchParams(search);
                            params.set("selected", run.run_id);
                            window.history.replaceState(
                              null,
                              "",
                              `${root}/runs?${params}`,
                            );
                          }}
                        />
                        <OpenSession {...run} profile={profile} />
                      </th>
                      <td className={`${cellClass} hidden lg:table-cell`}>
                        {run.workflow_id}
                      </td>
                      <td className={cellClass}>
                        <RunAttention run={run} />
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
