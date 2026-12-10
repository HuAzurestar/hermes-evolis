import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import type { components } from "../api.js";
import { getDailyRollups, getHotspotRuns } from "../api/client.js";
import { WorkbenchShell } from "../WorkbenchShell.js";
import { IndexUnavailable, indexUnavailable, linkClass } from "./readViews.js";

type Schema = components["schemas"];
const windows = ["7d", "30d", "90d"] as const;
const stats = [
  ["runs_completed", "Runs completed"],
  ["errors", "Errors"],
  ["usage_samples", "Usage samples"],
  ["input_tokens", "Input tokens"],
  ["output_tokens", "Output tokens"],
  ["cost_samples", "Cost samples"],
  ["cost_usd", "Cost · USD"],
  ["cost_cny", "Cost · CNY"],
] as const;
const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 4 });
function display(value: number | null) {
  return value === null ? "—" : number.format(value);
}

function HotspotRuns({
  profile,
  root,
  item,
  since,
  until,
}: {
  profile: string;
  root: string;
  item: Schema["Hotspot"];
  since: string;
  until: string;
}) {
  const query = useInfiniteQuery({
    queryKey: [
      profile,
      "insights",
      "hotspot",
      since,
      until,
      item.repository,
      item.workflow,
      item.task,
      item.subtype,
    ],
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) =>
      getHotspotRuns(profile, {
        since: `${since}T00:00:00Z`,
        until: `${until}T00:00:00Z`,
        workflow_id: item.workflow,
        repository: item.repository ?? undefined,
        task: item.task ?? undefined,
        subtype: item.subtype,
        cursor: pageParam,
      }),
    getNextPageParam: (page, _, _param, used) =>
      page.next_cursor && !used.includes(page.next_cursor)
        ? page.next_cursor
        : undefined,
  });
  const rows = new Map(
    query.data?.pages.flatMap((page) =>
      page.items.map((row) => [row.run_id, row] as const),
    ),
  );
  return (
    <div className="space-y-2" aria-live="polite">
      <h3>
        {item.subtype} · {item.workflow}
      </h3>
      {query.isPending && <p role="status">Loading matching Runs…</p>}
      {query.isError && <p role="alert">Could not load matching Runs.</p>}
      {query.data && !query.data.pages[0]?.complete && <p>Index incomplete.</p>}
      {query.isSuccess && !rows.size && (
        <p>No current indexed Run references.</p>
      )}
      <ul>
        {[...rows.values()].map((row) => (
          <li key={row.run_id}>
            <a
              className={linkClass}
              href={`${root}/runs/${row.run_id}?revision=${String(row.revision)}`}
            >
              Run {row.run_id.slice(0, 8)} · r{row.revision}
            </a>
          </li>
        ))}
      </ul>
      {query.hasNextPage && (
        <button
          type="button"
          disabled={query.isFetching}
          onClick={() => {
            void query.fetchNextPage();
          }}
        >
          More matching Runs
        </button>
      )}
    </div>
  );
}

