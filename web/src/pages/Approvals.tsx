import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../api.js";
import { getRun, listRuns } from "../api/client.js";
import { dashboardMeta, profileScope } from "../route.js";
import { OpenSession } from "./OpenSession.js";
import { InteractionForm } from "./InteractionForm.js";
import { Activity, Timestamp, buttonClass, linkClass } from "./readViews.js";

type PageProps = { profile: string; root: string };
const runIdPattern = /^[0-9a-f]{32}$/;
const waitCauses: Record<
  NonNullable<components["schemas"]["RunDetail"]["wait_cause"]>,
  string
> = {
  host_approval_timeout:
    "The host approval request timed out. A timeout is not a decision.",
  ci_not_triggered:
    "CI did not start. Check the Run for recovery steps; this is not an approval request.",
  work_budget_exhausted:
    "The Task budget is exhausted. Stop and resume the Run to reset it; this is not an approval request.",
};

function RunShortlist({ profile, root }: PageProps) {
  const [cursor, setCursor] = useState<string | null>(null);
  const params = {
    state: "B",
    sort: "updated_desc",
    cursor: cursor ?? undefined,
  } as const;
  const runs = useQuery({
    queryKey: [profile, "runs", params],
    queryFn: () => listRuns(profile, params),
  });
  if (runs.isPending) return <p role="status">Loading blocked Runs…</p>;
  if (runs.isError)
    return (
      <>
        <p role="alert">
          Blocked Runs are unavailable. Use the legacy Runs page to continue.
        </p>
        {cursor !== null && (
          <button
            className={buttonClass}
            type="button"
            onClick={() => {
              setCursor(null);
            }}
          >
            Back to first page
          </button>
        )}
      </>
    );

  const items = runs.data.items.filter(({ run_id }) =>
    runIdPattern.test(run_id),
  );
  return (
    <section className="space-y-3" aria-label="Blocked Runs">
      <h2 className="text-lg font-semibold">Blocked Runs</h2>
      {items.length === 0 ? (
        <p>
          No blocked Runs on this page. Use the legacy Runs list for other Run
          states.
        </p>
      ) : (
        <ul className="space-y-2">
          {items.map((run) => (
            <li
              key={run.run_id}
              className="rounded border border-slate-500/25 p-3"
            >
              <a
                className={linkClass}
                href={`${root}/approvals?run=${run.run_id}`}
              >
                {run.workflow_id} · {run.run_id}
              </a>
              <p>
                {run.current_task ?? "No current task"} ·{" "}
                <Activity value={run.activity} />
              </p>
              <OpenSession {...run} />
            </li>
          ))}
        </ul>
      )}
      <div className="flex flex-wrap gap-2">
        {cursor !== null && (
          <button
            className={buttonClass}
            type="button"
            onClick={() => {
              setCursor(null);
            }}
          >
            First page
          </button>
        )}
        {runs.data.next_cursor !== null && runs.data.next_cursor !== cursor && (
          <button
            className={buttonClass}
            type="button"
            onClick={() => {
              setCursor(runs.data.next_cursor);
            }}
          >
            Next page
          </button>
        )}
      </div>
    </section>
  );
}

function RunApproval({
  profile,
  runId,
  legacyRun,
}: {
  profile: string;
  runId: string;
  legacyRun: string;
}) {
  const client = useQueryClient();
  const [receipt, setReceipt] = useState<number | null>(null);
  const csrf = dashboardMeta("csrf");
  const run = useQuery({
    queryKey: [profile, "run", runId],
    queryFn: () => getRun(profile, runId),
  });
  if (run.isPending) return <p role="status">Loading current Run state…</p>;
  if (run.isError)
    return (
      <p role="alert">
        Current Run state is unavailable. Open the legacy Run for details.
      </p>
    );

  const { pending_interaction: interaction, wait_cause: waitCause } = run.data;
  return (
    <section className="space-y-3" aria-label="Current Run interaction">
      <h2 className="text-lg font-semibold">{run.data.workflow_id}</h2>
      <p>
        Run {runId} · Revision {run.data.revision} ·{" "}
        <Activity value={run.data.activity} />
      </p>
      <OpenSession {...run.data} />
      {receipt !== null && (
        <p role="status">Answer recorded at revision {receipt}.</p>
      )}
      {waitCause !== null && (
        <p role="status" className="rounded border border-amber-500/50 p-3">
          {waitCauses[waitCause]}
        </p>
      )}
      {interaction === null ? (
        <p>No pending interaction is visible for this Run.</p>
      ) : (
        <div className="space-y-2 rounded border border-slate-500/25 p-3">
          <h3 className="font-semibold">
            {interaction.kind === "approval"
              ? "Approval requested"
              : "Input requested"}
          </h3>
          <p>Task: {interaction.task_name}</p>
          <p>{interaction.reason}</p>
          {interaction.kind === "approval" &&
            interaction.expires_at !== null && (
              <p>
                Offer expires: <Timestamp value={interaction.expires_at} />
              </p>
            )}
          {csrf ? (
            <InteractionForm
              key={`${interaction.interaction_id}:${run.data.revision}`}
              profile={profile}
              runId={runId}
              revision={run.data.revision}
              interaction={interaction}
              csrf={csrf}
              onReceipt={(revision) => {
                setReceipt(revision);
                void client.invalidateQueries({ queryKey: [profile] });
              }}
            />
          ) : (
            <p>Answering requires the authenticated operator Dashboard.</p>
          )}
          <p>
            <a className={linkClass} href={legacyRun}>
              Review the current offer on the legacy Run page
            </a>
          </p>
        </div>
      )}
    </section>
  );
}

export default function Approvals({ profile, root }: PageProps) {
  const legacy = `${profileScope(root)}/legacy`;
  const selection = new URLSearchParams(window.location.search).getAll("run");
  const runId =
    selection.length === 1 && runIdPattern.test(selection[0])
      ? selection[0]
      : null;
  const legacyRun =
    runId === null ? `${legacy}/runs` : `${legacy}/runs/${runId}`;
  return (
    <div className="space-y-4">
      <h1 className="text-2xl font-semibold">Approvals</h1>
      <p>
        Review and answer pending interactions. Recovery and secret entry remain
        on the legacy Dashboard.
      </p>
      <div className="flex flex-wrap gap-4">
        {runId !== null && (
          <a className={linkClass} href={`${root}/approvals`}>
            Back to blocked Runs
          </a>
        )}
        <a className={linkClass} href={legacyRun}>
          {runId === null ? "Open legacy Runs" : "Open legacy Run"}
        </a>
      </div>
      {selection.length > 0 && runId === null && (
        <p role="alert">Invalid Run ID. Select a Run below.</p>
      )}
      {runId === null ? (
        <RunShortlist key={profile} profile={profile} root={root} />
      ) : (
        <RunApproval profile={profile} runId={runId} legacyRun={legacyRun} />
      )}
    </div>
  );
}
