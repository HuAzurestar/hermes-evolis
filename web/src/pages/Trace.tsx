import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { useVirtualizer } from "@tanstack/react-virtual";
import { useMemo, useRef, useState } from "react";
import type { components } from "../api.js";
import { getEvents, getRun, getTree } from "../api/client.js";
import {
  Activity,
  ReadError,
  Timestamp,
  buttonClass,
  linkClass,
} from "./readViews.js";

type Schema = components["schemas"];
type View = "tree" | "events";
type TraceProps = { profile: string; runId: string; root: string };
type Row = {
  id: string;
  depth: number;
  label: string;
  occurredAt: string;
  detail: string | null;
  task: string | null;
  context: string | null;
};

const kindLabels = new Map([
  ["task.checkout", "Task checkout"],
  ["task_tool.started", "Task tool started"],
  ["task_tool.finished", "Task tool finished"],
  ["tool.started", "Tool started"],
  ["tool.finished", "Tool finished"],
  ["friction_detected", "Friction detected"],
  ["budget_guard_triggered", "Budget guard triggered"],
  ["human_wait_span", "Human wait"],
  ["host_approval_event", "Host approval event"],
  ["delivery_lifecycle", "Delivery lifecycle"],
  ["secret_used", "Secret used"],
  ["human_decision", "Human decision"],
]);
const waitLabels: Record<
  NonNullable<Schema["RunDetail"]["wait_cause"]>,
  string
> = {
  host_approval_timeout: "Host approval timed out",
  work_budget_exhausted: "Task budget exhausted; stop and resume to reset it",
  ci_not_triggered: "CI not triggered",
};

function treeRows(nodes: Schema["TrajectoryNode"][]): Row[] {
  const depths = new Map<string, number>();
  return nodes.flatMap((node) => {
    if (depths.has(node.node_id)) return [];
    const parentDepth =
      node.parent_id === null ? undefined : depths.get(node.parent_id);
    const depth = parentDepth === undefined ? 0 : parentDepth + 1;
    depths.set(node.node_id, depth);
    return [
      {
        id: node.node_id,
        depth,
        label: node.label,
        occurredAt: node.occurred_at,
        detail: node.narration,
        task: node.task_name,
        context: node.parent_id === null ? null : `Parent: ${node.parent_id}`,
      },
    ];
  });
}

function eventRows(events: Schema["TrajectoryEvent"][]): Row[] {
  const seen = new Set<string>();
  return events.flatMap((event) => {
    if (seen.has(event.event_id)) return [];
    seen.add(event.event_id);
    return [
      {
        id: event.event_id,
        depth: 0,
        label: kindLabels.get(event.kind) ?? "Trajectory event",
        occurredAt: event.occurred_at,
        detail: event.summary,
        task: event.task_name,
        context: [event.track, event.outcome]
          .filter((value) => value !== null)
          .join(" · "),
      },
    ];
  });
}

function VirtualRows({ rows, view }: { rows: Row[]; view: View }) {
  const viewport = useRef<HTMLDivElement>(null);
  const [selected, setSelected] = useState<string>();
  const rowHeight = 56;
  // The virtualizer tracks scrolling outside React's memoization model.
  // eslint-disable-next-line react-hooks/incompatible-library
  const virtualizer = useVirtualizer({
    count: rows.length,
    getScrollElement: () => viewport.current,
    estimateSize: () => rowHeight,
    getItemKey: (index) => rows[index]?.id ?? index,
    overscan: 6,
  });
  const inspected = rows.find((row) => row.id === selected);
  const label = view === "tree" ? "Narrated nodes" : "Redacted events";
  return (
    <>
      <p className="text-sm" role="status">
        {rows.length} {view === "tree" ? "nodes" : "events"} loaded.
      </p>
      {/* Keyboard users need a focusable viewport to scroll beyond the mounted rows. */}
      <div
        ref={viewport}
        className="h-[min(55vh,30rem)] overflow-auto rounded border border-slate-500/40"
        role="region"
        aria-label={label}
        // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex
        tabIndex={0}
      >
        <ol
          className="relative m-0 list-none p-0"
          style={{ height: virtualizer.getTotalSize() }}
        >
          {virtualizer.getVirtualItems().map((item) => {
            const row = rows[item.index];

            return (
              <li
                key={item.key}
                aria-posinset={item.index + 1}
                aria-setsize={rows.length}
                className="absolute inset-x-0 top-0 border-b border-slate-500/25"
                style={{
                  transform: `translateY(${String(item.start)}px)`,
                  height: rowHeight,
                }}
              >
                <button
                  type="button"
                  aria-pressed={row.id === selected}
                  onClick={() => {
                    setSelected((current) =>
                      current === row.id ? undefined : row.id,
                    );
                  }}
                  className="grid h-full w-full content-center text-left text-sm hover:bg-slate-500/10 focus-visible:outline focus-visible:-outline-offset-2"
                  style={{
                    paddingInlineStart: 12 + Math.min(row.depth, 12) * 12,
                    paddingInlineEnd: 12,
                  }}
                >
                  <span className="truncate font-medium">{row.label}</span>
                  <span className="truncate">
                    <Timestamp value={row.occurredAt} />
                    {row.task && ` · ${row.task}`}
                    {row.detail && ` · ${row.detail}`}
                  </span>
                </button>
              </li>
            );
          })}
        </ol>
      </div>
      {inspected && (
        <section
          aria-label="Selected trajectory entry"
          className="rounded border border-slate-500/40 p-3 text-sm"
        >
          <h3 className="font-semibold">{inspected.label}</h3>
          <p>
            <Timestamp value={inspected.occurredAt} />
            {inspected.task && ` · ${inspected.task}`}
          </p>
          {inspected.context && (
            <p className="break-all">{inspected.context}</p>
          )}
          {inspected.detail && (
            <p className="whitespace-pre-wrap break-words">
              {inspected.detail}
            </p>
          )}
        </section>
      )}
    </>
  );
}

