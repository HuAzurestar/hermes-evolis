import { WorkbenchShell } from "../WorkbenchShell.js";
import { Disclosure } from "../Disclosure.js";
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../api.js";
import { getRun, listRuns } from "../api/client.js";
import { dashboardMeta, profileScope } from "../route.js";
import { OpenSession } from "./OpenSession.js";
import { InteractionForm } from "./InteractionForm.js";
import { RunActions } from "./RunActions.js";
import { RunHeading } from "./RunHeading.js";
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

function ApprovalRow({
  run,
  root,
  profile,
}: {
  run: components["schemas"]["RunSummary"];
  root: string;
  profile: string;
}) {
  return (
    <li className="space-y-2 rounded border border-slate-500/25 p-3">
      <RunHeading run={run} href={`${root}/approvals?run=${run.run_id}`} />
      <p>
        {run.current_task ?? "No current task"} ·{" "}
        <Activity value={run.activity} />
      </p>
      {run.waiting_since && (
        <p className="text-sm">
          Waiting since <Timestamp value={run.waiting_since} />
        </p>
      )}
      <OpenSession {...run} profile={profile} />
    </li>
  );
}

function RunShortlist({ profile, root }: PageProps) {
  const [cursor, setCursor] = useState<string | null>(null);
  const params = {
    state: "B",
    sort: "waiting_asc",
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
  const pending = items.filter((run) => run.answerable);
  const other = items.filter((run) => !run.answerable);
  return (
    <section className="space-y-3" aria-label="Pending approvals and input">
      <h2 className="text-lg font-semibold">Pending approvals and input</h2>
      {pending.length === 0 ? (
        <p>No answerable requests on this page.</p>
      ) : (
        <ul className="space-y-2">
          {pending.map((run) => (
            <ApprovalRow
              key={run.run_id}
              run={run}
              root={root}
              profile={profile}
            />
          ))}
        </ul>
      )}
      {other.length > 0 && (
        <Disclosure
          className="rounded border border-slate-500/25 p-3"
          title={<> Other blocked Runs ({other.length}) </>}
        >
          <ul className="mt-2 space-y-2">
            {other.map((run) => (
              <ApprovalRow
                key={run.run_id}
                run={run}
                root={root}
                profile={profile}
              />
            ))}
          </ul>
        </Disclosure>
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
  root,
  runId,
  legacyRun,
}: {
  profile: string;
  root: string;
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
      <RunHeading run={run.data} href={`${root}/runs/${runId}`} />
      <p>
        Revision {run.data.revision} · <Activity value={run.data.activity} />
      </p>
      {run.data.run_id === runId && (
        <OpenSession {...run.data} profile={profile} />
      )}
      {receipt !== null && (
        <p role="status">Answer recorded at revision {receipt}.</p>
      )}
      {waitCause !== null && (
        <p role="status" className="rounded border border-amber-500/50 p-3">
          {waitCauses[waitCause]}
        </p>
      )}
      {csrf && (
        <RunActions profile={profile} runId={runId} csrf={csrf} recoveryOnly />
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
        Review and answer pending interactions, or recover an expired offer
        without answering it. Secret entry remains on the legacy Dashboard.
      </p>
      <div className="flex flex-wrap gap-4">
        {runId !== null && (
          <a className={linkClass} href={`${root}/approvals`}>
            Back to pending requests
          </a>
        )}
        <a className={linkClass} href={legacyRun}>
          {runId === null ? "Open legacy Runs" : "Open legacy Run"}
        </a>
      </div>
      {selection.length > 0 && runId === null && (
        <p role="alert">Invalid Run ID. Select a Run below.</p>
      )}
      <WorkbenchShell
        rail={<RunShortlist key={profile} profile={profile} root={root} />}
        context={
          <p>
            Use the original session or legacy Run for secret entry and host
            approvals that are not available here.
          </p>
        }
        railLabel="Approval inbox"
        contextLabel="Approval guidance"
      >
        {runId === null ? (
          <p>Select a pending request to review its current offer.</p>
        ) : (
          <RunApproval
            key={runId}
            profile={profile}
            root={root}
            runId={runId}
            legacyRun={legacyRun}
          />
        )}
      </WorkbenchShell>
    </div>
  );
}
