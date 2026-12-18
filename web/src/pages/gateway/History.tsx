import { skipToken, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import {
  getGatewayOperation,
  listGatewayOperations,
  type GatewayDetail,
  type GatewayFilters,
  type GatewayOperation,
} from "../../api/gateway.js";
import { DashboardReadError } from "../../api/request.js";
import { Trusted } from "./Details.js";
import { Sequence, type Message } from "./Sequence.js";
import "./history.css";

const endpoints = ["github", "hermes", "multica", "gateway"] as const;
const windows = [1, 6, 12, 24, 48, 72, 168, 720];

function runId(item: GatewayOperation) {
  return item.run_id && /^[a-f0-9]{32}$/.test(item.run_id) ? item.run_id : null;
}

// The server supplies the operation boundary and step order. Labels identify
// display lanes, not individual processes. Repeated steps are distinct facts.
function timeline(operation: GatewayOperation, steps: GatewayDetail["steps"]) {
  const names = new Set([operation.caller, operation.executor]);
  const messages: Message[] = steps.map((step, position) => {
    names.add(step.caller);
    names.add(step.executor);
    return {
      id: JSON.stringify([position, step]),
      from: step.caller,
      to: step.executor,
      kind: "step",
      action: step.action,
      when: step.timestamp ?? "时间未知",
      evidence: [
        `${step.caller} → ${step.executor}`,
        `来源：${step.source}`,
        `回执：${step.receipt ?? "未知"}`,
        `原因：${step.reason ?? "未知"}`,
      ].join(" · "),
    };
  });
  return {
    actors: Array.from(names, (name) => ({ id: name, name })),
    messages,
  };
}

function OperationRow({
  item,
  selected,
  toggle,
}: {
  item: GatewayOperation;
  selected: boolean;
  toggle: () => void;
}) {
  return (
    <li>
      <button
        type="button"
        className="gw-operation"
        aria-expanded={selected}
        onClick={toggle}
      >
        <span>
          <strong>{item.purpose}</strong>
          <span>
            {item.caller} → {item.executor}
          </span>
          <span className="gw-hint">
            {[item.issue, item.task, runId(item)?.slice(0, 8)]
              .filter(Boolean)
              .join(" · ")}
          </span>
        </span>
        <span>
          <span className="gw-status">{item.status}</span>
          {item.reason && <span>{item.reason}</span>}
          <span className="gw-hint">
            {item.endpoint} · {item.source}
          </span>
        </span>
        <span>
          <span>
            {item.updated_at ? <Trusted value={item.updated_at} /> : "时间未知"}
          </span>
          <span className="gw-action">
            {item.step_count} 步 · {selected ? "收起时序" : "查看时序"}
          </span>
        </span>
      </button>
    </li>
  );
}

function OperationEvidence({
  root,
  detail: { operation, steps },
}: {
  root: string;
  detail: GatewayDetail;
}) {
  const run = runId(operation);
  return (
    <>
      <div className="gw-bar">
        <strong className="gw-status">{operation.status}</strong>
        <span className="gw-tag">{operation.endpoint}</span>
        <span>{operation.transport ?? "传输方式未知"}</span>
      </div>
      <h2>{operation.purpose}</h2>
      <p>
        {operation.caller} → {operation.executor}
      </p>
      <p>原因：{operation.reason ?? "未知"}</p>
      <div className="gw-owner">
        {run ? (
          <a href={`${root}/runs/${run}`}>查看 Run · {run}</a>
        ) : (
          <span>无可用 Run 链接</span>
        )}
        {operation.issue && <span>工单 · {operation.issue}</span>}
        {operation.task && <span>Task · {operation.task}</span>}
      </div>
      <h3>操作时序 · {steps.length} 步</h3>
      {steps.length ? (
        <>
          <p className="gw-hint">
            点击步骤查看回执与原因。圆点是本地记录，箭头只表示调用方向，不代表已送达。无时间的步骤列在最后，先后未知。
          </p>
          <Sequence {...timeline(operation, steps)} />
        </>
      ) : (
        <p>没有可见步骤，无法确认中间过程。</p>
      )}
      <dl>
        <dt>来源</dt>
        <dd>{operation.source}</dd>
        <dt>操作 ID</dt>
        <dd>{operation.operation_id}</dd>
        <dt>更新时间</dt>
        <dd>
          {operation.updated_at ? (
            <Trusted value={operation.updated_at} />
          ) : (
            "时间未知"
          )}
        </dd>
      </dl>
    </>
  );
}

function failure(error: Error) {
  if (error instanceof DashboardReadError) {
    if (error.status === 403) return "当前没有读取权限。";
    if (error.status === 404) return "接口或记录不可用。";
    if (error.status === 503) return "数据源暂不可用，请稍后刷新。";
  }
  return "读取失败，请刷新重试。";
}

// Two GETs can straddle a write. Do not attach an old sequence to a new
// summary, even when the operation ID is stable across the refresh.
function matches(
  profile: string,
  item: GatewayOperation,
  detail: GatewayDetail,
) {
  const other = detail.operation;
  return (
    detail.profile === profile &&
    other.operation_id === item.operation_id &&
    other.endpoint === item.endpoint &&
    other.run_id === item.run_id &&
    other.task === item.task &&
    other.issue === item.issue &&
    other.source === item.source &&
    other.purpose === item.purpose &&
    other.caller === item.caller &&
    other.executor === item.executor &&
    other.transport === item.transport &&
    other.reason === item.reason &&
    other.updated_at === item.updated_at &&
    other.status === item.status &&
    other.step_count === item.step_count &&
    detail.steps.length === item.step_count
  );
}

export function History({
  profile,
  root,
  online,
}: {
  profile: string;
  root: string;
  online: boolean;
}) {
  const [filters, setFilters] = useState<GatewayFilters>({ window_hours: 24 });
  const [selected, select] = useState<string | null>(null);
  const scope = [profile, "gateway", filters];
  const page = useQuery({
    queryKey: [...scope, "list"],
    queryFn: ({ signal }) => listGatewayOperations(profile, filters, signal),
    retry: false,
    refetchOnReconnect: "always",
  });
  const data = page.data;
  const mismatch =
    data &&
    (data.profile !== profile ||
      data.window_hours !== filters.window_hours ||
      (filters.endpoint &&
        data.items.some(
          (item) => item.endpoint.toLowerCase() !== filters.endpoint,
        )));
  const items = !mismatch && page.isSuccess ? page.data.items : [];
  const current = items.find((item) => item.operation_id === selected);
  const detail = useQuery({
    queryKey: [...scope, "detail", current?.operation_id],
    queryFn: current
      ? ({ signal }) =>
          getGatewayOperation(profile, current.operation_id, filters, signal)
      : skipToken,
    retry: false,
    refetchOnReconnect: "always",
  });
  const busy = page.isFetching || detail.isFetching;
  return (
    <section className="gw-operations" aria-label="操作历史">
      <div className="gw-bar">
        <h2>操作历史</h2>
        <label>
          时间窗口{" "}
          <select
            aria-label="时间窗口"
            value={filters.window_hours}
            onChange={(e) => {
              select(null);
              setFilters({
                ...filters,
                window_hours: Number(e.currentTarget.value),
              });
            }}
          >
            {windows.map((hours) => (
              <option key={hours} value={hours}>
                最近 {hours} 小时
              </option>
            ))}
          </select>
        </label>
        <label>
          历史端点{" "}
          <select
            aria-label="历史端点"
            value={filters.endpoint ?? ""}
            onChange={(e) => {
              const endpoint = endpoints.find(
                (name) => name === e.currentTarget.value,
              );
              select(null);
              setFilters({ ...filters, endpoint });
            }}
          >
            <option value="">全部端点</option>
            {endpoints.map((name) => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
        </label>
        <button
          type="button"
          disabled={!online || busy}
          onClick={() => {
            void page.refetch();
            if (current) void detail.refetch();
          }}
        >
          刷新历史
        </button>
        {busy && <span role="status">正在读取操作历史…</span>}
      </div>
      {page.isError ? (
        <p role="alert">操作历史：{failure(page.error)}</p>
      ) : mismatch ? (
        <p role="alert">历史记录与当前 Profile 或筛选范围不符，未显示。</p>
      ) : data ? (
        <>
          <div className="gw-bar gw-hint">
            <span>
              本页 {items.length} 条操作 · 仅限当前 Profile 可见的持久化记录
            </span>
            {data.partial && (
              <span role="status">部分来源不可用，历史不完整。</span>
            )}
            {data.truncated && (
              <span role="status">结果已截断，请缩小时间窗口或选择端点。</span>
            )}
          </div>
          {!items.length && (
            <p role="status">此范围暂无可见操作，不代表没有调用。</p>
          )}
          {selected && !current && (
            <p role="status">所选操作已不在当前结果中。</p>
          )}
          <div className={current ? "gw-layout" : undefined}>
            {items.length > 0 && (
              <ol aria-label="历史操作列表">
                {items.map((item) => (
                  <OperationRow
                    key={item.operation_id}
                    item={item}
                    selected={item === current}
                    toggle={() => {
                      select(item === current ? null : item.operation_id);
                    }}
                  />
                ))}
              </ol>
            )}
            {current && (
              <aside
                className="dashboard-panel"
                aria-label="操作详情"
                key={current.operation_id}
              >
                {detail.isError ? (
                  <p role="alert">操作详情：{failure(detail.error)}</p>
                ) : detail.isPending ? (
                  <p role="status">正在读取操作步骤…</p>
                ) : matches(profile, current, detail.data) ? (
                  <OperationEvidence root={root} detail={detail.data} />
                ) : (
                  !busy && (
                    <p role="alert">
                      操作详情与列表不符，未关联步骤。请刷新历史。
                    </p>
                  )
                )}
              </aside>
            )}
          </div>
        </>
      ) : null}
    </section>
  );
}