const trajectoryRetry = { cancelRefetch: false };

function Trajectory({
  profile,
  runId,
  view,
}: {
  profile: string;
  runId: string;
  view: View;
}) {
  const tree = useInfiniteQuery({
    queryKey: [profile, "trajectory", runId, "tree"],
    enabled: view === "tree",
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) => getTree(profile, runId, pageParam),
    getNextPageParam: (last, _pages, _cursor, used) =>
      last.next_cursor !== null && !used.includes(last.next_cursor)
        ? last.next_cursor
        : undefined,
  });
  const events = useInfiniteQuery({
    queryKey: [profile, "trajectory", runId, "events"],
    enabled: view === "events",
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) => getEvents(profile, runId, pageParam),
    getNextPageParam: (last, _pages, _cursor, used) =>
      last.next_cursor !== null && !used.includes(last.next_cursor)
        ? last.next_cursor
        : undefined,
  });
  const query = view === "tree" ? tree : events;
  const rows = useMemo(
    () =>
      view === "tree"
        ? treeRows(tree.data?.pages.flatMap((page) => page.items) ?? [])
        : eventRows(events.data?.pages.flatMap((page) => page.items) ?? []),
    [view, tree.data, events.data],
  );
  const more = () => {
    void query.fetchNextPage(trajectoryRetry);
  };
  return (
    <div className="space-y-2">
      {query.isPending && <p role="status">Loading trajectory…</p>}
      {query.isError && (
        <ReadError
          message={
            query.isFetchNextPageError
              ? "Could not load more trajectory entries."
              : "Could not load trajectory."
          }
          retry={
            query.isFetchNextPageError
              ? more
              : () => {
                  void query.refetch();
                }
          }
        />
      )}
      {query.data && rows.length === 0 && <p>No trajectory entries.</p>}
      {rows.length > 0 && <VirtualRows key={view} rows={rows} view={view} />}
      {query.hasNextPage && !query.isFetchNextPageError && (
        <button
          className={buttonClass}
          type="button"
          disabled={query.isFetching}
          onClick={more}
        >
          {query.isFetchingNextPage ? "Loading more…" : "Load more"}
        </button>
      )}
    </div>
  );
}

function delegationIssueLink(value: string | null): string | null {
  if (!value || !value.startsWith("https://") || /[\\\s]/u.test(value))
    return null;
  try {
    const url = new URL(value);
    if (
      url.protocol !== "https:" ||
      !url.hostname ||
      url.username ||
      url.password ||
      url.search ||
      url.hash ||
      !/\/issues\/[^/]+\/?$/.test(url.pathname)
    )
      return null;
    return url.href;
  } catch {
    return null;
  }
}

