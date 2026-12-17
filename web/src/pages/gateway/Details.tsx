import { Sequence, snapshot } from "./Sequence.js";
import { CiGaps } from "./CiEvidence.js";
import { OwnerHistory } from "./Evidence.js";
import { safeIssueLink, Timestamp } from "../readViews.js";
import {
  missing,
  hookName,
  type Observation,
  type Endpoint,
} from "./projection.js";

export function Status({ event }: { event: Observation }) {
  return (
    <span className="gw-status" data-status={event.status}>
      {event.status}
    </span>
  );
}
export function Owner({
  event,
  root,
  full = false,
}: {
  event: Observation;
  root: string;
  full?: boolean;
}) {
  const run = event.owner;
  if (!run) return <span>服务级 · 归属未知</span>;
  const issue = safeIssueLink(run.issue?.url);
  return (
    <span className="gw-owner">
      <a href={`${root}/runs/${run.run_id}`} title={run.run_id}>
        {full ? `Open Run · ${run.run_id}` : run.run_id.slice(0, 8)}
      </a>
      {run.issue &&
        (issue ? (
          <a href={issue} target="_blank" rel="noopener noreferrer">
            {run.issue.identifier}
          </a>
        ) : (
          <span>{run.issue.identifier}</span>
        ))}
    </span>
  );
}
export function Progress({ event }: { event: Observation }) {
  return (
    <>
      <span className="gw-progress" aria-hidden="true">
        {event.stages.map(([name, state]) => (
          <i key={name} data-state={state} title={`${name}: ${state}`} />
        ))}
      </span>
      {event.wake?.state === "scheduled" ? "已调度" : event.stages[0][0]}
    </>
  );
}
export function Trusted({ value }: { value: string | null }) {
  return value && Number.isFinite(Date.parse(value)) ? (
    <span title={value}>
      <Timestamp value={value} />
    </span>
  ) : (
    <>{missing}</>
  );
}
export function EventDetails({
  event,
  root,
  bytes,
  profile,
}: {
  event: Observation;
  root: string;
  bytes?: number | null;
  profile: string;
}) {
  const { owner, wake, delegation } = event;
  const card = safeIssueLink(delegation?.issue_url);
  return (
    <>
      <div className="gw-bar">
        <Status event={event} />
        <span className="gw-tag">{event.kind}</span>
        <span>{event.endpoint}</span>
      </div>
      <h2>
        {event.purpose} · {event.target}
      </h2>
      <h3>操作时序 · 当前快照</h3>
      <Sequence {...snapshot(event)} />
      <p className="gw-hint">
        点击记录查看证据 · 圆点仅表示该方状态。操作 ID
        与逐跳序号未接入，无法回放中间消息。
      </p>
      {(delegation?.target === "Release CI (Ready)" ||
        delegation?.target === "Development Ready CI") && <CiGaps />}
      {wake && (
        <dl className="gw-receipts">
          <dt>唤醒范围</dt>
          <dd>当前人工答复，不是 CI 回执</dd>
          <dt>宿主签收</dt>
          <dd>无独立签收证据</dd>
          <dt>原 Run 消费</dt>
          <dd>{wake.state === "consumed" ? "已确认" : "未确认"}</dd>
        </dl>
      )}
      <p className="gw-hint">
        {owner
          ? `归属工单 · ${owner.issue?.identifier ?? "未知"}`
          : "来源工单与 Run 未知"}{" "}
        · 传输：{event.transport}
      </p>
      <Owner event={event} root={root} full />
      {owner && (
        <p>
          当前 Task · {owner.current_task ?? missing} · Revision ·{" "}
          {owner.revision}
        </p>
      )}
      <p className="gw-note" data-status={event.status}>
        {event.receipt}
      </p>
      <h3>最后确认点</h3>
      <p>
        <b>{event.confirmed}</b> ·{" "}
        {event.trusted ? <Trusted value={event.trusted} /> : "时间未知"}
      </p>
      <p className="gw-hint">
        缺失证据：{event.gap}。缺少调用关联 ID，不与其他记录串联。
      </p>
      <h3>阶段 · 非历史时间线</h3>
      <ol>
        {event.stages.map(([name, state]) => (
          <li data-state={state} key={name}>
            <b>{name}</b> · {state}
          </li>
        ))}
      </ol>
      <h3>Attempts & receipts · 尝试与回执</h3>
      <dl>
        <dt>当前状态</dt>
        <dd>{event.result}</dd>
        {wake && (
          <>
            <dt>投影状态</dt>
            <dd>
              {wake.state}
              {event.status === "Unknown" && " · 不代表远端已拒绝"}
            </dd>
          </>
        )}
        {wake ? (
          <>
            <dt>原因</dt>
            <dd>{wake.reason ?? "未提供"}</dd>
            <dt>记录的退避</dt>
            <dd>
              {wake.backoff_seconds == null
                ? "未提供"
                : `${wake.backoff_seconds} s`}
            </dd>
            <dt>记录的重试时间</dt>
            <dd>
              {wake.retry_at ? <Timestamp value={wake.retry_at} /> : "未提供"}
            </dd>
          </>
        ) : delegation ? (
          <>
            <dt>委派目标</dt>
            <dd>{event.executor}</dd>
            <dt>等待时长（采样时）</dt>
            <dd>{delegation.wait_duration_ms} ms</dd>
            <dt>已记录重试</dt>
            <dd>{delegation.retry_count}</dd>
            <dt>委派工单</dt>
            <dd>
              {card ? (
                <a href={card} target="_blank" rel="noopener noreferrer">
                  查看关联工单
                </a>
              ) : (
                "未知"
              )}
            </dd>
          </>
        ) : (
          <>
            <dt>最后接收大小</dt>
            <dd>{bytes == null ? missing : `${bytes} B`}</dd>
          </>
        )}
        <dt>尝试次数 / 明细</dt>
        <dd>{missing}</dd>
        <dt>事件 ID</dt>
        <dd>{missing}</dd>
        <dt>调用方 / 执行方实例</dt>
        <dd>未知</dd>
        {owner && (
          <>
            <dt>Run 更新时间</dt>
            <dd>
              <Timestamp value={owner.updated_at} /> · 非回执时间
            </dd>
          </>
        )}
      </dl>
      {owner?.current_task && <OwnerHistory profile={profile} owner={owner} />}
    </>
  );
}
export function EndpointDetails({
  endpoint,
  buffered,
  open,
}: {
  endpoint: Endpoint;
  buffered?: number | null;
  open: (event: Observation) => void;
}) {
  return (
    <>
      <span className="gw-tag">{endpoint.kind}</span>
      <h2>{endpoint.key}</h2>
      <p className="gw-note">{endpoint.note}</p>
      <dl>
        <dt>健康采样</dt>
        <dd>{missing}</dd>
        {endpoint.kind === "Wake" && (
          <>
            <dt>确认拒绝 / 结果未知</dt>
            <dd>
              {endpoint.events.length
                ? `${endpoint.events.filter((e) => e.status === "Failed").length} / ${endpoint.events.filter((e) => e.status === "Unknown").length}`
                : missing}{" "}
              · 仅已加载
            </dd>
          </>
        )}
        <dt>职责</dt>
        <dd>{endpoint.purpose}</dd>
        <dt>调用者</dt>
        <dd>{endpoint.caller}</dd>
        <dt>服务对象</dt>
        <dd>{endpoint.service}</dd>
        <dt>端点实例</dt>
        <dd>未知</dd>
        <dt>Transport</dt>
        <dd>{endpoint.transport}</dd>
        {endpoint.key === hookName && (
          <>
            <dt>服务级缓冲条数</dt>
            <dd>{buffered ?? missing}</dd>
          </>
        )}
        <dt>最后可信时间</dt>
        <dd>
          <Trusted value={endpoint.trusted} />
        </dd>
        <dt>断连原因</dt>
        <dd>{missing}</dd>
      </dl>
      <h3>关联事件 · 按职责归类，非调用链</h3>
      {endpoint.events.length ? (
        endpoint.events.map((e) => (
          <button
            type="button"
            className="gw-related"
            key={e.key}
            onClick={() => {
              open(e);
            }}
          >
            <Status event={e} />
            <span>
              {e.purpose} · {e.target} {e.owner?.run_id.slice(0, 8)}
              <br />
              {e.caller} → {e.executor} · {e.result}
            </span>
          </button>
        ))
      ) : (
        <p>暂无可见记录，不能推断无流量。</p>
      )}
    </>
  );
}
