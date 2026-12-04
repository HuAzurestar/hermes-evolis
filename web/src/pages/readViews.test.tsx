import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, expect, it, vi } from "vitest";
import type { components } from "../api.js";
import Insights from "./Insights.js";
import Runs from "./Runs.js";
import Trace from "./Trace.js";

type Schema = components["schemas"];
const profile = "test";
const root = "/p/test/next";
const runId = "0123456789abcdef0123456789abcdef";
const run: Schema["RunDetail"] = {
  run_id: runId,
  revision: 3,
  workflow_id: "delivery",
  activity: "pending_wake",
  control_state: "session_ended",
  state: "Q",
  current_task: "Review",
  task_states: { Review: "Q" },
  created_at: null,
  updated_at: null,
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

it("reads Runs filters from the URL and renders observed activity separately from control state", () => {
  const html = render(
    <Runs profile={profile} root={root} />,
    [
      profile,
      "runs",
      {
        status: "inactive",
        state: "Q",
        sort: "updated_desc",
        workflow_id: "delivery",
      },
    ],
    { items: [run], next_cursor: "opaque" },
    "?status=inactive&state=Q&sort=updated_desc&workflow_id=delivery",
  );
  expect(html).toContain("Pending wake");
  expect(html).toContain("session ended");
  expect(html).toContain(`href="${root}/runs/${runId}"`);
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
  expect(html).toContain("CI not triggered");
  expect(html).toContain("Trajectory is available only on the latest Run.");
  expect(html).not.toContain("Narrated tree");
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
