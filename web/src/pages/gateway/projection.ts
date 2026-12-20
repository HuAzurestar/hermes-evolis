import type { components } from "../../api.js";

type Schema = components["schemas"];
export type Run = Schema["RunSummary"];
type System = Schema["SystemPanel"];
type Wake = Schema["RunWakeStatus"];
export const missing = "未接入";
export const order = [
  "Failed",
  "Waiting",
  "Scheduled",
  "Received",
  "Unknown",
  "Done",
] as const;
type Status = (typeof order)[number];
export type Stage = [string, "confirmed" | "waiting" | "failed" | "unknown"];
type Progress = {
  status: Status;
  stages: Stage[];
  receipt: string;
  result: string;
  confirmed: string;
  gap: string;
};
// A Run snapshot only describes the current offer. Never manufacture a history,
// an event ID, a transport, or a receipt time from a Run revision.
const wakeProgress: Record<Wake["state"], Progress> = {
  pending: {
    result: "等待投递回执",
    confirmed: "已有唤醒意图",
    gap: "投递与消费回执",
    status: "Waiting",
    stages: [
      ["Deliver", "waiting"],
      ["Consumed", "unknown"],
    ],
    receipt: "等待投递回执，尚未确认宿主接收。",
  },
  backoff: {
    result: "退避中，未确认消费",
    confirmed: "已记录退避",
    gap: "接收与消费回执",
    status: "Waiting",
    stages: [
      ["Backoff", "waiting"],
      ["Consumed", "unknown"],
    ],
    receipt: "投递退避中，尚未确认消费。",
  },
  rejected: {
    result: "投递被拒绝",
    confirmed: "当前投递已拒绝",
    gap: "业务执行结果",
    status: "Failed",
    stages: [
      ["Deliver", "failed"],
      ["Consumed", "unknown"],
    ],
    receipt: "投递被拒绝，不代表 Run 执行失败。",
  },
  scheduled: {
    result: "已调度，未确认消费",
    confirmed: "已调度",
    gap: "单独签收、消费回执与执行结果",
    status: "Scheduled",
    stages: [
      ["Scheduled", "confirmed"],
      ["Consumed", "waiting"],
    ],
    receipt: "已调度，签收未确认，尚无消费回执。不能据此确认执行。",
  },
  consumed: {
    result: "已确认消费",
    confirmed: "原 Run 已消费",
    gap: "后续业务执行结果",
    status: "Done",
    stages: [["Consumed", "confirmed"]],
    receipt: "原 Run 已确认消费，不代表任务完成。",
  },
};
const unknown: Progress = {
  result: "结果未知",
  confirmed: "仅有唤醒记录",
  gap: "投递结果与消费回执",
  status: "Unknown",
  stages: [["Delivery", "unknown"]],
  receipt: "投递状态未知。",
};
export const wakeName = "会话唤醒";
export const unknownField = "未知";
type Delegation = Schema["QueuedDelegation"];
export type OwnerRef = Pick<
  Run,
  "run_id" | "current_task" | "revision" | "issue" | "updated_at"
>;
export type RouteInfo = {
  purpose: string;
  caller: string;
  executor: string;
  service: string;
  transport: string;
  endpoint: string;
};
const wakeRoute: RouteInfo = {
  purpose: "唤醒原会话",
  caller: "Evolis",
  executor: "目标宿主未知",
  service: "原 Run 会话",
  transport: unknownField,
  endpoint: wakeName,
};
const hookRoute: RouteInfo = {
  purpose: "接收 Hook 通知",
  caller: "发送方未知",
  executor: "Dashboard 接收器",
  service: "服务级事件缓冲区",
  transport: "HTTP",
  endpoint: "Dashboard Hook",
};
export const hookName = hookRoute.endpoint;
export type Observation = Progress &
  RouteInfo & {
    key: string;
    kind: "Wake" | "Hook" | "Delegation";
    target: string;
    trusted: string | null;
    owner: OwnerRef | null;
    delegation?: Delegation;
    wake: Wake | null;
  };
