import type { components } from "../api.js";

type Schema = components["schemas"];
type Run = Schema["RunSummary"] | Schema["RunDetail"];

export function runAttention(run: Run): { status: string; next?: string } {
  switch (run.control_state) {
    case "completed":
      return { status: "Completed" };
    case "cancelled":
      return { status: "Cancelled" };
    case "failed":
      return {
        status: "Failed",
        next: "Inspect the failed step and available Run actions.",
      };
  }
  if (run.activity === "pending_wake")
    return {
      status: "Pending wake",
      next: "The session ended; wake delivery is pending, not execution.",
    };
  const detail = "pending_interaction" in run ? run : undefined;
  if (detail?.pending_interaction) {
    return detail.pending_interaction.kind === "approval"
      ? {
          status: "Approval required",
          next: "Review the Run approval before approving or declining.",
        }
      : {
          status: "Input required",
          next: "Answer the Input Request in this Run.",
        };
  }
  if (detail?.wait_cause === "work_budget_exhausted")
    return {
      status: "Work budget exhausted",
      next: "Inspect the Run’s available execution controls.",
    };
  if (detail?.wait_cause === "host_approval_timeout")
    return {
      status: "Host approval unresolved",
      next: "Check the bound host session or available recovery actions.",
    };
  if (detail?.wait_cause === "ci_not_triggered")
    return {
      status: "CI not triggered",
      next: "Inspect the recorded CI blocker before taking action.",
    };
  if (run.control_state === "paused")
    return {
      status: "Execution permission paused",
      next: "Review whether to permit new Run work.",
    };
  if (detail?.queued_delegation)
    return {
      status: "Waiting on delegation",
      next: "Check the queued operation in Run details.",
    };
  if (run.answerable)
    return {
      status: "Operator response required",
      next: "Open the Run to review the current request.",
    };
  if (run.activity === "stalled")
    return {
      status: "Stalled",
      next: "Inspect the recorded reason and available actions.",
    };
  if (run.state === "B")
    return {
      status: "Blocked",
      next: "Check Run details for the current blocker or form.",
    };
  if (run.state === "Q")
    return {
      status: "Queued / awaiting",
      next: "Inspect the recorded wait; do not redispatch an outstanding operation.",
    };
  return {
    status: "Execution unverified",
    next: "Check the current binding and available host session controls.",
  };
}

export function RunAttention({
  run,
  compact = false,
}: {
  run: Run;
  compact?: boolean;
}) {
  const { status, next } = runAttention(run);
  return (
    <div className="space-y-1 text-sm">
      <strong>{status}</strong>
      {run.status_label && run.status_label !== status && (
        <div className="wrap-anywhere">{run.status_label}</div>
      )}
      {!compact && next && <p>{next}</p>}
    </div>
  );
}
