import { useQuery } from "@tanstack/react-query";
import { getRun } from "../api/client.js";
import { useState, useEffect, useRef, useLayoutEffect } from "react";
import {
  useRunWorkset,
  worksetRows,
  worksetSearch,
  readFilters,
} from "./RunWorkset.js";
import { RunPane } from "./RunPane.js";
import { RunFilters } from "./RunFilters.js";
import { RunTable } from "./RunTable.js";
import {
  buckets,
  rowView,
  compareRows,
  type Sort,
  type Bucket,
} from "./runRows.js";
import { ReadError, fieldClass, buttonClass } from "./readViews.js";
import "./runs.css";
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

  const end = useRef<HTMLDivElement>(null);
  const runs = useRunWorkset(profile, search);
  const listKey = `${root}/runs${search}`;
  const [selected, setSelected] = useState(() =>
    new URLSearchParams(window.location.search).get("selected"),
  );
  const [hidden, hide] = useState(false);
  const [notes, setNotes] = useState<
    Record<string, { id: string; text: string }[]>
  >({});
  const [term, searchFor] = useState("");
  const [project, setProject] = useState("");
  const [workflow, setWorkflow] = useState("");
  const [statuses, setStatuses] = useState<Bucket[]>([...buckets]);
  const [sort, setSort] = useState<Sort | undefined>(() =>
    readFilters(search).sort ? undefined : { key: "Status", dir: 1 },
  );
  const [now, tick] = useState(() => new Date());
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
    if (
      !target ||
      !canAutoLoad ||
      term ||
      workflow ||
      project ||
      statuses.length !== buckets.length ||
      typeof IntersectionObserver === "undefined"
    )
      return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          void fetchNextPage({ cancelRefetch: false });
        }
      },
      { root: target.parentElement, rootMargin: "0px 0px 60px" },
    );
    observer.observe(target);
    return () => {
      observer.disconnect();
    };
  }, [canAutoLoad, fetchNextPage, term, project, workflow, statuses]);

  const totals = runs.data?.pages[0];
  const items = worksetRows(runs.data?.pages);

  useEffect(() => {
    const next = Math.min(
      ...items
        .map((x) => Date.parse(x.execution_observed_until ?? ""))
        .filter((t) => t > now.getTime()),
    );
    const timer = setTimeout(
      () => {
        tick(new Date());
      },
      Math.min(60000, Math.max(10, next - Date.now() + 5)),
    );
    return () => {
      clearTimeout(timer);
    };
  }, [items, now]);
  const views = items.map(rowView);
  const query = term.trim().toLowerCase();
  const rows = views.filter(
    ({ values: v, status }) =>
      statuses.includes(status) &&
      (!project || v.Project === project) &&
      (!workflow || v.WF === workflow) &&
      [v.Title, v.Issue, v.ID].some((value) =>
        value.toLowerCase().includes(query),
      ),
  );
  if (sort) rows.sort((a, b) => compareRows(sort, a, b));
  const fromTrain =
    !!selected &&
    /^[a-f0-9]{32}$/.test(selected) &&
    new URLSearchParams(window.location.search).has("train");
  const match = rows.find((row) => row.values.ID === selected)?.run;
  // A train can link to a Run well beyond the first Workbench page.
  const linked = useQuery({
    queryKey: [profile, "run", selected, "latest"],
    queryFn: () => getRun(profile, selected ?? ""),
    enabled: fromTrain && !match,
    retry: false,
  });
  const current =
    match ??
    (fromTrain
      ? linked.data?.run_id === selected
        ? linked.data
        : undefined
      : rows.at(0)?.run);
  function select(id: string) {
    setSelected(id);
    hide(false);
    const url = new URL(window.location.href);
    url.searchParams.delete("train");
    url.searchParams.set("selected", id);
    window.history.replaceState(null, "", url);
  }
  const href = (id: string) =>
    `${root}/runs/${encodeURIComponent(id)}${search}`;
  return (
    <section className="space-y-2">
      <RunFilters root={root} search={search} />
      {fromTrain && !current && !linked.isPending && (
        <p role="status">
          所选 Run 未在当前列表中，请加载更多或清除筛选。{" "}
          <a href={href(selected)}>查看此 Run 的完整轨迹 →</a>
        </p>
      )}
      <div className="workbench run-desk" data-closed={hidden || !current}>
        <div className="min-w-0 space-y-2">
          <div
            className="run-controls"
            role="group"
            aria-label="Execution status"
          >
            {buckets.map((s) => {
              const count = views.filter((x) => x.status === s).length;
              return count ? (
                <button
                  type="button"
                  key={s}
                  aria-pressed={statuses.includes(s)}
                  data-bucket={s}
                  onClick={() => {
                    setStatuses(
                      statuses.includes(s)
                        ? statuses.filter((x) => x !== s)
                        : [...statuses, s],
                    );
                  }}
                >
                  {s} {count}
                </button>
              ) : null;
            })}
            <button
              type="button"
              onClick={() => {
                setStatuses([...buckets]);
              }}
            >
              All
            </button>
            <button
              type="button"
              onClick={() => {
                setStatuses([
                  "Blocked",
                  "Stalled",
                  "Running",
                  "Queued",
                  "Paused",
                ]);
              }}
            >
              Open only
            </button>
          </div>
          <div className="run-controls">
            <input
              type="search"
              aria-label="Search Runs"
              placeholder="Title, issue or Run ID"
              className={fieldClass}
              value={term}
              onChange={(e) => {
                searchFor(e.target.value);
              }}
            />
            {(["Project", "WF"] as const).map((key) => (
              <select
                key={key}
                aria-label={key === "WF" ? "Filter workflow" : "Filter project"}
                value={key === "WF" ? workflow : project}
                className={fieldClass}
                onChange={(e) => {
                  (key === "WF" ? setWorkflow : setProject)(e.target.value);
                }}
              >
                <option value="">
                  {key === "WF" ? "All workflows" : "All projects"}
                </option>
                {[
                  ...new Set(
                    views.map((row) => row.values[key]).filter(Boolean),
                  ),
                ]
                  .sort()
                  .map((value) => (
                    <option key={value}>{value}</option>
                  ))}
              </select>
            ))}
            <span>
              {rows.length} shown · {items.length} loaded
              {totals?.total != null ? ` / ${totals.total}` : ""}
            </span>
            {hasNextPage && (
              <span>Filters & sorting apply to loaded rows.</span>
            )}
            {hidden && current && (
              <button
                type="button"
                onClick={() => {
                  hide(false);
                }}
              >
                Show details
              </button>
            )}
          </div>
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
          {runs.isSuccess && !rows.length && (
            <p>
              {hasNextPage
                ? "No matching Runs on loaded pages."
                : "No runs match these filters."}
            </p>
          )}
          {items.length > 0 && (
            <RunTable
              {...{
                profile,
                rows,
                end,
                listKey,
                sort,
                setSort,
                select,
                href,
                now,
              }}
              selected={current?.run_id}
            />
          )}
          <div className="flex flex-wrap items-center gap-3">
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
        {!hidden && current && (
          <RunPane
            key={`${profile}:${current.run_id}:${current.revision}`}
            run={current}
            profile={profile}
            href={href(current.run_id)}
            notes={notes[current.run_id] ?? []}
            add={(text) => {
              setNotes((old) => ({
                ...old,
                [current.run_id]: [
                  ...(old[current.run_id] ?? []),
                  { id: crypto.randomUUID(), text },
                ],
              }));
            }}
            close={() => {
              hide(true);
            }}
          />
        )}
      </div>
    </section>
  );
}