export function observations(rows: Run[], system?: System): Observation[] {
  const events: Observation[] = [];
  for (const {
    run_id,
    revision,
    current_task,
    issue,
    summary,
    workflow_id,
    host_kind,
    updated_at,
    wake_delivery: wake,
  } of rows) {
    if (!wake || !/^[a-f0-9]{32}$/.test(run_id)) continue;
    const uncertain =
      wake.state === "rejected" &&
      [
        "gateway_write_unconfirmed",
        "gateway_admission_unconfirmed",
        "cli_timeout",
        "cli_io_error",
      ].includes(wake.reason ?? "");
    const progress =
      !uncertain && Object.hasOwn(wakeProgress, wake.state)
        ? wakeProgress[wake.state]
        : unknown;
    events.push({
      ...wakeRoute,
      ...progress,
      executor: host_kind === "hermes" ? "Hermes 宿主" : wakeRoute.executor,
      // Selection follows the Run’s current slot, not an inferred delivery ID.
      key: `wake:${run_id}`,
      kind: "Wake",
      target: summary || workflow_id,
      trusted: null,
      owner: { run_id, revision, current_task, issue, updated_at },
      wake,
    });
  }
  // System exposes just the latest service-wide receipt, not one row per buffered Hook.
  const last = system?.hook_last_received_at;
  if (last && Number.isFinite(Date.parse(last)))
    events.push({
      ...hookRoute,
      key: "latest-service-hook",
      kind: "Hook",
      target: "服务级事件缓冲区",
      result: "已接收，处理结果未知",
      confirmed: "接收器已缓冲",
      gap: "发送方、Run 归属与消费回执",
      trusted: last,
      owner: null,
      wake: null,
      status: "Received",
      stages: [
        ["Received", "confirmed"],
        ["Consumed", "unknown"],
      ],
      receipt: "服务已接收 Hook，归属 Profile、处理结果和消费回执未接入。",
    });
  return events;
}
// The server resolves a reservation by operation, claim, binding and task.
// The browser can only verify the enclosing snapshot, not join to a Wake.
export function delegationEvent(
  row: Run,
  detail: Schema["RunDetail"],
): Observation | null {
  const wait = detail.queued_delegation;
  const { run_id, revision, current_task, issue, updated_at } = row;
  if (
    !wait ||
    !current_task ||
    row.state !== "Q" ||
    detail.state !== "Q" ||
    !/^[a-f0-9]{32}$/.test(run_id) ||
    detail.run_id !== run_id ||
    detail.revision !== revision ||
    detail.current_task !== current_task ||
    detail.task_states[current_task] !== "Q"
  )
    return null;
  const review = wait.target === "Multica review";
  const external =
    review ||
    [
      "Multica role",
      "Multica role: Lean",
      "Multica role: Writer",
      "Multica role: PDF builder",
    ].includes(wait.target);
  const subagent = wait.target === "Hermes subagent";
  const development = wait.target === "Development Ready CI";
  const ci = [
    "Release CI (Ready)",
    "Release CD (fixed tag)",
    "Release CI/CD",
  ].includes(wait.target);
  const purpose = review
    ? "等待外部审核"
    : ci
      ? "等待发布检查"
      : "等待委派结果";
  return {
    key: `delegation:${run_id}:${revision}`,
    kind: "Delegation",
    owner: { run_id, revision, current_task, issue, updated_at },
    purpose: development ? "等待开发就绪检查" : purpose,
    caller: "Evolis",
    executor: external || subagent || development ? wait.target : unknownField,
    service: development ? "开发任务" : ci ? "发布任务" : "委派任务",
    transport: unknownField,
    endpoint: development
      ? "开发就绪检查"
      : external
        ? "Multica 委派"
        : subagent
          ? "Hermes 子任务"
          : ci
            ? "发布检查"
            : unknownField,
    target: `${ci ? wait.target + " · " : ""}${row.summary || row.workflow_id} · ${current_task}`,
    status: "Waiting",
    result: "等待中，执行结果未知",
    stages: [
      ["已登记等待", "confirmed"],
      ["返回结果", "unknown"],
    ],
    receipt: "已核对当前委派。等待不代表对方已接收或执行。",
    confirmed: "已登记等待",
    gap: "执行方实例、接收与完成回执",
    trusted: null,
    wake: null,
    delegation: wait,
  };
}
export type Endpoint = RouteInfo & {
  key: string;
  kind: string;
  note: string;
  events: Observation[];
  trusted: string | null;
};
// These are logical roles. Group for browsing, never for causal attribution.
export function endpoints(events: Observation[]): Endpoint[] {
  const sources: Endpoint[] = [
    {
      ...wakeRoute,
      key: wakeName,
      kind: "Wake",
      note: "仅展示当前 Profile 可见的唤醒投影，未提供实例、通道或端点健康采样。",
      events: [],
      trusted: null,
    },
    {
      ...hookRoute,
      key: hookName,
      kind: "Hook",
      note: "服务级缓冲区，不按 Profile 区分。接收记录不是健康探针。",
      events: [],
      trusted: null,
    },
  ];
  for (const event of events) {
    if (event.endpoint === unknownField) continue;
    let source = sources.find((s) => s.key === event.endpoint);
    if (!source) {
      const { purpose, caller, executor, service, transport, endpoint, kind } =
        event;
      source = {
        purpose,
        caller,
        executor,
        service,
        transport,
        endpoint,
        kind,
        key: endpoint,
        note: "委派目标是逻辑角色，不证明具体执行实例或通信协议。",
        events: [],
        trusted: null,
      };
      sources.push(source);
    }
    source.events.push(event);
    if (event.kind === "Hook") source.trusted = event.trusted;
  }
  return sources;
}
