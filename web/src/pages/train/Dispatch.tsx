import { useState } from "react";
import type { Live } from "./commands.js";
import { isId } from "./board-read.js";
import type { Review } from "./Intent.js";
const reasons = {
  slot_busy: "发车位已被占用",
  paused: "队列暂停",
  native_workflow_required: "必须由原生流程核验",
};
const split: Record<string, string> = {
  no_pack: "禁止合包",
  size_limit: "批次上限",
  line_overlap: "行级冲突",
  stable_single: "稳定分支单发",
};
export function Dispatch({ data, review }: { data: Live; review?: Review }) {
  const { view, plan } = data;
  const [pack, setPack] = useState(""),
    [pr, setPr] = useState("");
  const revision = view.queue_revision,
    slot = view.dispatch_slot;
  const first = plan?.assembly.batches[0];
  const car = first?.cars.length === 1 ? first.cars[0] : null;
  return (
    <section className="dashboard-panel" aria-label="原生交接">
      <h2>发车组装台 · develop</h2>
      <p>
        当前原生 Pack 最多接收 3
        辆；超限请调整批次上限并重新核对。记录预演会更新画布版本，旧选择可能失效。多车须将最新有序来源和操作
        ID 交给 evolis-train-pack；完成集成热测后，用原生清单包 ID 请求预留。
      </p>
      {view.batches.map((b, i) => (
        <section key={b.plan_id} className="train-batch">
          <h3>
            #{i + 1} · {b.members.length} 辆 ·{" "}
            {b.split_reason
              ? (split[b.split_reason] ?? b.split_reason)
              : "未拆分"}
          </h3>
          <p className="train-warn">
            {b.blocked_by.map((k) => reasons[k]).join(" · ")}
          </p>
          <ol>
            {b.members.map((m) => (
              <li key={m.node_id}>
                {m.issue_id} · g{m.generation} {m.no_pack ? "· 禁止合包" : ""}
                <br />
                {m.fixed_tag} · {m.head_sha}
                <br />
                来源 {m.source_run_id}
              </li>
            ))}
          </ol>
          {review && (
            <button
              type="button"
              onClick={() => {
                review(`记录预演 #${i + 1} · 不会启动 Run`, {
                  action: "preview",
                  idempotency_key: crypto.randomUUID(),
                  expected_revision: view.revision,
                  expected_target_epoch: view.target_epoch,
                  plan_id: b.plan_id,
                  ordered_nodes: b.members.map(({ node_id, generation }) => ({
                    node_id,
                    generation,
                  })),
                });
              }}
            >
              记录预演 #{i + 1}
            </button>
          )}
        </section>
      ))}
      {view.previous_tail_operation_id && (
        <p>
          已退役尾批 · 查询历史 {view.previous_tail_operation_id}
          ，不可复用旧授权。
        </p>
      )}
      {!plan ? (
        <p role="alert">队列快照不一致，刷新后重试。</p>
      ) : !review ? (
        <p>只读 · 需操作员权限。</p>
      ) : slot ? (
        <>
          {slot.phase === "pending_promotion" && (
            <button
              type="button"
              onClick={() => {
                review("仅释放未绑定或已验证取消的预留", {
                  revision,
                  pack_id: slot.train_id,
                  confirm: slot.promotion_run_id
                    ? "release-cancelled"
                    : "release-unbound",
                });
              }}
            >
              {slot.promotion_run_id ? "核验取消并释放" : "释放未绑定预留"}
            </button>
          )}
          {slot.phase === "post_smoke_failed" && view.paused && (
            <>
              <label>
                已合并回滚 PR 编号
                <input
                  value={pr}
                  onChange={(e) => {
                    setPr(e.target.value);
                  }}
                />
              </label>
              <button
                type="button"
                disabled={!/^[1-9][0-9]{0,18}$/.test(pr)}
                onClick={() => {
                  review("核对已合并回滚 · 不创建或合并 PR", {
                    revision,
                    pack_id: slot.train_id,
                    confirm: "verify-merged-rollback",
                    pull_request: pr,
                  });
                }}
              >
                核对回滚
              </button>
            </>
          )}
        </>
      ) : view.paused ? (
        <p>恢复后才能预合包或预留。</p>
      ) : (
        <>
          {first?.can_prepack && car && (
            <button
              type="button"
              onClick={() => {
                review("单车预合包 · 服务端将复核来源与前驱", {
                  revision,
                  run_ids: [car.run_id],
                });
              }}
            >
              单车预合包 · {car.run_id}
            </button>
          )}
          <label>
            已核验的包 ID
            <input
              value={pack}
              onChange={(e) => {
                setPack(e.target.value);
              }}
              placeholder="不是计划 ID 或 Run ID"
            />
          </label>
          <button
            type="button"
            disabled={!isId(pack) || !plan.ready.length}
            onClick={() => {
              review("申请发车预留 · 不代表批准或启动晋级", {
                revision,
                pack_id: pack,
              });
            }}
          >
            发车预留
          </button>
        </>
      )}
      <p className="tw-muted">
        坏车隔离在原生 Run 中确认。已预留不等于已晋级，审批、CI
        和回滚许可彼此独立。
      </p>
    </section>
  );
}
