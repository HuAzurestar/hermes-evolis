import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { OpenSession } from "./OpenSession.js";
import { listRuns } from "../api/client.js";
import type { components, operations } from "../api.js";
import {
  Activity,
  ReadError,
  Timestamp,
  buttonClass,
  cellClass,
  fieldClass,
  linkClass,
  safeIssueLink,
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

type Run = components["schemas"]["RunSummary"];

function RunHeading({ run, root }: { run: Run; root: string }) {
  const issue = run.issue;
  const issueHref = safeIssueLink(issue?.url);
  const summaryPrefix = issue ? `${issue.identifier}: ` : undefined;
  const title =
    summaryPrefix && run.summary?.startsWith(summaryPrefix)
      ? run.summary.slice(summaryPrefix.length)
      : run.summary;
  const repo = run.repository;
  const pr = run.pr_number;
  const prHref =
    repo &&
    pr &&
    Number.isSafeInteger(pr) &&
    pr > 0 &&
    /^[A-Za-z0-9][A-Za-z0-9_.-]*\/[A-Za-z0-9][A-Za-z0-9_.-]*$/.test(repo) &&
    run.pr_url === `https://github.com/${repo}/pull/${String(pr)}`
      ? run.pr_url
      : null;
  return (
    <div className="space-y-1 wrap-anywhere">
      <a
        className={`${linkClass} font-semibold`}
        href={`${root}/runs/${encodeURIComponent(run.run_id)}`}
      >
        {title || issue?.identifier || "Untitled run"}
      </a>
      <div className="flex flex-wrap items-center gap-x-2 text-xs text-slate-600">
        {issue &&
          (issueHref ? (
            <a
              className={linkClass}
              href={issueHref}
              target="_blank"
              rel="noopener noreferrer"
            >
              {issue.identifier}
            </a>
          ) : (
            <span>{issue.identifier}</span>
          ))}
        {repo && <span>{repo}</span>}
        {prHref && (
          <a
            className={linkClass}
            href={prHref}
            target="_blank"
            rel="noopener noreferrer"
          >
            PR #{pr}
          </a>
        )}
        <code title={run.run_id}>{run.run_id.slice(0, 8)}</code>
      </div>
    </div>
  );
}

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
  const [pages, setPages] = useState<(string | undefined)[]>([undefined]);
  const cursor = pages.at(-1);
  const params = { ...filters, ...(cursor !== undefined && { cursor }) };
  const runs = useQuery({
    queryKey: [profile, "runs", params],
    queryFn: () => listRuns(profile, params),
  });
  const next = runs.data?.next_cursor;

  return (
    <section className="space-y-4">
      <h1 className="text-2xl font-semibold">Runs</h1>
      <form
        method="get"
        action={`${root}/runs`}
        className="flex flex-wrap items-end gap-3"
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
      {runs.isPending && <p role="status">Loading runs…</p>}
      {runs.isError && (
        <ReadError
          message="Could not load runs."
          retry={() => {
            void runs.refetch();
          }}
        />
      )}
      {runs.data?.items.length === 0 && <p>No runs match these filters.</p>}
      {!!runs.data?.items.length && (
        <div className="overflow-x-auto">
          <table aria-label="Runs" className="w-full text-left text-sm">
            <thead>
              <tr>
                <th scope="col" className={cellClass}>
                  Run
                </th>
                <th scope="col" className={`${cellClass} hidden lg:table-cell`}>
                  Workflow
                </th>
                <th scope="col" className={cellClass}>
                  Status
                </th>
                <th scope="col" className={`${cellClass} hidden sm:table-cell`}>
                  Task
                </th>
                <th scope="col" className={`${cellClass} hidden md:table-cell`}>
                  Updated
                </th>
              </tr>
            </thead>
            <tbody>
              {runs.data.items.map((run) => (
                <tr key={run.run_id}>
                  <th scope="row" className={`${cellClass} font-normal`}>
                    <RunHeading run={run} root={root} />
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
                    <span className="text-slate-600">({run.state})</span>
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
      <nav
        aria-label="Runs pagination"
        className="flex flex-wrap items-center gap-3"
      >
        <button
          className={buttonClass}
          type="button"
          disabled={pages.length === 1}
          onClick={() => {
            setPages((current) => current.slice(0, -1));
          }}
        >
          Previous
        </button>
        <span>Page {pages.length}</span>
        <button
          className={buttonClass}
          type="button"
          disabled={next == null || pages.includes(next) || runs.isFetching}
          onClick={() => {
            if (next != null)
              setPages((current) =>
                current.includes(next) ? current : [...current, next],
              );
          }}
        >
          Next
        </button>
        <button
          className={buttonClass}
          type="button"
          onClick={() => {
            if (cursor === undefined) void runs.refetch();
            else setPages([undefined]);
          }}
        >
          {cursor === undefined ? "Refresh" : "Back to first page"}
        </button>
      </nav>
    </section>
  );
}
