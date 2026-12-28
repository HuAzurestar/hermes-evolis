import { useState, useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "../api.js";
import { getRunSummary, getRun } from "../api/client.js";
import { dashboardMeta, profileRunsPath } from "../route.js";
import { trainQuery } from "../api/fleet.js";
import { receiptFor, receiptLabel } from "./train/layout.js";
import { Disclosure } from "../Disclosure.js";
import { RunActions } from "./RunActions.js";
import { HostApprovals } from "./HostApprovals.js";
import { InteractionForm } from "./InteractionForm.js";
import { RunHeading } from "./RunHeading.js";
import { RunAttention } from "./RunAttention.js";
import { OpenSession } from "./OpenSession.js";
import { TaskEvidence } from "./TaskEvidence.js";
import { BlobEvidence, Milestones } from "./RunWorkspace.js";
import {
  buttonClass,
  fieldClass,
  linkClass,
  ReadError,
  TaskStateLabel,
} from "./readViews.js";
import { bucket, type Row } from "./runRows.js";

type Summary = components["schemas"]["RunDisclosureSummary"];
interface Scope {
  profile: string;
  run: Row;
}
export function present(value: unknown) {
  return value != null && (typeof value !== "string" || value.trim() !== "");
}
// Explicit scalar allowlist: never serialize the API object or session fields.
export function safeFields(run: Row, summary?: Summary) {
  const fields = {
    Workflow: run.workflow_id,
    Project: run.project_label ?? run.project_id,
    Repository: run.repository,
    Task: run.current_task,
    Host: run.host_kind,
    Control: run.control_state,
    Updated: run.updated_at,
    Created: run.created_at,
    Revision: run.revision,
    State: run.state,
    Execution: run.execution_state,
    Reason: run.execution_reason,
    Observation: run.observation_reason,
    Answerable: run.answerable,
    "Evidence truncated": summary?.blobs_truncated,
  };
  return Object.fromEntries(
    Object.entries(fields).filter(([, v]) => present(v)),
  );
}
function LiveControls({
  profile,
  run,
  summary,
  expired,
}: { summary: Summary; expired: boolean } & Scope) {
  const client = useQueryClient();
  const runId = run.run_id;
  const result = useQuery({
    queryKey: [profile, "run", runId, "latest"],
    queryFn: () => getRun(profile, runId),
    refetchOnMount: "always",
    staleTime: 0,
  });
  const current = result.data;
  const csrf = dashboardMeta("csrf");
  if (result.isFetching) return <p role="status">Checking current Run…</p>;
  if (result.isError)
    return (
      <ReadError
        message="Cannot verify current Run."
        retry={() => void result.refetch()}
      />
    );
  if (
    !current ||
    current.run_id !== runId ||
    current.revision !== summary.revision ||
    current.workflow_id !== run.workflow_id
  )
    return <p role="alert">Run changed. Refresh before taking action.</p>;
  const offer = current.pending_interaction;
  return (
    <div className="space-y-3">
      <RunAttention run={current} />
      {offer && (
        <div className="dashboard-panel">
          <strong>{offer.reason}</strong>
          {offer.kind === "approval" &&
          (expired ||
            (offer.expires_at !== null &&
              !Number.isFinite(Date.parse(offer.expires_at)))) ? (
            <p role="alert">
              Approval offer expired. Refresh to verify the current request.
            </p>
          ) : csrf && current.answerable ? (
            <InteractionForm
              key={`${offer.interaction_id}:${current.revision}`}
              profile={profile}
              runId={runId}
              revision={current.revision}
              interaction={offer}
              csrf={csrf}
              onReceipt={() =>
                void client.invalidateQueries({ queryKey: [profile] })
              }
            />
          ) : (
            <p>No verified response available.</p>
          )}
        </div>
      )}
      {csrf ? (
        <>
          <RunActions
            profile={profile}
            runId={runId}
            revision={current.revision}
            csrf={csrf}
          />
          {current.host_kind === "hermes" &&
            current.observation_reason !== "session_not_local" &&
            current.control_state === "active" && (
              <HostApprovals
                profile={profile}
                runId={runId}
                revision={current.revision}
                csrf={csrf}
              />
            )}
        </>
      ) : (
        <p>Authenticated Dashboard required.</p>
      )}
    </div>
  );
}
function Steps({
  profile,
  run,
  summary,
  task,
  select,
}: Scope & { summary: Summary; task: string; select: (v: string) => void }) {
  const [tab, setTab] = useState("Milestones");
  const runId = run.run_id;
  return (
    <>
      <div className="step-strip" role="group" aria-label="Workflow steps">
        {summary.checkout_steps.map((step) => (
          <button
            type="button"
            key={step.task_name}
            aria-pressed={step.task_name === task}
            data-state={step.state}
            onClick={() => {
              select(task === step.task_name ? "" : step.task_name);
            }}
            title={`${step.task_name} · ${step.stage ?? step.state}`}
          >
            <span>{step.task_name}</span>
            <span className="sr-only">
              <TaskStateLabel value={step.state} />
            </span>
          </button>
        ))}
      </div>
      <section className="dashboard-panel space-y-2">
        {task ? (
          <button
            className={linkClass}
            type="button"
            onClick={() => {
              select("");
            }}
          >
            {task} · All steps ×
          </button>
        ) : (
          <strong>All steps</strong>
        )}
        <div className="flex gap-2">
          {["Milestones", "Evidence"].map((t) => (
            <button
              key={t}
              className="segment"
              type="button"
              aria-pressed={t === tab}
              onClick={() => {
                setTab(t);
              }}
            >
              {t}
            </button>
          ))}
        </div>
        {tab === "Milestones" ? (
          <Milestones profile={profile} runId={runId} task={task} />
        ) : task ? (
          <TaskEvidence
            key={task}
            profile={profile}
            runId={runId}
            task={task}
          />
        ) : (
          <>
            <BlobEvidence
              profile={profile}
              runId={runId}
              items={summary.blobs}
              truncated={summary.blobs_truncated}
            />
            <p>Choose a step for its submitted evidence.</p>
          </>
        )}
      </section>
    </>
  );
}
export function RunPane({
  profile,
  run,
  href,
  notes,
  add,
  close,
}: Scope & {
  href: string;
  notes: { id: string; text: string }[];
  add: (t: string) => void;
  close: () => void;
}) {
  const [task, select] = useState("");
  const id = run.run_id;
  const trains = useQuery({ ...trainQuery(profile), staleTime: 5000 });
  const trainPath = profileRunsPath(href.split("/runs/")[0], profile)?.replace(
    /\/runs$/,
    "/train",
  );
  const client = useQueryClient();
  const query = useQuery({
    queryKey: [profile, "run", id, "summary", run.revision],
    queryFn: ({ signal }) => getRunSummary(profile, id, signal),
    staleTime: 0,
    refetchOnMount: "always",
  });
  const data = query.data;
  const summary =
    query.isSuccess &&
    data &&
    data.run_id === id &&
    data.workflow_id === run.workflow_id &&
    data.revision === run.revision
      ? data
      : undefined;
  const approval = summary?.approval;
  const expires = approval?.expires_at;
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!expires) return;
    const remaining = Date.parse(expires) - Date.now();
    if (!Number.isFinite(remaining) || Date.parse(expires) <= now) return;
    const timer = setTimeout(
      () => {
        setNow(Date.now());
      },
      Math.max(1, Math.min(remaining + 10, 2147483647)),
    );
    return () => {
      clearTimeout(timer);
    };
  }, [expires, now]);
  const expired =
    approval?.status === "expired" || (expires && !(Date.parse(expires) > now));
  const fields = safeFields(run, summary);
  const refresh = () => {
    void client.invalidateQueries({ queryKey: [profile, "runs"] });
    void client.invalidateQueries({ queryKey: [profile, "run", id] });
  };
  return (
    <aside
      aria-label="Selected Run"
      className="run-pane dashboard-panel space-y-3"
      data-run={id}
      data-ready={!!summary && !query.isFetching}
    >
      <div className="flex items-center gap-3">
        <strong data-bucket={bucket(run)}>{bucket(run)}</strong>
        <a className={linkClass} href={href}>
          Full trace ↗
        </a>
        <button className="ml-auto" type="button" onClick={refresh}>
          Refresh
        </button>
        <button type="button" onClick={close}>
          Close ×
        </button>
      </div>
      <RunHeading run={run} labelId />
      {trainPath &&
        trains.isSuccess &&
        trains.data.map((t) => {
          const node = t.nodes.find(
            (n) =>
              n.run_id === id ||
              n.promotion_run_id === id ||
              receiptFor(t, n.run_id)?.promotion_run_id === id,
          );
          if (!node) return null;
          const label = receiptLabel(t, node);
          return (
            <div key={t.train_id}>
              <a
                className={linkClass}
                href={`${trainPath}?train=${t.train_id}&node=${encodeURIComponent(node.run_id)}`}
              >
                关联列车 · {t.name} →
              </a>
              {label && <small>{label}</small>}
            </div>
          );
        })}
      <OpenSession {...run} profile={profile} compact allowCopy />
      <div className="run-reason">
        {expired ? (
          <strong>Approval expired</strong>
        ) : (
          <RunAttention run={run} />
        )}
        {approval && (
          <p>
            Approval · {expired ? "Expired" : approval.status}{" "}
            {expires && <time>{expires}</time>}
            <br />
            Candidate <code>{approval.candidate_head}</code>
          </p>
        )}
      </div>
      {query.isFetching && <p role="status">Reading summary…</p>}
      {query.isError && (
        <ReadError message="Summary unavailable." retry={refresh} />
      )}
      {query.isSuccess && !summary && (
        <p role="alert">
          Summary does not match this Run revision. Refresh to verify.
        </p>
      )}
      {summary && (
        <>
          {!query.isFetching && (
            <Disclosure title="Actions & input">
              <LiveControls
                profile={profile}
                run={run}
                summary={summary}
                expired={!!expired}
              />
            </Disclosure>
          )}
          <Steps
            run={run}
            profile={profile}
            summary={summary}
            task={task}
            select={select}
          />
        </>
      )}
      <dl className="run-cards">
        {Object.entries(fields)
          .filter(
            ([key]) => !["Answerable", "Evidence truncated"].includes(key),
          )
          .map(([key, value]) => (
            <div key={key}>
              <dt>{key}</dt>
              <dd>{String(value)}</dd>
            </div>
          ))}
      </dl>
      <Disclosure title="Workflow notes · 仅本页暂存">
        <ul>
          {notes.map((note) => (
            <li key={note.id}>{note.text}</li>
          ))}
        </ul>
        <form
          className="flex gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            const form = event.currentTarget;
            const entry = new FormData(form).get("note");
            const text = typeof entry === "string" ? entry.trim() : "";
            if (text) {
              add(`${task || "Run"} · ${text}`);
              form.reset();
            }
          }}
        >
          <input
            aria-label="Note"
            name="note"
            className={`${fieldClass} min-w-0 flex-1`}
            placeholder={task || "Run"}
            required
            maxLength={400}
          />
          <button className={buttonClass} type="submit">
            Add
          </button>
        </form>
      </Disclosure>
      <Disclosure title="Raw fields · 脱敏字段">
        <pre className="whitespace-pre-wrap">
          {JSON.stringify({ run_id: id, ...fields }, null, 2)}
        </pre>
      </Disclosure>
    </aside>
  );
}
