import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, expect, it, vi } from "vitest";
import type { components } from "../api.js";
import { getInsights } from "../api/client.js";
import Insights from "./Insights.js";
import Runs from "./Runs.js";
import { safeFields } from "./RunPane.js";
import {
  bucket,
  compareRows,
  rowView,
  shortWorkflow,
  shortIds,
  compactTime,
} from "./runRows.js";
import { RunAttention } from "./RunAttention.js";
import Trace from "./Trace.js";
import { IndexUnavailable, indexUnavailable } from "./readViews.js";

type Schema = components["schemas"];
const profile = "test";
const root = "/p/test/next";
const runId = "0123456789abcdef0123456789abcdef";
const run: Schema["RunDetail"] = {
  run_id: runId,
  answerable: false,
  waiting_since: null,
  revision: 3,
  workflow_id: "delivery",
  activity: "pending_wake",
  control_state: "session_ended",
  state: "Q",
  current_task: "Review",
  task_states: { Review: "Q" },
  created_at: null,
  updated_at: null,
  summary: null,
  status_label: null,
  repository: null,
  issue: null,
  pr_number: null,
  pr_url: null,
  session_id: null,
  session_url: null,
  resume_command: null,
  execution_observed_until: null,
  execution_reason: null,
  execution_state: null,
  observation_reason: null,
  interaction_kind: null,
  project_id: null,
  project_label: null,
  wake_delivery: null,
  host_kind: null,
  pending_interaction: null,
  queued_delegation: {
    target: "Reviewer",
    wait_duration_ms: 2000,
    retry_count: 1,
    issue_url: null,
  },
  wait_cause: "ci_not_triggered",
};

function render(page: ReactNode, key: unknown[], data: unknown, search = "") {
  vi.stubGlobal("window", { location: { search } });
  const client = new QueryClient();
  client.setQueryData(key, data);
  return renderToStaticMarkup(
    <QueryClientProvider client={client}>{page}</QueryClientProvider>,
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
});

it.each([503, 500, 404])("classifies indexed read HTTP %i", async (status) => {
  vi.stubGlobal("document", { querySelector: () => null });
  vi.stubGlobal("fetch", () => Promise.resolve(new Response(null, { status })));
  await expect(getInsights(profile)).rejects.toSatisfy((error: unknown) => {
    expect(indexUnavailable(error)).toBe(status === 503);
    return true;
  });
});

it("announces the possible index migration and automatic refresh", () => {
  const html = renderToStaticMarkup(<IndexUnavailable />);
  expect(html).toContain('role="status"');
  expect(html).toContain("页面将自动刷新");
});

it("keeps filter membership independent of a verified execution lease", () => {
  const active = {
    ...run,
    activity: "active",
    control_state: "active",
    state: "R",
    queued_delegation: null,
    wait_cause: null,
    execution_state: "active",
    execution_reason: "execution_lease",
  } as const;
  const renderStatus = (until: string | null) =>
    renderToStaticMarkup(
      <RunAttention run={{ ...active, execution_observed_until: until }} />,
    );
  for (const until of [null, "2000-01-01T00:00:00Z"]) {
    expect(renderStatus(until)).toContain(">Active<");
    expect(renderStatus(until)).toContain("Execution unverified");
  }
  expect(renderStatus(new Date(Date.now() + 60_000).toISOString())).toContain(
    "Execution lease verified",
  );
  expect(
    renderToStaticMarkup(
      <RunAttention
        run={{ ...active, activity: "inactive", control_state: "completed" }}
      />,
    ),
  ).not.toContain(">Inactive<");
});

it("does not infer session end from a pending wake or execution from its receipt", () => {
  const waiting = {
    ...run,
    control_state: "active",
    wait_cause: null,
    queued_delegation: null,
  } as const;
  const pending = renderToStaticMarkup(<RunAttention run={waiting} />);
  expect(pending).toContain("Pending wake");
  expect(pending).not.toContain("session ended");
  const consumed = renderToStaticMarkup(
    <RunAttention
      run={{
        ...waiting,
        state: "R",
        activity: "active",
        wake_delivery: {
          state: "consumed",
          reason: null,
          backoff_seconds: null,
          retry_at: null,
        },
      }}
    />,
  );
  expect(consumed).toContain("Wake consumed");
  expect(consumed).toContain("Execution unverified");
});

it("distinguishes a missing heat-test request from host timeouts", () => {
  const missing = {
    ...run,
    state: "R",
    current_task: "acceptance",
    activity: "awaiting_human",
    control_state: "active",
    execution_state: "needs_human",
    execution_reason: "heat_approval_not_requested",
    wait_cause: null,
    queued_delegation: null,
  } as const;
  for (const compact of [false, true]) {
    const html = renderToStaticMarkup(
      <RunAttention compact={compact} run={missing} />,
    );
    expect(html).toContain("Heat-test approval not requested");
    expect(html).not.toContain("Host approval timeout");
    expect(html).not.toContain("Execution unverified");
  }
});

