import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { WorkbenchShell } from "../../WorkbenchShell.js";
import { DashboardReadError } from "../../api/request.js";
import { boardSnapshot, guidance, history, isId } from "./board-read.js";
import type { BoardNode, NativeDispatchReceipt } from "./board-wire.js";

type Scope = { profile: string; root: string };
const phases = {
  reserved: "已预留 · 等待绑定晋级",
  promotion_bound: "已绑定晋级 · 等待结果",
  completed: "已落地 · 冒烟通过",
  released: "预留已释放 · 未核实落地",
  post_smoke_failed: "合并后冒烟失败 · 需要恢复",
  rollback_reconciled: "失败已回滚 · 非成功落地",
};
const life = {
  declared: "已声明",
  bound: "已绑定",
  ready: "已就绪",
  reserved: "已预留",
  landed: "已落地",
  unavailable: "不可用",
};
const waits = {
  waiting_for_landing: "等待前驱落地",
  awaiting_pin: "等待固定热测产物",
  already_bound: "已绑定",
  paused: "暂停中",
  landed: "已落地",
  unavailable: "不可用",
};
function Run({ id, root }: { id: string | null; root: string }) {
  return id ? <a href={`${root}/runs/${id}`}>{id}</a> : <>未绑定</>;
}
function Order({ ids }: { ids: string[] | null }) {
  return ids === null ? (
    <>不可核实</>
  ) : ids.length ? (
    <code>{ids.join(" → ")}</code>
  ) : (
    <>空</>
  );
}
function Receipt({
  item: r,
  root,
}: {
  item: NativeDispatchReceipt;
  root: string;
}) {
  return (
    <section aria-label="原生发车回执" className="train-batch">
      <h3 className={r.status === "completed" ? "tw-start" : "train-warn"}>
        {phases[r.status]}
      </h3>
      <dl className="train-fields">
        <dt>操作 ID</dt>
        <dd>{r.operation_id}</dd>
        <dt>车包 ID</dt>
        <dd>{r.pack_id}</dd>
        <dt>合包 Run</dt>
        <dd>
          <Run id={r.pack_run_id} root={root} />
        </dd>
        <dt>晋级 Run</dt>
        <dd>
          <Run id={r.promotion_run_id} root={root} />
        </dd>
        <dt>实际来源</dt>
        <dd>
          <Order ids={r.source_run_ids} />
        </dd>
        <dt>队列版本</dt>
        <dd>r{r.queue_revision}</dd>
        <dt>版本</dt>
        <dd>{r.version}</dd>
        <dt>合并 SHA</dt>
        <dd>{r.merge_sha ?? "未提供"}</dd>
        <dt>回滚 SHA</dt>
        <dd>{r.rollback_merge_sha ?? "未提供"}</dd>
        <dt>基线</dt>
        <dd>{r.base_sha}</dd>
        <dt>候选</dt>
        <dd>{r.head_sha}</dd>
        <dt>树</dt>
        <dd>{r.tree_sha}</dd>
        <dt>清单摘要</dt>
        <dd>{r.manifest_digest}</dd>
        <dt>选择摘要</dt>
        <dd>{r.selection_digest}</dd>
      </dl>
    </section>
  );
}
function History({ profile, root }: Scope) {
  const [entry, set] = useState("");
  const [id, select] = useState("");
  const q = useQuery({
    queryKey: [profile, "train", "develop", "selection", id],
    enabled: !!id,
    queryFn: ({ signal }) => history(profile, id, signal),
    retry: false,
    refetchOnWindowFocus: false,
    gcTime: 0,
  });
  const item = q.data;
  return (
    <section aria-label="历史选择">
      <h2>历史选择</h2>
      <p className="tw-muted">
        按原生操作 ID 查询。来源 Run、计划 ID 和车包 ID 不能代替。
      </p>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (isId(entry)) {
            if (id === entry) void q.refetch();
            else select(entry);
          }
        }}
      >
        <label>
          操作 ID
          <input
            value={entry}
            placeholder="32 位小写十六进制"
            onChange={(e) => {
              select("");
              set(e.target.value);
            }}
          />
        </label>
        <button type="submit" disabled={!isId(entry) || q.isFetching}>
          查询历史
        </button>
      </form>
      {id &&
        (q.isFetching ? (
          <p role="status">正在读取历史…</p>
        ) : q.isError || !item ? (
          <p role="alert">选择记录缺失或身份不符，不能据此判断是否执行。</p>
        ) : (
          <>
            <p>
              选择 r{item.selection_revision} · 当前 r{item.current_revision}
              {item.stale ? " · 原选择已过期，以下仅为历史记录" : ""}
            </p>
            {item.dispatch_receipt ? (
              <Receipt item={item.dispatch_receipt} root={root} />
            ) : (
              <p>
                合包 Run <Run id={item.pack_run_id} root={root} /> ·
                未取得发车回执，不能确认晋级。
              </p>
            )}
          </>
        ))}
    </section>
  );
}
function Node({ node: n, root }: { node: BoardNode; root: string }) {
  const heat = n.workflow_id === "evolis-development";
  return (
    <article className="train-batch">
      <h3>
        {heat ? "热测" : "晋级"} ·{" "}
        {n.lifecycle === "landed" && heat ? "热测交付" : life[n.lifecycle]}
        {n.no_pack ? " · 禁止合包" : ""}
      </h3>
      <dl className="train-fields">
        <dt>项目</dt>
        <dd>{n.project_id}</dd>
        <dt>工单</dt>
        <dd>{n.issue_id}</dd>
        <dt>节点</dt>
        <dd>
          {n.node_id} · g{n.generation}
        </dd>
        <dt>来源</dt>
        <dd>
          <Run id={n.source_run_id} root={root} />
        </dd>
        {!heat && (
          <>
            <dt>晋级 Run</dt>
            <dd>
              <Run id={n.run_id} root={root} />
            </dd>
          </>
        )}
        <dt>硬前驱</dt>
        <dd>{n.after.join("、") || "无"}</dd>
        {n.eligibility.reason && n.lifecycle !== "landed" && (
          <>
            <dt>原因</dt>
            <dd>{waits[n.eligibility.reason]}</dd>
          </>
        )}
        {n.eligibility.blocked_by.length > 0 && (
          <>
            <dt>未落地</dt>
            <dd>{n.eligibility.blocked_by.join("、")}</dd>
          </>
        )}
        {n.landing_receipt && (
          <>
            <dt>{heat ? "热测标签" : "落地 SHA"}</dt>
            <dd>{n.landing_receipt}</dd>
          </>
        )}
      </dl>
    </article>
  );
}
const labels = {
  aligned: "有序首批一致",
  empty: "双方均为空",
  conflict: "首批冲突",
  unavailable: "首批暂不可比",
};
function Snapshot({
  data,
  root,
}: {
  data: Awaited<ReturnType<typeof boardSnapshot>>;
  root: string;
}) {
  const { view, dag, comparison: c, tail, groups } = data;
  const slot = view.dispatch_slot;
  const hint = c?.reason ? guidance[c.reason] : null;
  return (
    <>
      <div className="tw-scope">
        <b>
          画布 r{view.revision} · 队列 r{view.queue_revision} · 槽位代次{" "}
          {view.target_epoch}
        </b>
        <span>{view.paused ? "已暂停" : "未暂停"}</span>
      </div>
      <section aria-label="有序首批对比" className="dashboard-panel">
        <h2>分批预演 · {c ? labels[c.status] : "未知（接口未返回对比）"}</h2>
        <p className="tw-muted">仅供核对，不代表已经合包或获准发车。</p>
        {hint && (
          <p className="train-warn">
            {hint[1]} · {hint[2]}
          </p>
        )}
        <dl className="train-fields">
          {c && (
            <>
              <dt>画布首批</dt>
              <dd>
                <Order ids={c.preview_source_run_ids} />
              </dd>
              <dt>队列首批</dt>
              <dd>
                <Order ids={c.queue_source_run_ids} />
              </dd>
            </>
          )}
          {view.deferred_source_run_ids.length > 0 && (
            <>
              <dt>延迟准入</dt>
              <dd>{view.deferred_source_run_ids.join("、")}</dd>
            </>
          )}
          {view.unlinked_source_run_ids.length > 0 && (
            <>
              <dt>未关联来源</dt>
              <dd>{view.unlinked_source_run_ids.join("、")}</dd>
            </>
          )}
          {groups.map((ids, i) => (
            <div className="tw-pair" key={view.batches[i].plan_id}>
              <dt>预演 #{i + 1}</dt>
              <dd>
                <Order ids={ids} />
              </dd>
            </div>
          ))}
        </dl>
      </section>
      <section aria-label="实际占位" className="dashboard-panel">
        <h2>实际占位</h2>
        {!slot ? (
          <p>当前没有活动发车位记录，不代表可以发车。</p>
        ) : slot.dispatch_receipt ? (
          <Receipt item={slot.dispatch_receipt} root={root} />
        ) : (
          <div>
            车包 {slot.train_id} · 暂无可核实的原生发车回执。
            <p>
              占位来源：
              <Order ids={slot.source_run_ids} />
            </p>
            <p>
              合包 Run：
              <Run id={slot.pack_run_id} root={root} /> · 晋级 Run：
              <Run id={slot.promotion_run_id} root={root} />
            </p>
          </div>
        )}
        {tail?.reservation && (
          <p>
            后车预留 r{tail.reservation_revision} · 合包 Run{" "}
            <Run id={tail.reservation.pack_run_id} root={root} /> · 操作 ID{" "}
            {tail.reservation.operation_id} · 不代表已晋级。预留来源：
            <Order
              ids={tail.reservation.cars.map((car) => car.source_run_id)}
            />
          </p>
        )}
      </section>
      <h2>Workflow 硬依赖 · {dag.nodes.length} 个节点</h2>
      <div className="tw-node-list">
        {dag.nodes.map((node) => (
          <Node
            key={`${node.node_id}:${node.generation}`}
            node={node}
            root={root}
          />
        ))}
      </div>
    </>
  );
}
export function Board({ profile, root, back }: Scope & { back: () => void }) {
  const q = useQuery({
    queryKey: [profile, "train", "develop", "board-v1"],
    queryFn: ({ signal }) => boardSnapshot(profile, signal),
    retry: false,
    refetchOnWindowFocus: false,
    gcTime: 0,
  });
  return (
    <div className="train-desk tw-board">
      <WorkbenchShell
        railLabel="只读看板"
        contextLabel="历史核对"
        rail={
          <>
            <h1>只读看板 · {profile} / develop</h1>
            <div className="tw-modes">
              <button
                type="button"
                disabled={q.isFetching}
                onClick={() => {
                  void q.refetch();
                }}
              >
                刷新看板
              </button>
              <button type="button" onClick={back}>
                返回列车
              </button>
            </div>
          </>
        }
        context={<History profile={profile} root={root} />}
      >
        {q.isFetching ? (
          <p role="status">正在核对画布与组装版本…</p>
        ) : q.isError || !q.data ? (
          <p role="alert">
            {q.error instanceof DashboardReadError
              ? `只读看板不可用（HTTP ${q.error.status}），可返回查看一期队列。`
              : "快照版本或凭据不一致，已隐藏结果，请刷新看板。"}
          </p>
        ) : (
          <Snapshot data={q.data} root={root} />
        )}
      </WorkbenchShell>
    </div>
  );
}
