import type { components } from "../api.js";
import { DashboardReadError } from "../api/client.js";

type RunSummary = components["schemas"]["RunSummary"];

const activities: Record<RunSummary["activity"], string> = {
  active: "Active",
  awaiting_human: "Awaiting human",
  stalled: "Stalled",
  pending_wake: "Pending wake",
  inactive: "Inactive",
};

const taskStateLabels: Record<RunSummary["state"], string> = {
  C: "Not available",
  P: "Ready to claim",
  R: "Claimed",
  Q: "Waiting for delegated work",
  B: "Blocked",
  E: "Execution error",
  F: "Failed",
  S: "Succeeded",
};

export function TaskStateLabel({ value }: { value: RunSummary["state"] }) {
  return (
    <span className="inline-block rounded border border-slate-500/35 px-1.5 text-xs">
      {taskStateLabels[value]}
    </span>
  );
}

export function Activity({ value }: { value: RunSummary["activity"] }) {
  return (
    <span
      className={
        value === "active"
          ? "font-semibold text-emerald-700 dark:text-emerald-300"
          : "font-medium"
      }
    >
      {activities[value]}
    </span>
  );
}

export function safeIssueLink(value: string | null | undefined): string | null {
  if (!value || !value.startsWith("https://") || /[\\\s]/u.test(value))
    return null;
  try {
    const url = new URL(value);
    return url.protocol === "https:" &&
      url.hostname &&
      !url.username &&
      !url.password &&
      !url.search &&
      !url.hash &&
      /\/issues\/[^/]+\/?$/.test(url.pathname)
      ? url.href
      : null;
  } catch {
    return null;
  }
}

export function Timestamp({ value }: { value: string | null }) {
  return value === null ? (
    <>—</>
  ) : (
    <time dateTime={value}>{new Date(value).toLocaleString("en")}</time>
  );
}

export function ReadError({
  message,
  retry,
}: {
  message: string;
  retry: () => void;
}) {
  return (
    <div role="alert" className="my-3 rounded border border-red-500/50 p-3">
      <p>{message}</p>
      <button className={buttonClass} type="button" onClick={retry}>
        Retry
      </button>
    </div>
  );
}

export function indexUnavailable(error: unknown): boolean {
  return error instanceof DashboardReadError && error.status === 503;
}

export function IndexUnavailable() {
  return (
    <p role="status" className="my-3 rounded border border-amber-500/50 p-3">
      索引暂不可用，可能正在迁移。请稍候，页面将自动刷新。
    </p>
  );
}

export const buttonClass =
  "rounded border border-slate-500/50 px-3 py-1 text-sm hover:bg-slate-500/10 disabled:opacity-50";
export const fieldClass =
  "rounded border border-slate-500/50 bg-transparent px-2 py-1";
export const linkClass = "underline underline-offset-2";
export const cellClass = "border-b border-slate-500/25 p-2 align-top";