it("prioritizes answerable input over session end and stale wake facts", () => {
  const waiting = {
    ...run,
    activity: "awaiting_human",
    state: "B",
    answerable: true,
    interaction_kind: "input",
    execution_state: "needs_human",
    wait_cause: null,
    queued_delegation: null,
    status_label: "会话已结束（待恢复/接管）",
    wake_delivery: {
      state: "rejected",
      reason: "session_not_local",
      backoff_seconds: null,
      retry_at: null,
    },
  } as const;
  for (const compact of [false, true]) {
    const html = renderToStaticMarkup(
      <RunAttention compact={compact} run={waiting} />,
    );
    expect(html).toContain(">Inactive<");
    expect(html).toContain("<strong>Input required</strong>");
    expect(html.indexOf("Host session ended")).toBeGreaterThan(
      html.indexOf("Input required"),
    );
  }
});

it("reads Runs filters from the URL and renders observed activity separately from control state", () => {
  const html = render(
    <Runs profile={profile} root={root} />,
    [
      profile,
      "runs",
      "infinite",
      {
        status: "inactive",
        state: "Q",
        sort: "updated_desc",
        workflow_id: "delivery",
      },
    ],
    {
      pages: [{ items: [run], next_cursor: "opaque" }],
      pageParams: [undefined],
    },
    "?status=inactive&state=Q&sort=updated_desc&workflow_id=delivery",
  );
  expect(html).toContain("Pending wake");
  expect(html).toContain("session ended");
  expect(html).toContain(
    `href="${root}/runs/${runId}?status=inactive&amp;state=Q&amp;sort=updated_desc&amp;workflow_id=delivery"`,
  );
  expect(html).not.toContain("Loading runs");
});

it("renders the exact requested revision without presenting latest trajectory as historical", () => {
  const html = render(
    <Trace profile={profile} root={root} runId={runId} />,
    [profile, "run", runId, 3],
    run,
    "?revision=3",
  );
  expect(html).toContain("Viewing committed revision 3.");
  expect(html).toContain("Workflow steps");
  expect(html).toContain('aria-current="step"');
  expect(html).toContain("Waiting for delegated work");
  expect(html).toContain("Last committed Run change");
  expect(html).toContain("CI not triggered");
  expect(html).toContain("Trajectory is available only on the latest Run.");
  expect(html).not.toContain("Narrated tree");
});

it("uses the issue title and short Run ID, and links only a matching pull request", () => {
  const issueUrl =
    "https://tracker.example.test/multica/polaris/issues/DEMO-12";
  const candidate = {
    ...run,
    summary: "DEMO-12: Migrate Dashboard",
    issue: { identifier: "DEMO-12", url: issueUrl },
    repository: "team/project",
    pr_number: 7,
    pr_url: "https://github.com/team/project/pull/7",
  } satisfies Schema["RunSummary"];
  const page = <Runs profile={profile} root={root} />;
  const key = [profile, "runs", "infinite", {}];
  const html = render(page, key, {
    pages: [{ items: [candidate], next_cursor: null }],
    pageParams: [undefined],
  });
  expect(html).toContain("Migrate Dashboard");
  expect(html).toContain(`title="${runId}">${runId.slice(0, 5)}</code>`);
  expect(html).toContain(
    `ID <code title="${runId}">${runId.slice(0, 8)}</code>`,
  );
  expect(html).toContain(`href="${issueUrl}"`);
  expect(html).toContain(`href="${candidate.pr_url}"`);
  const mismatched = render(page, key, {
    pages: [
      {
        items: [
          { ...candidate, pr_url: "https://github.com/other/project/pull/7" },
        ],
        next_cursor: null,
      },
    ],
    pageParams: [undefined],
  });
  expect(mismatched).not.toContain("github.com/other");
});

it("keeps earlier Run rows, deduplicates shifted entries and offers a manual next-page control", () => {
  const secondId = "f".repeat(32);
  const html = render(
    <Runs profile={profile} root={root} />,
    [profile, "runs", "infinite", {}],
    {
      pages: [
        { items: [{ ...run, summary: "First result" }], next_cursor: "second" },
        {
          items: [run, { ...run, run_id: secondId, summary: "Second result" }],
          next_cursor: "third",
        },
      ],
      pageParams: [undefined, "second"],
    },
  );
  expect(
    html
      .split("</table>")[0]
      .match(new RegExp(`href="${root}/runs/${runId}"`, "g")),
  ).toHaveLength(1);
  expect(html).toContain("First result");
  expect(html).toContain("Second result");
  expect(html).toContain("Load more runs");
});

