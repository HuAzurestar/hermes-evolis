import { useState } from "react";
import type { Entry } from "../../api/fleet.js";

type SchedulingEvent = NonNullable<Entry["recent"]>[number];

const labels = new Map([
  ["auto_prepare", "自动发车 · 准入通过"],
  ["auto_launch_pack", "准备合包"],
  ["auto_pack", "等待合包回执"],
  ["auto_reserve", "候选已冻结"],
  ["auto_launch_promotion", "已预留发车位"],
  ["auto_promotion", "等待晋级回执"],
  ["auto_landed", "已核实落地"],
  ["auto_failed", "批次失败或取消"],
  ["pause", "暂停发车"],
  ["resume", "恢复发车"],
  ["reserve", "预留发车位"],
  ["release", "释放发车位"],
  ["dispatch_reserved", "预留发车位"],
  ["dispatch_released", "释放发车位"],
  ["dispatch_bound", "绑定晋级 Run"],
  ["completed", "已落地 · 冒烟通过"],
  ["post_smoke_failed", "落地冒烟失败"],
  ["rollback_reconciled", "已核对回滚"],
]);

function EventRow({ event }: { event: SchedulingEvent }) {
  const { created_at, action, pack_id, promotion_run_id, operation_id } = event;
  const date = new Date(created_at);
  return (
    <div className="mt-1 [overflow-wrap:anywhere]">
      <time dateTime={created_at} title={created_at}>
        {Number.isNaN(date.valueOf())
          ? created_at
          : date.toLocaleString("zh-CN", { hour12: false })}
      </time>
      {" · "}
      {labels.get(action) ?? action}
      {pack_id && <span title={pack_id}> · 包 {pack_id.slice(0, 8)}</span>}
      {promotion_run_id && (
        <span title={promotion_run_id}>
          {" "}
          · 晋级 {promotion_run_id.slice(0, 8)}
        </span>
      )}
      {operation_id && (
        <span title={operation_id}> · 操作 {operation_id.slice(0, 8)}</span>
      )}
    </div>
  );
}

export function SchedulingHistory({ train }: { train: Entry }) {
  // SQLite event IDs establish order even when several commits share a timestamp.
  const recent = train.recent;
  const events =
    Array.isArray(recent) &&
    recent.every(
      (event) =>
        Number.isSafeInteger(event.event_id) &&
        typeof event.created_at === "string" &&
        typeof event.action === "string" &&
        [event.pack_id, event.promotion_run_id, event.operation_id].every(
          (id) => id == null || typeof id === "string",
        ),
    )
      ? recent.slice().sort((a, b) => b.event_id - a.event_id)
      : undefined;
  const [expanded, expand] = useState(false);
  return (
    <section
      key={train.train_id}
      aria-label="调度记录"
      className="mt-4 border-t border-[var(--line)] pt-3 text-sm"
    >
      <b>调度记录 · 最新在前</b>
      {!events?.length && (
        <div>{events ? "暂无调度记录" : "调度记录不可用"}</div>
      )}
      {events?.slice(0, 3).map((event) => (
        <EventRow key={event.event_id} event={event} />
      ))}
      {events && events.length > 3 && (
        <div className="mt-2">
          <button
            type="button"
            aria-expanded={expanded}
            onClick={() => {
              expand(!expanded);
            }}
          >
            更早记录（{events.length - 3}）
          </button>
          <div hidden={!expanded}>
            {events.slice(3).map((event) => (
              <EventRow key={event.event_id} event={event} />
            ))}
          </div>
        </div>
      )}
    </section>
  );
}
