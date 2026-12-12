import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { components } from "../api.js";
import Approvals from "./Approvals.js";
import { InteractionForm } from "./InteractionForm.js";
import { OpenSession } from "./OpenSession.js";
import System from "./System.js";

it("opens validated web targets and offers resume copy", () => {
  const id = `local-${"a".repeat(64)}`;
  const binding = {
    profile: "evolis",
    session_id: id,
    host_kind: "hermes",
  } as const;
  const html = renderToStaticMarkup(
    <OpenSession
      {...binding}
      session_url={`https://hermes.example/agent/chat?profile=evolis&resume=${id}`}
      resume_command={`hermes --profile evolis --tui --resume ${id}`}
    />,
  );
  expect(html).toContain(`resume=${id}`);
  expect(html).toContain('target="_blank" rel="noopener noreferrer"');
  expect(html).toContain("Copy resume command");
  expect(html).toContain("Viewing does not resume the Run");
  const query = `profile=evolis&resume=${id}`;
  for (const session_url of [
    null,
    "data:text/html,unsafe",
    `https://user@example.test/chat?${query}`,
    `http://example.test/chat?${query}`,
    `https://example.test/chat?profile=another&resume=${id}`,
    `https://example.test/chat?profile=evolis&resume=local-${"b".repeat(64)}`,
    `https://example.test/chat?${query}&profile=evil`,
    `https://example.test/chat?${query}&redirect=/`,
    `https://example.test/chat?${query}#fragment`,
    `https://example.test/../chat?${query}`,
    `https://example.test/other?${query}`,
  ]) {
    const result = renderToStaticMarkup(
      <OpenSession
        {...binding}
        session_url={session_url}
        resume_command={`hermes --profile other --tui --resume ${id}`}
      />,
    );
    expect(result).toContain("No verified Session link");
    expect(result).not.toContain("href=");
    expect(result).not.toContain("Copy resume command");
  }
  for (const host_kind of [null, "hermes"] as const) {
    const result = renderToStaticMarkup(
      <OpenSession
        {...binding}
        host_kind={host_kind}
        session_url={`http://127.0.0.1:8000/chat?${query}`}
        resume_command={null}
      />,
    );
    expect(result.includes("href=")).toBe(host_kind === "hermes");
  }
});

const profile = "stage";
const root = `/p/${profile}/next`;
const runId = "a".repeat(32);
const run: components["schemas"]["RunDetail"] = {
  activity: "awaiting_human",
  answerable: false,
  waiting_since: null,
  control_state: "paused",
  created_at: null,
  current_task: "Review",
  pending_interaction: null,
  queued_delegation: null,
  revision: 7,
  run_id: runId,
  state: "B",
  task_states: { Review: "B" },
  updated_at: null,
  wait_cause: null,
  workflow_id: "release",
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
};
const system: components["schemas"]["SystemPanel"] = {
  access_mode: "local_operator",
  config_errors: [{ component: "dashboard", code: "port_unavailable" }],
  hook_events_buffered: 1,
  hook_last_body_bytes: 16,
  hook_last_received_at: "2026-01-01T00:00:00Z",
  daemon: { state: "starting", version: null },
  health: "degraded",
  ports: [{ component: "dashboard", port: 4600 }],
  profile,
  restart_required: true,
  restart_supported: false,
  subprocesses: [{ component: "adapter", state: "running", version: "1.2.3" }],
  version: "0.4.0",
};

function render(client: QueryClient, view: ReactNode) {
  return renderToStaticMarkup(
    <QueryClientProvider client={client}>{view}</QueryClientProvider>,
  );
}

function approvalPage(
  search: string,
  detail?: components["schemas"]["RunDetail"],
) {
  vi.stubGlobal("window", { location: { search } });
  const client = new QueryClient();
  if (detail) client.setQueryData([profile, "run", runId], detail);
  else
    client.setQueryData(
      [profile, "runs", { state: "B", sort: "waiting_asc" }],
      { items: [], next_cursor: null },
    );
  return render(client, <Approvals profile={profile} root={root} />);
}

function systemPage(panel?: components["schemas"]["SystemPanel"]) {
  const client = new QueryClient();
  if (panel) client.setQueryData([profile, "system"], panel);
  return render(client, <System profile={profile} root={root} />);
}

afterEach(() => {
  vi.unstubAllGlobals();
});

it("withholds approval controls from a cached offer past its deadline", () => {
  const offer = {
    kind: "approval" as const,
    task_name: "Review",
    reason: "Release decision",
    claim_id: "claim-1",
    interaction_id: "offer-1",
    expires_at: "2000-01-01T00:00:00Z",
  };
  function markup(expires_at: string | null) {
    return renderToStaticMarkup(
      <InteractionForm
        profile={profile}
        runId={runId}
        revision={7}
        interaction={{ ...offer, expires_at }}
        csrf="fixture"
        onReceipt={() => undefined}
      />,
    );
  }
  const expired = markup(offer.expires_at);
  expect(expired).toContain("Approval offer expired");
  expect(expired).not.toContain('value="approve"');
  expect(markup(new Date(Date.now() + 60_000).toISOString())).toContain(
    'value="approve"',
  );
  expect(markup(null)).toContain('value="approve"');
});

