// @vitest-environment jsdom

import {
  onlineManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type {
  GatewayDetail,
  GatewayPage,
  GatewayOperation,
} from "../../api/gateway.js";
import { History } from "./History.js";

const operation: GatewayOperation = {
  operation_id: "a".repeat(64),
  endpoint: "github",
  source: "检查记录",
  purpose: "核对 CI",
  caller: "Evolis",
  executor: "GitHub",
  status: "结果未知",
  updated_at: "2026-01-20T12:00:00Z",
  run_id: "b".repeat(32),
  task: "landing",
  issue: "DEMO-12",
  reason: "未收到检查结论",
  transport: "HTTPS",
  step_count: 2,
};
const page: GatewayPage = {
  profile: "lab",
  items: [operation],
  window_hours: 24,
  partial: false,
  truncated: false,
};
const detail: GatewayDetail = {
  profile: "lab",
  operation,
  steps: [
    {
      timestamp: null,
      action: "读取检查",
      caller: "Evolis",
      executor: "GitHub",
      source: "检查请求",
      receipt: null,
      reason: null,
    },
    {
      timestamp: operation.updated_at,
      action: "返回状态",
      caller: "GitHub",
      executor: "Evolis",
      source: "检查响应",
      receipt: "<等待完成>",
      reason: "仍在排队",
    },
  ],
};
const path = "/mount/api/v1/profiles/lab/gateway/operations";
const list = `${path}?window_hours=24`;
const one = `${path}/${operation.operation_id}?window_hours=24`;
const wire = vi.fn<(url: string, init: RequestInit) => Promise<Response>>();
let client: QueryClient;
let host: HTMLDivElement;
let root: Root;
let base: HTMLMetaElement;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", wire);
  base = document.createElement("meta");
  base.name = "evolis-base";
  base.content = "/mount";
  document.head.append(base);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity } },
  });
});

afterEach(() => {
  act(() => {
    root.unmount();
  });
  client.clear();
  onlineManager.setOnline(true);
  host.remove();
  base.remove();
  vi.unstubAllGlobals();
  wire.mockReset();
});

function reply(...results: (GatewayPage | GatewayDetail | Response)[]) {
  for (const result of results) {
    wire.mockResolvedValueOnce(
      result instanceof Response ? result : Response.json(result),
    );
  }
}

async function update(change: () => void) {
  act(change);
  await act(async () => {
    // Reconnect waits for paused mutations before starting active queries.
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
    await vi.waitFor(() => {
      expect(client.isFetching()).toBe(0);
    });
    // Query observers notify the mounted component on the next timer turn.
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
  });
}

function mount() {
  return update(() => {
    root.render(
      <QueryClientProvider client={client}>
        <History profile="lab" root="/mount/p/lab/next" online />
      </QueryClientProvider>,
    );
  });
}

function click(selector: string) {
  const button = host.querySelector<HTMLButtonElement>(selector);
  if (!button) throw new Error(`Missing button: ${selector}`);
  return update(() => {
    button.click();
  });
}