it("shows measured zero, missing values, independent chart categories, and a revision drilldown", () => {
  const data = {
    runs_observed: 1,
    completion_rate: 0,
    friction_free_first_pass_rate: null,
    friction_density: 0.5,
    waste_rate: null,
    silent_false_run_count: 1,
    error_classes: [{ error_class: "timeout", count: 2 }],
    friction_codes: [{ friction_code: "F7", count: 1 }],
    breakdowns: [],
    hotspots: [
      {
        repository: "example/repo",
        workflow: "delivery",
        task: null,
        subtype: "pattern",
        count: 1,
        drilldown: [{ run_id: runId, revision: 3 }],
      },
    ],
  } satisfies Schema["HealthInsights"];
  const html = render(
    <Insights profile={profile} root={root} />,
    [profile, "insights"],
    data,
  );
  expect(html).toContain(
    new Intl.NumberFormat(undefined, { style: "percent" }).format(0),
  );
  expect(html).toContain(">—</dd>");
  expect(html).toContain("Timeout");
  expect(html).toContain("F7 · False-running");
  expect(html).toContain(`href="${root}/runs/${runId}?revision=3"`);
});

it.each([
  ["https://tracker.example.test/multica/polaris/issues/POLA-193", true],
  ["http://tracker.example.test/issues/POLA-193", false],
  ["//tracker.example.test/issues/POLA-193", false],
  ["https://user@tracker.example.test/issues/POLA-193", false],
  ["https://tracker.example.test/issues/POLA-193?tab=history", false],
  [null, false],
] as const)(
  "validates queued delegation issue links (%s)",
  (issueUrl, visible) => {
    const wait = run.queued_delegation;
    if (!wait) throw new Error("Missing delegation fixture");
    const html = render(
      <Trace profile={profile} root={root} runId={runId} />,
      [profile, "run", runId, "latest"],
      { ...run, queued_delegation: { ...wait, issue_url: issueUrl } },
    );
    expect(html).toContain("Queued delegation: Reviewer");
    if (visible) {
      expect(html).toContain(
        `href="${issueUrl}" target="_blank" rel="noopener noreferrer"`,
      );
      expect(html).toContain("Open delegation issue");
    } else {
      expect(html).not.toContain("Open delegation issue");
    }
  },
);
it("projects only verified live leases as Running and redacts raw fields", () => {
  const row: Schema["RunDetail"] = {
    ...run,
    control_state: "active",
    state: "R",
    activity: "active",
    execution_state: "active",
    execution_reason: "execution_lease",
    execution_observed_until: "2099-03-02T00:00:00Z",
    wait_cause: null,
    queued_delegation: null,
    session_id: "private",
    resume_command: "private",
    session_url: "private",
    revision: 0,
  };
  expect(bucket(row)).toBe("Running");
  expect(bucket({ ...row, control_state: "session_ended" })).toBe("Stalled");
  expect(bucket({ ...row, control_state: "failed" })).toBe("Failed");
  expect(bucket({ ...row, execution_observed_until: null })).toBe("Stalled");
  expect(
    bucket({ ...row, execution_observed_until: "2001-01-01T00:00:00Z" }),
  ).toBe("Stalled");
  expect(bucket({ ...row, observation_reason: "lease_unverified" })).toBe(
    "Stalled",
  );
  expect(bucket({ ...row, control_state: "paused" })).toBe("Paused");
  expect(bucket({ ...row, execution_state: "paused_ghost" })).toBe("Paused");
  expect(bucket({ ...row, execution_state: "needs_human" })).toBe("Blocked");
  expect(
    bucket({ ...row, execution_state: "terminal", control_state: "completed" }),
  ).toBe("Succeeded");
  expect(safeFields(row)).toMatchObject({ Revision: 0, Answerable: false });
  expect(safeFields(row)).not.toHaveProperty("Project");
  expect(JSON.stringify(safeFields(row))).not.toContain("private");
  const left = rowView({ ...row, project_label: "Alpha" }),
    right = rowView({ ...row, project_label: "Beta" });
  expect(compareRows({ key: "Project", dir: 1 }, left, right)).toBeLessThan(0);
});
it("disambiguates IDs and formats the local calendar without changing route keys", () => {
  const ids = shortIds(["abcde111", "abcde112", "abcde25", "123456"]);
  expect([...ids.values()]).toEqual([
    "12345",
    "abcde111",
    "abcde112",
    "abcde2",
  ]);
  expect(shortWorkflow("super-ultra-demo-lalala")).toBe("sudl");
  const now = new Date(2026, 1, 1, 9, 2);
  expect(compactTime(null, now)).toBe("—");
  expect(compactTime(now.toISOString(), now)).toBe("09:02");
  expect(compactTime(new Date(2026, 0, 31).toISOString(), now)).toBe("01-31");
  expect(compactTime(new Date(2025, 11, 31).toISOString(), now)).toBe(
    "2025-12-31",
  );
});