export function DailyInsights({
  profile,
  root,
}: {
  profile: string;
  root: string;
}) {
  const [window, setWindow] = useState<(typeof windows)[number]>("7d");
  const [a, setA] = useState("");
  const [b, setB] = useState("");
  const [selected, select] = useState<Schema["Hotspot"]>();
  const query = useQuery({
    queryKey: [profile, "insights", "daily", window],
    queryFn: () => getDailyRollups(profile, { window }),
    refetchInterval: ({ state }) =>
      indexUnavailable(state.error) ? 3000 : false,
  });
  const data = query.data;
  const versions = Array.from(
    new Set(
      data?.days.flatMap((day) =>
        day.evolis_version ? [day.evolis_version] : [],
      ),
    ),
  ).sort();
  const specA = versions.includes(a) ? a : undefined;
  const specB = versions.includes(b) && a !== b ? b : undefined;
  const qa = useQuery({
    queryKey: [profile, "insights", "daily", window, specA],
    enabled: !!specA,
    queryFn: () => getDailyRollups(profile, { window, evolis_version: specA }),
  });
  const qb = useQuery({
    queryKey: [profile, "insights", "daily", window, specB],
    enabled: !!specB,
    queryFn: () => getDailyRollups(profile, { window, evolis_version: specB }),
  });
  const hasHotspot =
    selected &&
    data?.hotspots.some(
      (row) =>
        row.repository === selected.repository &&
        row.workflow === selected.workflow &&
        row.task === selected.task &&
        row.subtype === selected.subtype,
    );
  return (
    <WorkbenchShell
      railLabel="Insights filters"
      contextLabel="Daily hotspots"
      rail={
        <div className="space-y-3">
          <h2>Time & version</h2>
          <label className="grid gap-1">
            UTC window
            <select
              value={window}
              onChange={(event) => {
                setWindow(
                  windows.find((name) => name === event.target.value) ?? "7d",
                );
                select(undefined);
              }}
            >
              {windows.map((name) => (
                <option key={name}>{name}</option>
              ))}
            </select>
          </label>
          {(
            [
              ["Version A", a, setA],
              ["Version B", b, setB],
            ] as const
          ).map(([label, val, setter]) => (
            <label key={label} className="grid gap-1">
              {label}
              <select
                value={versions.includes(val) ? val : ""}
                onChange={(event) => {
                  setter(event.target.value);
                }}
              >
                <option value="">Select recorded version</option>
                {versions.map((name) => (
                  <option key={name}>{name}</option>
                ))}
              </select>
            </label>
          ))}
          {a && a === b && <p>Select two different versions.</p>}
        </div>
      }
      context={
        <div className="space-y-2">
          <h2>Daily hotspots</h2>
          {data?.hotspots.map((row) => (
            <button
              type="button"
              className="block w-full text-left"
              key={JSON.stringify([
                row.repository,
                row.workflow,
                row.task,
                row.subtype,
              ])}
              aria-pressed={
                !!hasHotspot &&
                selected.repository === row.repository &&
                selected.workflow === row.workflow &&
                selected.task === row.task &&
                selected.subtype === row.subtype
              }
              onClick={() => {
                select(row);
              }}
            >
              {row.count} · {row.subtype}
              <br />
              <small>
                {row.repository ?? "No repository"} · {row.workflow} ·{" "}
                {row.task ?? "Run"}
              </small>
            </button>
          ))}
          {data && !data.hotspots.length && (
            <p>No indexed hotspots in this window.</p>
          )}
          {selected && hasHotspot && data && (
            <HotspotRuns
              profile={profile}
              root={root}
              item={selected}
              since={data.since}
              until={data.until}
            />
          )}
        </div>
      }
    >
      <section className="space-y-2" aria-label="Daily rollups">
        <h2>Daily rollups</h2>
        {query.isPending && <p role="status">Loading daily rollups…</p>}
        {indexUnavailable(query.error) ? (
          <IndexUnavailable />
        ) : (
          query.isError && <p role="alert">Daily rollups unavailable.</p>
        )}
        {data && (
          <>
            <p>
              {data.since} to {data.until} (exclusive), UTC
            </p>
            {!data.complete && (
              <p role="status">
                Index incomplete; totals may omit observations.
              </p>
            )}
            {data.days.length === 0 && <p>No daily buckets in this window.</p>}
            <p>
              — means unreported. Costs combine recorded values and configured
              estimates. Version totals exclude observations without that
              recorded version.
            </p>
            {(qa.isError || qb.isError) && (
              <p role="alert">
                A version query failed; comparison is incomplete.
              </p>
            )}
            {((specA && qa.isPending) || (specB && qb.isPending)) && (
              <p role="status">Loading version totals…</p>
            )}
            {((qa.data && !qa.data.complete) ||
              (qb.data && !qb.data.complete)) && (
              <p>One or both version totals use an incomplete index.</p>
            )}
            <div className="overflow-x-auto">
              <table className="w-full text-left text-sm">
                <caption className="sr-only">Indexed window totals</caption>
                <thead>
                  <tr>
                    <th scope="col">Metric</th>
                    <th scope="col">All</th>
                    {specA && <th scope="col">A · {specA}</th>}
                    {specB && <th scope="col">B · {specB}</th>}
                  </tr>
                </thead>
                <tbody>
                  {stats.map(([key, label]) => (
                    <tr key={key} className="border-t border-slate-200">
                      <th className="py-2" scope="row">
                        {label}
                      </th>
                      <td>{display(data.totals[key])}</td>
                      {specA && (
                        <td>{display(qa.data?.totals[key] ?? null)}</td>
                      )}
                      {specB && (
                        <td>{display(qb.data?.totals[key] ?? null)}</td>
                      )}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        )}
      </section>
    </WorkbenchShell>
  );
}
