import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { getSystem } from "../../api/client.js";
import { useRunWorkset, worksetRows } from "../RunWorkset.js";
import { EventDetails, EndpointDetails, Trusted } from "./Details.js";
import { Grid, eventColumns, endpointColumns } from "./Grid.js";
import {
  observations,
  endpoints,
  order,
  missing,
  type Observation,
} from "./projection.js";
import { Coverage, useDelegation } from "./Evidence.js";
import "./gateway.css";

const initial = { q: "", endpoint: "", kind: "", statuses: [] as string[] };
export default function Gateway({
  profile,
  root,
}: {
  profile: string;
  root: string;
}) {
  const runs = useRunWorkset(profile, "?sort=updated_desc");
  const system = useQuery({
    queryKey: [profile, "system"],
    queryFn: () => getSystem(profile),
  });
  const panel = system.data?.profile === profile ? system.data : undefined;
  const rows = worksetRows(runs.data?.pages);
  const events = observations(rows, panel);
  const [lookup, setLookup] = useState("");
  const queued = rows.filter(
    (r) => r.state === "Q" && r.current_task && /^[a-f0-9]{32}$/.test(r.run_id),
  );
  const current = queued.find((r) => `${r.run_id}:${r.revision}` === lookup);
  const delegation = useDelegation(profile, current);
  if (current && delegation.isSuccess && delegation.data)
    events.unshift(delegation.data);
  const sources = endpoints(events);
  const [view, setView] = useState("Events");
  const [filters, setFilters] = useState(initial);
  const [selected, select] = useState<string | null>(null);
  const { q, kind, endpoint, statuses } = filters;
  const isEvents = view === "Events";
  const search = q.trim().toLowerCase();
  const matches = events.filter(
    (e) =>
      (!statuses.length || statuses.includes(e.status)) &&
      (!kind || kind === e.kind) &&
      (!endpoint || endpoint === e.endpoint) &&
      [
        e.target,
        e.kind,
        e.purpose,
        e.caller,
        e.executor,
        e.result,
        e.transport,
        e.owner?.issue?.identifier,
        e.owner?.run_id,
        e.owner?.current_task,
        e.endpoint,
        e.wake?.reason,
        e.wake?.state,
      ]
        .join(" ")
        .toLowerCase()
        .includes(search),
  );
  const visible = sources.filter((s) =>
    [
      s.key,
      s.kind,
      s.transport,
      s.purpose,
      s.caller,
      s.service,
      ...s.events.map((e) => e.executor),
    ]
      .join(" ")
      .toLowerCase()
      .includes(search),
  );
  const event = matches.find((e) => e.key === selected) ?? matches.at(0);
  const source = visible.find((s) => s.key === selected) ?? visible.at(0);
  const loading = runs.isPending || system.isPending;
  const partial = runs.data?.pages.some((page) => page.complete === false);
  const unavailable =
    runs.isError || system.isError || !!(system.data && !panel);
  function open(e: Observation) {
    setView("Events");
    setFilters(initial);
    select(e.key);
  }
  function toggle(status: string) {
    setFilters({
      ...filters,
      statuses: statuses.includes(status)
        ? statuses.filter((s) => s !== status)
        : [...statuses, status],
    });
  }
  return (
    <section className="gw" aria-label="Gateway">
      <div className="gw-bar gw-summary">
        <strong>只读</strong>
        <button
          type="button"
          disabled={
            runs.isFetching || system.isFetching || delegation.isFetching
          }
          onClick={() => {
            void runs.refetch();
            void system.refetch();
            if (current) void delegation.refetch();
          }}
        >
          刷新投影
        </button>
        <span>Daemon · {panel?.daemon?.state ?? missing}</span>
        <span>
          Hook 缓冲（服务级） · {panel?.hook_events_buffered ?? missing}
        </span>
        <span>
          Hook 最后可信时间 ·{" "}
          <Trusted value={panel?.hook_last_received_at ?? null} />
        </span>
        <span>端点健康 · 未接入</span>
      </div>
      <div className="gw-bar">
        <h1>Gateway</h1>
        <div className="gw-segments">
          {["Events", "Endpoints"].map((tab) => (
            <button
              key={tab}
              type="button"
              aria-pressed={view === tab}
              onClick={() => {
                if (view !== tab) {
                  setView(tab);
                  setFilters(initial);
                  select(null);
                }
              }}
            >
              {tab}
            </button>
          ))}
        </div>
        <span className="gw-hint">
          当前唤醒、按需核对的委派与最近一条服务级 Hook · 非完整账本
        </span>
      </div>
      <Coverage panel={panel} />
      {(queued.length > 0 || lookup) && (
        <div className="gw-bar">
          <label>
            核对委派 ·{" "}
            <select
              value={current ? lookup : ""}
              onChange={(e) => {
                const id = e.currentTarget.value;
                setLookup(id);
                setFilters(initial);
                setView("Events");
                select(id ? `delegation:${id}` : null);
              }}
            >
              <option value="">选择已加载的 Q Run</option>
              {queued.map((row) => (
                <option
                  key={row.run_id}
                  value={`${row.run_id}:${row.revision}`}
                >
                  {row.issue?.identifier ?? row.workflow_id} ·{" "}
                  {row.current_task} · {row.run_id.slice(0, 8)}
                </option>
              ))}
            </select>
          </label>
          {lookup &&
            (!current ? (
              <span role="status">
                修订已变化或 Run 不可见，未沿用委派信息。
              </span>
            ) : delegation.isError ? (
              <span role="alert">委派读取失败，未关联。</span>
            ) : delegation.isPending ? (
              <span role="status">核对中…</span>
            ) : !delegation.data ? (
              <span role="status">没有匹配的委派证据，结果未知。</span>
            ) : (
              <span>仅当前所选委派 · r{current.revision}</span>
            ))}
        </div>
      )}
      {loading && <p role="status">正在读取投影…</p>}
      {unavailable && (
        <p role="alert">
          {runs.isError ? "Run 唤醒读取失败。" : ""}
          {system.isError || !!(system.data && !panel)
            ? "System 读取失败或 Profile 不匹配。"
            : ""}{" "}
          已保留的记录可能过期。
        </p>
      )}
      {panel?.access_mode === "read_only_preview" && (
        <p role="status">预览模式不公开唤醒与 Hook 回执。</p>
      )}
      {partial && <p role="status">Run 索引不完整，当前仅显示部分记录。</p>}
      <div className="gw-layout">
        <div className="min-w-0">
          {isEvents && (
            <>
              <div className="gw-bar gw-filters">
                <button
                  type="button"
                  aria-pressed={!statuses.length}
                  onClick={() => {
                    setFilters({ ...filters, statuses: [] });
                  }}
                >
                  All
                </button>
                {order.map((status) => {
                  const count = events.filter(
                    (e) => e.status === status,
                  ).length;
                  return (
                    <button
                      key={status}
                      type="button"
                      aria-pressed={statuses.includes(status)}
                      onClick={() => {
                        toggle(status);
                      }}
                    >
                      <span className="gw-status" data-status={status}>
                        {status}
                      </span>{" "}
                      {events.length ? count : "—"}
                    </button>
                  );
                })}
                <button
                  type="button"
                  onClick={() => {
                    setFilters({
                      ...filters,
                      statuses: order.filter((s) => s !== "Done"),
                    });
                  }}
                >
                  Open only
                </button>
              </div>
              <div className="gw-bar gw-filters">
                {["Wake", "Hook", "Delegation"].map((k) => (
                  <button
                    key={k}
                    type="button"
                    aria-pressed={kind === k}
                    onClick={() => {
                      setFilters({ ...filters, kind: kind === k ? "" : k });
                    }}
                  >
                    {k}{" "}
                    {events.filter((e) => e.kind === k).length ||
                      "暂无可见回执"}
                  </button>
                ))}
                <span className="gw-hint">WS、RPC、子进程逐次记录未接入</span>
              </div>
            </>
          )}
          <div className="gw-bar">
            <input
              type="search"
              aria-label="Search Gateway"
              placeholder={isEvents ? "目标 / 工单 / Run" : "Search endpoints"}
              value={q}
              onChange={(e) => {
                setFilters({ ...filters, q: e.currentTarget.value });
              }}
            />
            {isEvents && (
              <select
                aria-label="Filter endpoint"
                value={endpoint}
                onChange={(e) => {
                  setFilters({ ...filters, endpoint: e.currentTarget.value });
                }}
              >
                <option value="">All endpoints</option>
                {sources.map((s) => (
                  <option key={s.key}>{s.key}</option>
                ))}
              </select>
            )}
            <button
              type="button"
              onClick={() => {
                setFilters(initial);
              }}
            >
              清除筛选
            </button>
            <span className="gw-hint">表头排序 · Shift 次排序 · ↑↓ 切换</span>
          </div>
          {isEvents ? (
            <Grid
              key="events"
              rows={matches}
              columns={eventColumns(root)}
              heading="Gateway Events"
              identify={(e) =>
                `${e.purpose} · ${e.owner?.run_id ?? e.target} · ${e.result}`
              }
              selected={event?.key ?? null}
              select={select}
              empty={
                events.length
                  ? "没有匹配的事件。"
                  : loading
                    ? "正在读取…"
                    : "暂无可见回执。未接入的来源不计入统计。"
              }
            />
          ) : (
            <Grid
              key="endpoints"
              rows={visible}
              columns={endpointColumns}
              heading="Gateway Endpoints"
              identify={(s) => s.key}
              selected={source?.key ?? null}
              select={select}
              empty="没有匹配的端点。"
            />
          )}
          <div className="gw-bar gw-foot">
            <span>
              仅统计已加载投影 · {rows.length} 个 Run ·{" "}
              {isEvents
                ? `${matches.length} / ${events.length} 条可见记录`
                : `${visible.length} 个逻辑端点`}
            </span>
            {runs.hasNextPage && (
              <button
                type="button"
                disabled={runs.isFetching}
                onClick={() => {
                  void runs.fetchNextPage();
                }}
              >
                加载更多 Runs
              </button>
            )}
          </div>
        </div>
        <aside
          className="dashboard-panel"
          aria-label="Gateway details"
          key={
            isEvents
              ? `${event?.key}:${event?.owner?.revision ?? event?.trusted}:${event?.wake?.state}`
              : source?.key
          }
        >
          {isEvents
            ? event && (
                <EventDetails
                  profile={profile}
                  event={event}
                  root={root}
                  bytes={panel?.hook_last_body_bytes}
                />
              )
            : source && (
                <EndpointDetails
                  endpoint={source}
                  open={open}
                  buffered={panel?.hook_events_buffered}
                />
              )}
          {!(isEvents ? event : source) && <p>没有可显示的详情。</p>}
        </aside>
      </div>
    </section>
  );
}
