import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { components } from "../../api.js";
import Gateway from "./Gateway.js";
import { taskHistory } from "./Evidence.js";
import { observations, endpoints, delegationEvent } from "./projection.js";
import { EventDetails } from "./Details.js";

type Schema = components["schemas"];
const id = "b".repeat(32);
const run: Schema["RunSummary"] = {
  run_id: id,
  revision: 7,
  current_task: "review",
  workflow_id: "test",
  summary: "A <test>",
  created_at: null,
  updated_at: "2026-01-02T12:00:00Z",
  issue: { identifier: "TEST-2", url: "https://example.org/issues/test" },
  answerable: false,
  waiting_since: null,
  state: "R",
  control_state: "active",
  activity: "pending_wake",
  status_label: null,
  repository: null,
  pr_number: null,
  pr_url: null,
  session_id: "private-session",
  session_url: null,
  resume_command: "private-command",
  execution_state: null,
  execution_reason: null,
  execution_observed_until: null,
  observation_reason: null,
  interaction_kind: null,
  project_id: null,
  project_label: null,
  host_kind: "hermes",
  wake_delivery: null,
};
const panel: Schema["SystemPanel"] = {
  profile: "lab",
  access_mode: "local_operator",
  config_errors: [],
  daemon: null,
  health: "ok",
  hook_events_buffered: 0,
  hook_last_received_at: null,
  hook_last_body_bytes: null,
  ports: [],
  restart_required: null,
  restart_supported: false,
  subprocesses: [],
  version: "test",
};
function wake(state: Schema["RunWakeStatus"]["state"]) {
  return {
    ...run,
    wake_delivery: {
      state,
      reason: null,
      backoff_seconds: null,
      retry_at: null,
    },
  };
}
it.each([
  ["pending", "Waiting"],
  ["backoff", "Waiting"],
  ["rejected", "Failed"],
  ["scheduled", "Scheduled"],
  ["consumed", "Done"],
] as const)(
  "keeps %s distinct from business success and health",
  (state, status) => {
    const [event] = observations([wake(state)], panel);
    expect(event.status).toBe(status);
    expect(event.trusted).toBeNull();
    expect(
      event.stages.some(
        ([name, value]) => name === "Consumed" && value === "confirmed",
      ),
    ).toBe(state === "consumed");
    const html = renderToStaticMarkup(
      <QueryClientProvider client={new QueryClient()}>
        <EventDetails profile="lab" event={event} root="/mount/p/lab/next" />
      </QueryClientProvider>,
    );
    expect(html).toContain(`/mount/p/lab/next/runs/${id}`);
    expect(html).toContain("https://example.org/issues/test");
    expect(html).toContain("A &lt;test&gt;");
    expect(html).not.toMatch(/private-|Retry stage/);
    expect(html).toContain("Hermes 宿主");
    expect(html).toContain("当前人工答复，不是 CI 回执");
    expect(endpoints([event]).find((s) => s.kind === "Wake")?.events).toEqual([
      event,
    ]);
  },
);
it("only emits a current offer or one dated receipt, never the buffer count as events", () => {
  expect(
    observations([run, { ...wake("scheduled"), run_id: "../other" }], panel),
  ).toEqual([]);
  const time = "2026-01-01T05:03:00Z";
  const events = observations([run], {
    ...panel,
    hook_events_buffered: 28,
    hook_last_received_at: time,
  });
  expect(events).toHaveLength(1);
  expect(events[0]).toMatchObject({ owner: null, trusted: time, kind: "Hook" });
  expect(endpoints(events).find((e) => e.kind === "Wake")?.trusted).toBeNull();
});
it("preserves unavailable and incomplete sources without exposing a different Profile", () => {
  const client = new QueryClient();
  client.setQueryData(["lab", "runs", "infinite", { sort: "updated_desc" }], {
    pages: [{ items: [run], next_cursor: null, complete: false }],
    pageParams: [undefined],
  });
  client.setQueryData(["lab", "system"], {
    ...panel,
    profile: "other",
    hook_last_received_at: "2026-02-03T00:00:00Z",
  });
  const html = renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <Gateway profile="lab" root="/p/lab" />
    </QueryClientProvider>,
  );
  expect(html).toContain("Profile 不匹配");
  expect(html).toContain("索引不完整");
  expect(html).toContain("暂无可见回执");
  expect(html).not.toMatch(/2026-02-03|Healthy|private-/);
});
const pr = {
  ...run,
  repository: "example/project",
  pr_number: 17,
  pr_url: "https://github.com/example/project/pull/17",
};
it("offers a validated PR without creating CI events or copying private labels", () => {
  const client = new QueryClient();
  client.setQueryData(["lab", "runs", "infinite", { sort: "updated_desc" }], {
    pages: [
      {
        items: [
          pr,
          { ...pr, run_id: "a".repeat(32), pr_url: "https://other.invalid" },
          pr,
        ],
        complete: true,
        next_cursor: null,
      },
    ],
    pageParams: [undefined],
  });
  client.setQueryData(["lab", "system"], panel);
  const html = renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <Gateway profile="lab" root="/p/lab" />
    </QueryClientProvider>,
  );
  expect(html.match(/example\/project#17/g)).toHaveLength(1);
  expect(html).toContain("0 / 0 条可见记录");
  expect(html).not.toMatch(/other.invalid|private-|gw-hop/);
});
it("hides cached receipts and private labels in a read-only preview", () => {
  const client = new QueryClient();
  client.setQueryData(["lab", "runs", "infinite", { sort: "updated_desc" }], {
    pages: [
      {
        items: [{ ...pr, wake_delivery: wake("consumed").wake_delivery }],
        complete: true,
        next_cursor: null,
      },
    ],
    pageParams: [undefined],
  });
  client.setQueryData(["lab", "system"], {
    ...panel,
    access_mode: "read_only_preview",
    hook_last_received_at: "2026-02-03T00:00:00Z",
  });
  const html = renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <Gateway profile="lab" root="/p/lab" />
    </QueryClientProvider>,
  );
  expect(html).toContain("预览模式");
  expect(html).not.toContain("刷新历史");
  expect(html).not.toContain(id);
  expect(html).not.toMatch(
    /2026-02-03|原 Run 已确认消费|Profile 不匹配|核对 CI/,
  );
});
it("does not link by time, infer transport from a host, or use a process as an endpoint", () => {
  const [event, hook] = observations(
    [{ ...wake("pending"), host_kind: null }],
    {
      ...panel,
      hook_last_received_at: run.updated_at,
      subprocesses: [{ component: "adapter", state: "failed", version: null }],
    },
  );
  expect(event).toMatchObject({
    status: "Waiting",
    executor: "目标宿主未知",
    transport: "未知",
    trusted: null,
  });
  expect(hook).toMatchObject({
    owner: null,
    caller: "发送方未知",
    transport: "HTTP",
  });
  expect(endpoints([event, hook]).map((s) => s.events)).toEqual([
    [event],
    [hook],
  ]);
});
it.each([
  "gateway_write_unconfirmed",
  "gateway_admission_unconfirmed",
  "cli_timeout",
  "cli_io_error",
])("does not upgrade %s into a failed delivery", (reason) => {
  const row = wake("rejected");
  const [item] = observations([
    {
      ...row,
      wake_delivery: {
        ...row.wake_delivery,
        reason,
      },
    },
  ]);
  expect(item.status).toBe("Unknown");
  expect(item.stages).toEqual([["Delivery", "unknown"]]);
});
it("keeps the selected wake slot across revisions without carrying receipts forward", () => {
  const [first] = observations([wake("consumed")]);
  const [next] = observations([
    { ...wake("pending"), revision: run.revision + 1 },
  ]);
  expect(next.key).toBe(first.key);
  expect(next.owner?.revision).toBe(run.revision + 1);
  expect(next.status).toBe("Waiting");
  expect(next.stages).not.toContainEqual(["Consumed", "confirmed"]);
});
it("shows Development Ready CI as a logical target without claiming delivery", () => {
  const q: Schema["RunSummary"] = {
    ...run,
    state: "Q",
    current_task: "landing",
    workflow_id: "evolis-development",
  };
  const detail: Schema["RunDetail"] = {
    ...q,
    task_states: { landing: "Q" },
    pending_interaction: null,
    wait_cause: null,
    queued_delegation: {
      target: "Development Ready CI",
      issue_url: null,
      wait_duration_ms: 1234,
      retry_count: 0,
    },
  };
  const event = delegationEvent(q, detail);
  expect(event).toMatchObject({
    executor: "Development Ready CI",
    endpoint: "开发就绪检查",
    purpose: "等待开发就绪检查",
    service: "开发任务",
    status: "Waiting",
    transport: "未知",
    trusted: null,
    stages: [
      ["已登记等待", "confirmed"],
      ["返回结果", "unknown"],
    ],
  });
  for (const target of [
    "Development Ready CI",
    "Release CI (Ready)",
    "Release CD (fixed tag)",
    "Multica review",
  ]) {
    const item = delegationEvent(q, {
      ...detail,
      queued_delegation: {
        issue_url: null,
        wait_duration_ms: 1234,
        retry_count: 0,
        target,
      },
    });
    if (!item) throw new Error("expected a matched Q snapshot");
    const html = renderToStaticMarkup(
      <QueryClientProvider client={new QueryClient()}>
        <EventDetails profile="lab" event={item} root="/p/lab" />
      </QueryClientProvider>,
    );
    expect(html.includes("CI 完成")).toBe(
      target === "Development Ready CI" || target === "Release CI (Ready)",
    );
    expect(html).not.toMatch(/data-kind="(ack|consumed|result)"/);
  }
  expect(
    endpoints(event ? [event] : []).find((e) => e.key === "开发就绪检查")
      ?.events,
  ).toEqual([event]);
  expect(
    delegationEvent(q, { ...detail, revision: q.revision + 1 }),
  ).toBeNull();
});
it("matches a redacted delegation only to its selected Q snapshot and task", () => {
  const q: Schema["RunSummary"] = { ...run, state: "Q" };
  const detail: Schema["RunDetail"] = {
    ...q,
    task_states: { review: "Q" },
    pending_interaction: null,
    wait_cause: null,
    queued_delegation: {
      target: "Multica review",
      issue_url: null,
      wait_duration_ms: 1234,
      retry_count: 0,
    },
  };
  const item = delegationEvent(q, detail);
  expect(item).toMatchObject({
    executor: "Multica review",
    purpose: "等待外部审核",
    trusted: null,
    transport: "未知",
    status: "Waiting",
  });
  expect(JSON.stringify(item)).not.toContain("private-");
  for (const other of [
    { run_id: "d".repeat(32) },
    { state: "R" as const },
    { revision: 8 },
    { current_task: "other" },
    { queued_delegation: null },
    { task_states: { review: "S" as const } },
  ])
    expect(delegationEvent(q, { ...detail, ...other })).toBeNull();
});
it("orders owner checkouts by revision, excludes unrelated Tasks and rejects stale pages", () => {
  const entry: Schema["CheckoutMilestone"] = {
    revision: 2,
    task_name: "review",
    accepted: true,
    stage: "claim",
    state_before: "P",
    state_after: "R",
    observed_at: null,
  };
  const page: Schema["MilestonePage"] = {
    run_id: id,
    revision: run.revision,
    items: [
      { ...entry, revision: 4 },
      { ...entry, revision: 4 },
      { ...entry, revision: 3, task_name: "other" },
      entry,
    ],
    stage: null,
    next_before_revision: null,
    truncated: false,
  };
  expect(taskHistory(run, page)?.map((i) => i.revision)).toEqual([2, 4]);
  expect(taskHistory(run, { ...page, revision: 6 })).toBeNull();
  expect(taskHistory(run, { ...page, run_id: "c".repeat(32) })).toBeNull();
});
