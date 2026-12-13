import { WorkbenchShell } from "../WorkbenchShell.js";
import { BlobEvidence, Milestones, RunRail } from "./RunWorkspace.js";
import { InteractionForm } from "./InteractionForm.js";
import { Disclosure } from "../Disclosure.js";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Trajectory, type View } from "./Trajectory.js";
import type { components } from "../api.js";
import { getRun, getRunSummary } from "../api/client.js";
import { TaskEvidence } from "./TaskEvidence.js";
import { RunAttention } from "./RunAttention.js";
import { RunActions } from "./RunActions.js";
import { HostApprovals } from "./HostApprovals.js";
import { FeedbackForm } from "./FeedbackForm.js";
import { RunHeading } from "./RunHeading.js";
import { OpenSession } from "./OpenSession.js";
import { BenchmarkPreview } from "./BenchmarkPreview.js";
import { dashboardMeta } from "../route.js";
import { worksetSearch } from "./RunWorkset.js";
import {
  ReadError,
  Timestamp,
  TaskStateLabel,
  buttonClass,
  linkClass,
  safeIssueLink,
} from "./readViews.js";

type Schema = components["schemas"];
type TraceProps = { profile: string; runId: string; root: string };

const waitLabels: Record<
  NonNullable<Schema["RunDetail"]["wait_cause"]>,
  string
> = {
  host_approval_timeout: "Host approval timed out",
  work_budget_exhausted: "Task budget exhausted; stop and resume to reset it",
  ci_not_triggered: "CI not triggered",
};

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
          <dt>Operator attention</dt>
          <dd>
            <RunAttention run={run} />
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
  const latest = `${root}/runs/${encodeURIComponent(runId)}${worksetSearch(window.location.search)}`;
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
  const liveRun =
    revision === undefined && run.isSuccess && run.data.run_id === runId
      ? run.data
      : null;
  return (
    <section className="space-y-4">
      <WorkbenchShell
        rail={
          <RunRail
            profile={profile}
            root={root}
            runId={runId}
            showSessions={revision === undefined}
            liveRun={liveRun}
          />
        }
        railLabel="Run workset"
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
              {liveRun && <OpenSession {...liveRun} profile={profile} />}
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
                      {run.data.host_kind === "hermes" &&
                        run.data.observation_reason !== "session_not_local" &&
                        run.data.control_state === "active" && (
                          <HostApprovals
                            key={`${runId}:${String(run.data.revision)}`}
                            profile={profile}
                            runId={runId}
                            csrf={csrf}
                            revision={run.data.revision}
                          />
                        )}
                      <p className="text-sm">
                        Run feedback records an observation; it does not answer
                        an Input Request, send a host message, or restart the
                        session. Direct host messaging and session restart are
                        not offered here.
                      </p>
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
