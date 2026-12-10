import { WorkbenchShell } from "../WorkbenchShell.js";
import { BlobEvidence, Milestones, RunRail } from "./RunWorkspace.js";
import { InteractionForm } from "./InteractionForm.js";
import { Disclosure } from "../Disclosure.js";
import {
  useInfiniteQuery,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useVirtualizer } from "@tanstack/react-virtual";
import { useMemo, useRef, useState } from "react";
import type { components } from "../api.js";
import { getEvents, getRun, getRunSummary, getTree } from "../api/client.js";
import { TaskEvidence } from "./TaskEvidence.js";
import { RunActions } from "./RunActions.js";
import { FeedbackForm } from "./FeedbackForm.js";
import { RunHeading } from "./RunHeading.js";
import { OpenSession } from "./OpenSession.js";
import { BenchmarkPreview } from "./BenchmarkPreview.js";
import { dashboardMeta } from "../route.js";
import {
  Activity,
  IndexUnavailable,
  ReadError,
  indexUnavailable,
  Timestamp,
  TaskStateLabel,
  buttonClass,
  linkClass,
  safeIssueLink,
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
  let lastGroup: string | null = null;
  return events.flatMap((event) => {
    if (seen.has(event.event_id)) return [];
    seen.add(event.event_id);
    const group = event.turn_group ?? null;
    const startsTurn = group !== null && group !== lastGroup;
    lastGroup = group;
    return [
      ...(startsTurn
        ? [
            {
              id: `header-${event.event_id}`,
              depth: 0,
              label: "Turn",
              occurredAt: event.occurred_at,
              detail: null,
              task: event.task_name,
              context: null,
            },
          ]
        : []),
      {
        id: event.event_id,
        depth: group === null ? 0 : 1,
        label: event.summary ?? "Recorded event",
        occurredAt: event.occurred_at,
        detail: event.model ?? event.tool ?? null,
        task: event.task_name,
        context: [
          event.track,
          event.kind,
          event.outcome,
          event.provider,
          event.model,
          event.tool,
          event.duration_ms != null ? `${event.duration_ms} ms` : null,
          event.input_tokens != null
            ? `${event.input_tokens} input tokens`
            : null,
          event.output_tokens != null
            ? `${event.output_tokens} output tokens`
            : null,
        ]
          .filter(Boolean)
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
    refetchInterval: ({ state }) =>
      indexUnavailable(state.error) ? 3000 : false,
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
    refetchInterval: ({ state }) =>
      indexUnavailable(state.error) ? 3000 : false,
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
      {indexUnavailable(query.error) && <IndexUnavailable />}
      {query.isError && !indexUnavailable(query.error) && (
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

function RunFacts({
  run,
  approvals,
  liveProfile,
}: {
  run: Schema["RunDetail"];
  approvals?: string;
  liveProfile?: string;
}) {
  const wait = run.queued_delegation;
  const issueUrl = safeIssueLink(wait?.issue_url);
  const interaction = run.pending_interaction;
  return (
    <>
      <dl className="grid grid-cols-2 gap-3 wrap-anywhere md:grid-cols-3 xl:grid-cols-2">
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
          <dd>
            <TaskStateLabel value={run.state} />
          </dd>
        </div>
        <div>
          <dt>Created</dt>
          <dd>
            <Timestamp value={run.created_at} />
          </dd>
        </div>
        <div>
          <dt>
            Updated{" "}
            <span className="block text-xs">Last committed Run change</span>
          </dt>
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
      {approvals !== undefined &&
        run.activity === "awaiting_human" &&
        !interaction && (
          <p role="status">
            This Run is waiting for input, but no form is available here. Check
            the Run’s legacy view or original session.
          </p>
        )}
      <section className="space-y-1">
        <h2 className="font-semibold">Workflow steps</h2>
        {Object.keys(run.task_states).length === 0 ? (
          <p>No task states recorded.</p>
        ) : (
          <dl className="space-y-1">
            {Object.entries(run.task_states).map(([task, state]) => (
              <div
                key={task}
                className="flex flex-wrap gap-2"
                aria-current={run.current_task === task ? "step" : undefined}
              >
                <dt>{task}</dt>
                <dd className="min-w-0">
                  <TaskStateLabel value={state} />
                  {liveProfile !== undefined && (
                    <TaskEvidence
                      profile={liveProfile}
                      runId={run.run_id}
                      task={task}
                    />
                  )}
                </dd>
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
  const csrf = dashboardMeta("csrf");
  const client = useQueryClient();
  const summary = useQuery({
    queryKey: [profile, "run", runId, "summary"],
    enabled: valid && revision === undefined,
    queryFn: () => getRunSummary(profile, runId),
  });
  const interaction =
    revision === undefined ? run.data?.pending_interaction : null;
  const runRevision = run.data?.revision;
  return (
    <section className="space-y-4">
      <WorkbenchShell
        rail={<RunRail profile={profile} root={root} runId={runId} />}
        railLabel="Recent Runs"
        contextLabel="Run milestones and evidence"
        context={
          revision === undefined && valid ? (
            <div className="space-y-4">
              <Milestones profile={profile} runId={runId} />
              {summary.data && (
                <>
                  <section>
                    <h2>Checkout progress</h2>
                    <ol>
                      {summary.data.checkout_steps.map((step) => (
                        <li key={step.task_name}>
                          {step.task_name} ·{" "}
                          <TaskStateLabel value={step.state} />
                          {step.stage && ` · ${step.stage}`}
                        </li>
                      ))}
                    </ol>
                  </section>
                  <BlobEvidence
                    profile={profile}
                    runId={runId}
                    items={summary.data.blobs}
                    truncated={summary.data.blobs_truncated}
                  />
                </>
              )}
              {summary.isError && (
                <p role="alert">
                  Checkout summary and blob references unavailable.
                </p>
              )}
            </div>
          ) : (
            <p>Live context is available only on the latest Run.</p>
          )
        }
      >
        <div className="space-y-4">
          {run.data ? (
            <RunHeading run={run.data} />
          ) : (
            <h1 className="text-2xl font-semibold">Run trace</h1>
          )}
          <Disclosure
            className="text-sm"
            title={
              <>
                {" "}
                Run ID <code>{runId.slice(0, 8)}</code>{" "}
              </>
            }
          >
            <code className="break-all">{runId}</code>
          </Disclosure>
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
              {revision === undefined && <OpenSession {...run.data} />}
              {revision !== undefined && (
                <p>Viewing committed revision {revision}.</p>
              )}
              <div className="grid gap-5">
                <aside aria-label="Run details" className="min-w-0 space-y-4">
                  <RunFacts
                    run={run.data}
                    {...(revision === undefined && {
                      approvals: `${root}/approvals?run=${encodeURIComponent(runId)}`,
                      liveProfile: profile,
                    })}
                  />
                  {interaction && runRevision !== undefined && (
                    <div className="dashboard-panel space-y-2">
                      <h2>
                        {interaction.kind === "approval"
                          ? "Review this approval"
                          : "Provide the requested input"}
                      </h2>
                      <p>{interaction.reason}</p>
                      {csrf ? (
                        <InteractionForm
                          key={`${interaction.interaction_id}:${String(runRevision)}`}
                          profile={profile}
                          runId={runId}
                          revision={runRevision}
                          interaction={interaction}
                          csrf={csrf}
                          onReceipt={() => {
                            void client.invalidateQueries({
                              queryKey: [profile],
                            });
                          }}
                        />
                      ) : (
                        <p>
                          Answering requires the authenticated operator
                          Dashboard.
                        </p>
                      )}
                    </div>
                  )}
                  {revision === undefined && csrf && (
                    <>
                      <RunActions profile={profile} runId={runId} csrf={csrf} />
                      <FeedbackForm
                        profile={profile}
                        runId={runId}
                        csrf={csrf}
                        tasks={Object.keys(run.data.task_states)}
                      />
                    </>
                  )}
                </aside>
                {revision === undefined ? (
                  <section className="min-w-0 space-y-3">
                    <BenchmarkPreview
                      profile={profile}
                      runId={runId}
                      tasks={Object.keys(run.data.task_states)}
                    />
                    <h2 className="text-lg font-semibold">Trajectory</h2>
                    <Disclosure title="Inspect Turn details">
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
                    </Disclosure>
                  </section>
                ) : (
                  <p>Trajectory is available only on the latest Run.</p>
                )}
              </div>
            </>
          )}
        </div>
      </WorkbenchShell>
    </section>
  );
}