function choose(name: string, value: string) {
  const select = host.querySelector<HTMLSelectElement>(
    `select[aria-label="${name}"]`,
  );
  if (!select) throw new Error(`Missing filter: ${name}`);
  return update(() => {
    select.value = value;
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
}

function urls() {
  return wire.mock.calls.map(([url]) => url);
}

it("reads only the selected operation, preserves direction and opens exact step evidence", async () => {
  reply({ ...page, partial: true, truncated: true }, detail);
  await mount();
  expect(urls()).toEqual([list]);
  expect(host.textContent).toContain("历史不完整");
  expect(host.textContent).toContain("结果已截断");
  expect(host.textContent).toContain("未收到检查结论");
  expect(host.querySelector("aside")).toBeNull();
  await click(".gw-operation");
  expect(urls()).toEqual([list, one]);
  expect(host.querySelector("a")?.getAttribute("href")).toBe(
    `/mount/p/lab/next/runs/${operation.run_id ?? ""}`,
  );
  expect(host.textContent).toContain("结果未知");
  expect(host.textContent).toContain("时间未知");
  expect(
    Array.from(
      host.querySelectorAll(".gw-lanes strong"),
      (node) => node.textContent,
    ),
  ).toEqual(["Evolis", "GitHub"]);
  expect(
    Array.from(host.querySelectorAll(".gw-hop b"), (node) => node.textContent),
  ).toEqual(["读取检查", "返回状态"]);
  expect(
    Array.from(host.querySelectorAll(".gw-vector"), (node) =>
      node.getAttribute("data-dir"),
    ),
  ).toEqual(["right", "left"]);
  expect(
    host.querySelector('[data-kind="ack"], [data-kind="consumed"]'),
  ).toBeNull();
  expect(host.textContent).not.toContain("仍在排队");
  await click(".gw-hop:last-child");
  expect(host.querySelector(".gw-note")?.textContent).toContain(
    "来源：检查响应 · 回执：<等待完成> · 原因：仍在排队",
  );
  await click(".gw-hop");
  expect(host.querySelector(".gw-note")?.textContent).toContain("回执：未知");
  expect(host.textContent).not.toContain("仍在排队");
  expect(urls()).toEqual([list, one]);
  for (const [, init] of wire.mock.calls) {
    expect(init.method ?? "GET").toBe("GET");
    expect(init.credentials).toBe("same-origin");
    expect(init.cache).toBe("no-store");
  }
});

it("keys both reads by window and endpoint and drops selection on filter changes", async () => {
  const month = { ...page, window_hours: 720 };
  reply(page, detail, month, month, detail, { ...month, items: [] });
  await mount();
  await click(".gw-operation");
  await choose("时间窗口", "720");
  expect(host.querySelector("aside")).toBeNull();
  await choose("历史端点", "github");
  await click(".gw-operation");
  expect(host.textContent).toContain("返回状态");
  await choose("历史端点", "multica");
  expect(host.textContent).toContain("暂无可见操作");
  expect(host.querySelector("aside")).toBeNull();
  expect(urls()).toEqual([
    list,
    one,
    `${path}?window_hours=720`,
    `${path}?window_hours=720&endpoint=github`,
    `${path}/${operation.operation_id}?window_hours=720&endpoint=github`,
    `${path}?window_hours=720&endpoint=multica`,
  ]);
});

it("refreshes just the active history and replaces steps on reconnect, even when cached fresh", async () => {
  const changed = {
    ...operation,
    status: "已结束",
    step_count: 1,
    reason: null,
  };
  reply(
    page,
    detail,
    page,
    detail,
    { ...page, items: [changed] },
    {
      ...detail,
      operation: changed,
      steps: [{ ...detail.steps[0], action: "读取完成" }],
    },
  );
  await mount();
  await click(".gw-operation");
  await click(".gw-hop:last-child");
  await click(".gw-operations > .gw-bar button");
  expect(urls()).toEqual([list, one, list, one]);
  await update(() => {
    onlineManager.setOnline(false);
  });
  expect(host.textContent).toContain("仍在排队");
  await update(() => {
    onlineManager.setOnline(true);
  });
  expect(urls()).toEqual([list, one, list, one, list, one]);
  expect(host.querySelectorAll(".gw-hop")).toHaveLength(1);
  expect(host.textContent).toContain("读取完成");
  expect(host.textContent).not.toMatch(/仍在排队|未收到检查结论/);
});

it("keeps selection by operation ID when the list moves and removes missing evidence", async () => {
  const second = {
    ...operation,
    operation_id: "c".repeat(64),
    purpose: "获取结果",
  };
  reply(
    { ...page, items: [operation, second] },
    { ...detail, operation: second },
    { ...page, items: [second, operation] },
    { ...detail, operation: second },
    page,
    { ...detail, operation: second },
  );
  await mount();
  await click("li:last-child .gw-operation");
  expect(host.querySelector("aside")?.textContent).toContain(
    second.operation_id,
  );
  await click(".gw-operations > .gw-bar button");
  expect(
    host.querySelector("li:first-child button")?.getAttribute("aria-expanded"),
  ).toBe("true");
  expect(host.querySelector("aside")?.textContent).toContain(
    second.operation_id,
  );
  await click(".gw-operations > .gw-bar button");
  expect(host.querySelector("aside")).toBeNull();
  expect(host.textContent).toContain("所选操作已不在当前结果中");
  expect(urls()).not.toContain(one);
});

it.each([
  { ...page, profile: "other" },
  { ...page, window_hours: 1 },
])(
  "rejects a different Profile or window before rendering rows",
  async (result) => {
    reply(result);
    await mount();
    expect(host.textContent).toContain("筛选范围不符");
    expect(host.textContent).not.toContain(operation.purpose);
  },
);

it.each([
  { ...detail, profile: "other" },
  { ...detail, operation: { ...operation, operation_id: "d".repeat(64) } },
  { ...detail, operation: { ...operation, status: "已结束" } },
  { ...detail, steps: detail.steps.slice(1) },
])(
  "never attaches another operation's steps or an inconsistent read",
  async (result) => {
    reply(page, result);
    await mount();
    await click(".gw-operation");
    expect(host.textContent).toContain("未关联步骤");
    expect(host.textContent).not.toContain("返回状态");
    expect(host.querySelector("a")).toBeNull();
  },
);

it("shows missing evidence and safe errors without creating Run links or replaying stale data", async () => {
  const item = {
    ...operation,
    run_id: "../other",
    step_count: 0,
    updated_at: null,
  };
  const results = { ...page, items: [item] };
  reply(
    new Response("private-error", { status: 503 }),
    results,
    { ...detail, operation: item, steps: [] },
    results,
    new Response("private-body", { status: 404 }),
  );
  await mount();
  expect(host.textContent).toContain("数据源暂不可用");
  expect(host.textContent).not.toMatch(/private-|暂无可见操作/);
  await click(".gw-operations > .gw-bar button");
  await click(".gw-operation");
  expect(host.textContent).toContain("没有可见步骤");
  expect(host.querySelector("a, .gw-hop")).toBeNull();
  expect(host.textContent).not.toContain("../other");
  await click(".gw-operations > .gw-bar button");
  expect(host.textContent).toContain("接口或记录不可用");
  expect(host.textContent).not.toMatch(/private-|没有可见步骤/);
});
