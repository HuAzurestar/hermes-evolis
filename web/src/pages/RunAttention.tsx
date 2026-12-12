import type { components } from "../api.js";
import { useEffect, useState } from "react";
import { Timestamp } from "./readViews.js";

type Schema = components["schemas"];
type Run = Schema["RunSummary"] | Schema["RunDetail"];

function wakeAttention(run: Run) {
  const wake = run.wake_delivery;
  if (!wake || wake.state === "consumed") return;
  const prefix =
    run.control_state === "session_ended" ? "Host session ended · " : "";
  const titles = {
    pending: "Pending wake",
    scheduled: "Wake scheduled, not yet consumed",
    backoff: "Wake retry in backoff",
    rejected: "Wake delivery refused",
  };
  return {
    status: prefix + titles[wake.state],
    next:
      wake.state === "rejected"
        ? "Check the saved session and ownership in the original host before retrying. Do not redispatch external work."
        : "Wait for a delivery receipt. This does not confirm execution.",
  };
}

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
  const wake = wakeAttention(run);
  if (wake) return wake;
  if (run.activity === "pending_wake" && !run.wake_delivery)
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
      status:
        run.interaction_kind === "approval"
          ? "Approval required"
          : run.interaction_kind === "input"
            ? "Input required"
            : "Operator response required",
      next: "Open the Run to review the current request.",
    };
  switch (run.execution_reason) {
    case "work_budget_exhausted":
      return {
        status: "Work budget exhausted",
        next: "Inspect the Run’s execution and budget controls.",
      };
    case "host_approval_pending":
      return {
        status: "Host approval required",
        next: "Inspect the pending prompt for the bound host.",
      };
    case "outstanding_operation":
      return {
        status: "Waiting on external work",
        next: "Wait for the original operation. Do not redispatch it.",
      };
    case "ci_not_triggered":
      return {
        status: "CI not triggered",
        next: "Inspect the recorded CI blocker.",
      };
    case "stalled":
    case "model_retry_exhausted":
      return {
        status: "Stalled",
        next: "Inspect the recorded reason and available actions.",
      };
    case "session_ended":
      return {
        status: "Host session ended",
        next: "Check available recovery controls for the existing binding.",
      };
    case "host_dead":
      return {
        status: "Host reports session unavailable",
        next: "Check the saved session and available recovery controls.",
      };
    case "task_not_claimed":
      return { status: "Ready, not claimed" };
  }
  if (
    run.execution_state === "active" &&
    run.execution_reason === "execution_lease" &&
    run.execution_observed_until &&
    Date.parse(run.execution_observed_until) > Date.now()
  )
    return { status: "Execution lease verified" };
  if (run.observation_reason === "session_not_local")
    return {
      status: "Execution unverified",
      next: "The current host reader cannot verify this session. Check its binding in the original host.",
    };
  if (run.observation_reason === "host_read_unavailable")
    return {
      status: "Execution unverified",
      next: "Host status could not be read. Check the host connection before taking action.",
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
  const [, invalidate] = useState(0);
  useEffect(() => {
    if (!run.execution_observed_until) return;
    const delay = Date.parse(run.execution_observed_until) - Date.now();
    if (!(delay > 0)) return;
    const timer = window.setTimeout(
      () => {
        invalidate((count) => count + 1);
      },
      Math.min(delay + 5, 2147483647),
    );
    return () => {
      window.clearTimeout(timer);
    };
  }, [run.execution_observed_until]);
  const { status, next } = runAttention(run);
  const wake = run.wake_delivery;
  return (
    <div className="space-y-1 text-sm">
      <strong>{status}</strong>
      {wake?.state === "consumed" && (
        <p>Wake consumed · this does not confirm execution.</p>
      )}
      {wake?.reason && (
        <p>
          Latest wake reason: <code>{wake.reason}</code>
        </p>
      )}
      {wake?.backoff_seconds && (
        <p>Recorded backoff: {wake.backoff_seconds} s</p>
      )}
      {wake?.retry_at && (
        <p>
          Recorded retry time: <Timestamp value={wake.retry_at} />
        </p>
      )}
      {next && <p className={compact ? "text-xs" : undefined}>{next}</p>}
    </div>
  );
}