describe("Approvals", () => {
  it("prioritizes answerable Runs and collapses other blocked Runs", () => {
    vi.stubGlobal("window", { location: { search: "" } });
    const client = new QueryClient();
    client.setQueryData(
      [profile, "runs", { state: "B", sort: "waiting_asc" }],
      {
        items: [
          {
            ...run,
            summary: "DEMO-12: First review",
            issue: { identifier: "DEMO-12", url: null },
            repository: "team/project",
            pr_number: 7,
            pr_url: "https://github.com/team/project/pull/7",
            answerable: true,
            waiting_since: "2026-12-04T07:00:00Z",
          },
          { ...run, run_id: "b".repeat(32), summary: "Older blocked Run" },
        ],
        next_cursor: "more",
      },
    );
    const html = render(client, <Approvals profile={profile} root={root} />);
    expect(html).toContain(`${root}/approvals?run=${runId}`);
    expect(html).toContain("Awaiting human");
    expect(html).toContain("Next page");
    expect(html).toContain("First review");
    expect(html).toContain("DEMO-12");
    expect(html).toContain("team/project");
    expect(html).toContain("PR #7");
    expect(html).toContain(`>${runId.slice(0, 8)}</code>`);
    expect(html).toContain("Waiting since");
    expect(html).toMatch(
      /<button[^>]*aria-expanded="false"[^>]*>\s*Other blocked Runs/,
    );
    expect(html.indexOf("First review")).toBeLessThan(
      html.indexOf("Other blocked Runs"),
    );
  });

  it("shows the current approval and keeps decisions on the exact legacy Run", () => {
    const html = approvalPage(`?run=${runId}`, {
      ...run,
      pending_interaction: {
        kind: "approval",
        task_name: "Review",
        reason: "<em>Release decision</em>",
        claim_id: "not-for-display",
        interaction_id: "offer-1",
        expires_at: "2026-12-04T07:00:00Z",
      },
    });
    expect(html).toContain("Approval requested");
    expect(html).toContain("&lt;em&gt;Release decision&lt;/em&gt;");
    expect(html).toContain(`/p/${profile}/legacy/runs/${runId}`);
    expect(html).not.toContain("not-for-display");
    expect(html).not.toContain("<form");
  });

  it("shows an input request without exposing questions or a form", () => {
    const html = approvalPage(`?run=${runId}`, {
      ...run,
      pending_interaction: {
        kind: "input",
        task_name: "Review",
        reason: "More details needed",
        claim_id: "claim-1",
        interaction_id: "offer-1",
        questions: [
          {
            kind: "text_input",
            question: "Do not render this question",
            allow_other: false,
            choices: [],
            required: true,
          },
        ],
      },
    });
    expect(html).toContain("Input requested");
    expect(html).not.toContain("Do not render this question");
    expect(html).not.toContain("<form");
  });

  it.each([
    ["host_approval_timeout", "A timeout is not a decision"],
    ["ci_not_triggered", "CI did not start"],
  ] as const)(
    "explains %s without presenting a pending decision",
    (wait_cause, message) => {
      const html = approvalPage(`?run=${runId}`, { ...run, wait_cause });
      expect(html).toContain(message);
      expect(html).toContain("No pending interaction is visible");
      expect(html).toContain(`/p/${profile}/legacy/runs/${runId}`);
      expect(html).not.toContain("Approval requested");
    },
  );

  it("rejects ambiguous Run selections and retains the legacy list link", () => {
    const html = approvalPage(`?run=${runId}&run=${runId}`);
    expect(html).toContain("Invalid Run ID");
    expect(html).toContain("No answerable requests on this page");
    expect(html).toContain(`href="/p/${profile}/legacy/runs"`);
    expect(html).not.toContain(`/legacy/runs/${runId}`);
  });
});

describe("System", () => {
  it("keeps the legacy fallback available while loading", () => {
    const html = systemPage();
    expect(html).toContain("Loading system status");
    expect(html).toContain(`/p/${profile}/legacy/system`);
  });

  it("keeps the legacy fallback available when the read fails", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, retryOnMount: false } },
    });
    await expect(
      client.query({
        queryKey: [profile, "system"],
        queryFn: () => Promise.reject(new Error("unavailable")),
      }),
    ).rejects.toThrow("unavailable");
    const html = render(client, <System profile={profile} root={root} />);
    expect(html).toContain("System status is unavailable");
    expect(html).toContain(`/p/${profile}/legacy/system`);
  });

  it("shows typed operator status with scoped legacy links and no restart action", () => {
    const html = systemPage(system);
    expect(html).toContain("0.4.0");
    expect(html).toContain("starting");
    expect(html).toContain("4600");
    expect(html).toContain("Port unavailable");
    expect(html).toContain("The daemon needs a restart");
    expect(html).toContain("16 body bytes");
    expect(html).toContain(`/p/${profile}/legacy/system`);
    expect(html).toContain(`/p/${profile}/requests`);
    expect(html).toContain(`/p/${profile}/integrations`);
    expect(html).not.toContain("Restart daemon");
    expect(html).toContain("Inspect extension catalog");
  });

  it("does not render operational details or links in preview even if a payload contains them", () => {
    const html = systemPage({ ...system, access_mode: "read_only_preview" });
    expect(html).toContain("Read-only preview");
    expect(html).not.toContain("16 body bytes");
    expect(html).not.toContain("4600");
    expect(html).not.toContain("Port unavailable");
    expect(html).not.toContain(`/p/${profile}/requests`);
    expect(html).not.toContain(`/p/${profile}/integrations`);
  });

  it("distinguishes missing scalar status from empty lists", () => {
    const html = systemPage({
      ...system,
      daemon: null,
      restart_required: null,
      config_errors: [],
      hook_events_buffered: null,
      hook_last_body_bytes: null,
      hook_last_received_at: null,
      subprocesses: [],
      ports: [],
    });
    expect(html).toContain("Daemon status is unavailable");
    expect(html).toContain("Restart required: Unknown");
    expect(html).toContain("No ports reported");
    expect(html).toContain("No configuration errors reported");
  });
});