function RunFacts({
  run,
  approvals,
}: {
  run: Schema["RunDetail"];
  approvals?: string;
}) {
  const wait = run.queued_delegation;
  const issueUrl = delegationIssueLink(wait?.issue_url ?? null);
  const interaction = run.pending_interaction;
  return (
    <>
      <dl className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-4">
        <div>
          <dt>Workflow</dt>
          <dd>{run.workflow_id}</dd>
        </div>
        <div>
          <dt>Revision</dt>
          <dd>{run.revision}</dd>
        </div>
        <div>
          <dt>Activity</dt>
          <dd>
            <Activity value={run.activity} />
          </dd>
        </div>
        <div>
          <dt>Control state</dt>
          <dd>{run.control_state.replaceAll("_", " ")}</dd>
        </div>
        <div>
          <dt>Current task</dt>
          <dd>{run.current_task ?? "—"}</dd>
        </div>
        <div>
          <dt>Task state</dt>
          <dd>{run.state}</dd>
        </div>
        <div>
          <dt>Created</dt>
          <dd>
            <Timestamp value={run.created_at} />
          </dd>
        </div>
        <div>
          <dt>Updated</dt>
          <dd>
            <Timestamp value={run.updated_at} />
          </dd>
        </div>
      </dl>
      {run.wait_cause !== null && (
        <p>Wait cause: {waitLabels[run.wait_cause]}</p>
      )}
      {wait && (
        <p>
          Queued delegation: {wait.target} ·{" "}
          {Math.floor(wait.wait_duration_ms / 1000).toLocaleString()} s waiting
          · {wait.retry_count} retries
          {issueUrl && (
            <>
              {" · "}
              <a
                className={linkClass}
                href={issueUrl}
                target="_blank"
                rel="noopener noreferrer"
              >
                Open delegation issue
              </a>
            </>
          )}
        </p>
      )}
      {approvals !== undefined && interaction && (
        <p>
          {interaction.kind === "approval" ? "Approval" : "Input"} pending for{" "}
          {interaction.task_name}.{" "}
          <a className={linkClass} href={approvals}>
            Open approvals
          </a>
        </p>
      )}
      <section className="space-y-1">
        <h2 className="font-semibold">Task states</h2>
        {Object.keys(run.task_states).length === 0 ? (
          <p>No task states recorded.</p>
        ) : (
          <dl className="space-y-1">
            {Object.entries(run.task_states).map(([task, state]) => (
              <div key={task} className="flex gap-2">
                <dt>{task}</dt>
                <dd>{state}</dd>
              </div>
            ))}
          </dl>
        )}
      </section>
    </>
  );
}

export default function Trace({ profile, runId, root }: TraceProps) {
  const value = new URLSearchParams(window.location.search).get("revision");
  const revision =
    value === null ? undefined : /^\d+$/.test(value) ? Number(value) : NaN;
  const valid = revision === undefined || Number.isSafeInteger(revision);
  const [view, setView] = useState<View>("tree");
  const run = useQuery({
    queryKey: [profile, "run", runId, revision ?? "latest"],
    enabled: valid,
    queryFn: () => getRun(profile, runId, revision),
  });
  const latest = `${root}/runs/${encodeURIComponent(runId)}`;
  return (
    <section className="space-y-4">
      <a className={linkClass} href={`${root}/runs`}>
        Back to runs
      </a>
      <h1 className="text-2xl font-semibold">Run trace</h1>
      <p className="break-all font-mono text-sm">{runId}</p>
      {!valid && <p role="alert">Invalid Run revision.</p>}
      {valid && run.isPending && <p role="status">Loading run…</p>}
      {valid && run.isError && (
        <ReadError
          message={
            revision === undefined
              ? "Could not load run."
              : "Could not load the requested Run revision."
          }
          retry={() => {
            void run.refetch();
          }}
        />
      )}
      {value !== null && (
        <p>
          <a className={linkClass} href={latest}>
            Open latest Run
          </a>
        </p>
      )}
      {valid && run.data && (
        <>
          {revision !== undefined && (
            <p>Viewing committed revision {revision}.</p>
          )}
          <RunFacts
            run={run.data}
            {...(revision === undefined && {
              approvals: `${root}/approvals?run=${encodeURIComponent(runId)}`,
            })}
          />
          {revision === undefined ? (
            <section className="space-y-3">
              <h2 className="text-lg font-semibold">Trajectory</h2>
              <div
                role="group"
                aria-label="Trajectory view"
                className="flex flex-wrap gap-2"
              >
                <button
                  type="button"
                  aria-pressed={view === "tree"}
                  className={buttonClass}
                  onClick={() => {
                    setView("tree");
                  }}
                >
                  Narrated tree
                </button>
                <button
                  type="button"
                  aria-pressed={view === "events"}
                  className={buttonClass}
                  onClick={() => {
                    setView("events");
                  }}
                >
                  Raw events (redacted)
                </button>
              </div>
              <Trajectory profile={profile} runId={runId} view={view} />
            </section>
          ) : (
            <p>Trajectory is available only on the latest Run.</p>
          )}
        </>
      )}
    </section>
  );
}
