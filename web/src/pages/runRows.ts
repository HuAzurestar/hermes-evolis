import type { components } from "../api.js";
import { runIdentity } from "./RunHeading.js";
import { runAttention } from "./RunAttention.js";
export type Row = components["schemas"]["RunSummary"];
export const buckets = [
  "Blocked",
  "Stalled",
  "Running",
  "Queued",
  "Paused",
  "Failed",
  "Succeeded",
  "Cancelled",
] as const;
export type Bucket = (typeof buckets)[number];
export function bucket(run: Row): Bucket {
  switch (run.control_state) {
    case "cancelled":
      return "Cancelled";
    case "completed":
      return "Succeeded";
    case "failed":
      return "Failed";
    case "paused":
      return "Paused";
  }
  if (run.execution_state === "paused_ghost") return "Paused";
  if (
    run.answerable ||
    run.execution_state === "needs_human" ||
    run.state === "B"
  )
    return "Blocked";
  if (runAttention(run).status === "Execution lease verified") return "Running";
  if (
    run.control_state === "session_ended" &&
    !run.wake_delivery &&
    run.activity !== "pending_wake"
  )
    return "Stalled";
  if (
    run.execution_state === "awaiting" ||
    run.activity === "pending_wake" ||
    run.state === "Q" ||
    run.state === "P"
  )
    return "Queued";
  return "Stalled";
}
const abbreviations: Record<string, string> = {
  "evolis-development": "dev",
  "evolis-release-promote": "promo",
  "generic-pr-development": "gpr",
  "math-paper": "math",
  "evolis-train-pack": "pack",
};
export function shortWorkflow(id: string) {
  if (Object.hasOwn(abbreviations, id)) return abbreviations[id];
  const parts = id.split(/[-_.]+/).filter(Boolean);
  return (
    id.length > 6 && parts.length > 1
      ? parts.map((p) => p.charAt(0)).join("")
      : id
  ).slice(0, 6);
}
export function shortIds(ids: string[]) {
  const sorted = [...new Set(ids)].sort();
  const result = new Map<string, string>();
  sorted.forEach((id, i) => {
    let length = 5;
    while (
      length < id.length &&
      (sorted[i - 1]?.startsWith(id.slice(0, length)) ||
        sorted[i + 1]?.startsWith(id.slice(0, length)))
    )
      length++;
    result.set(id, id.slice(0, length));
  });
  return result;
}
export function compactTime(value: string | null, now: Date) {
  if (!value) return "—";
  const t = new Date(value);
  if (!Number.isFinite(+t)) return "—";
  const pad = (n: number) => String(n).padStart(2, "0");
  const date = `${pad(t.getMonth() + 1)}-${pad(t.getDate())}`;
  return t.toDateString() === now.toDateString()
    ? `${pad(t.getHours())}:${pad(t.getMinutes())}`
    : t.getFullYear() === now.getFullYear()
      ? date
      : `${t.getFullYear()}-${date}`;
}
export function rowView(run: Row) {
  const { issue, issueHref, title, pr, prHref } = runIdentity(run);
  const status = bucket(run);
  const attention = runAttention(run);
  const reason =
    attention.status === "Execution unverified"
      ? "Unverified"
      : attention.status;
  const values = {
    Status: buckets.indexOf(status),
    Title: title || "Untitled run",
    Issue: issue?.identifier ?? "",
    Project: run.project_label ?? run.project_id ?? "",
    WF: run.workflow_id,
    Task: run.current_task ?? "",
    PR: pr ?? -1,
    Updated: run.updated_at ? Date.parse(run.updated_at) : 0,
    ID: run.run_id,
  };
  return {
    run,
    status,
    values,
    issueHref,
    prHref,
    reason,
    attention,
    workflow: shortWorkflow(run.workflow_id),
  };
}
export type RowView = ReturnType<typeof rowView>;
export type Sort = { key: keyof RowView["values"]; dir: number };
export function compareRows(sort: Sort, a: RowView, b: RowView) {
  const x = a.values[sort.key],
    y = b.values[sort.key];
  const cmp =
    typeof x === "number" && typeof y === "number"
      ? x - y
      : String(x).localeCompare(String(y), undefined, {
          numeric: sort.key !== "ID",
        });
  return (
    sort.dir * cmp ||
    b.values.Updated - a.values.Updated ||
    a.values.ID.localeCompare(b.values.ID)
  );
}
