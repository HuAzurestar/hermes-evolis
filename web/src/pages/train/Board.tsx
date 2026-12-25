import "./flow.css";
import { useState } from "react";
import { useQuery, useMutation } from "@tanstack/react-query";
import { WorkbenchShell } from "../../WorkbenchShell.js";
import { DashboardReadError } from "../../api/request.js";
import { guidance, history, isId } from "./board-read.js";
import type { BoardNode, NativeDispatchReceipt } from "./board-wire.js";

import { dashboardMeta } from "../../route.js";
import { load, post, verify, type Live, type Order } from "./commands.js";
import { WorkflowMap, life } from "./WorkflowMap.js";
import { Intent } from "./Intent.js";
import { Dispatch } from "./Dispatch.js";
type Scope = { profile: string; root: string };
const phases = {
  reserved: "已预留 · 等待绑定晋级",
  promotion_bound: "已绑定晋级 · 等待结果",
  completed: "已落地 · 冒烟通过",
  released: "预留已释放 · 未核实落地",
  post_smoke_failed: "合并后冒烟失败 · 需要恢复",
  rollback_reconciled: "失败已回滚 · 非成功落地",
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
function Snapshot({ data, root }: { data: Live; root: string }) {
  const { view, comparison: c, tail, groups } = data;
  const slot = view.dispatch_slot;
  const hint = c?.reason ? guidance[c.reason] : null;
  return (
    <>
      <div className="tw-scope">
        <b>
          画布 r{view.revision} · 队列 r{view.queue_revision} · 槽位代次{" "}
          {view.target_epoch}
        </b>
        <span>
          {view.paused
            ? `已暂停 · ${data.plan?.pause_reason ?? "原因待核对"}`
            : "未暂停"}
        </span>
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
            车包 {slot.train_id} · {slot.phase} · 暂无可核实的原生发车回执。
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
    </>
  );
}
const failures: Record<string, string> = {
  source: "来源不匹配或已被绑定，核对项目、工单、工作流与入队状态。",
  plan: "尚不可发车，核对前驱、首批顺序和单发约束。",
  prepare: "来源或工作流已变，请重新核对并预合包。",
  denied: "操作员权限不可用。",
  invalid: "检查参数、重复节点或循环依赖。",
  native: "多车必须使用原生 Pack 流程。",
  conflict: "状态冲突：检查最新版本、来源绑定和前驱。",
};
export function Board({
  profile,
  root,
  back,
  readOnly,
}: Scope & { back: () => void; readOnly: boolean }) {
  const csrf = dashboardMeta("csrf");
  const [selected, select] = useState("");
  const [pending, set] = useState<{
    title: string;
    order: Order;
    data: Live;
  }>();
  const q = useQuery({
    queryKey: [profile, "train", "develop", "board-v1"],
    queryFn: ({ signal }) => load(profile, signal),
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    gcTime: 0,
  });
  const change = useMutation({
    retry: false,
    networkMode: "always",
    mutationFn: async (order: Order) => {
      let receipt: unknown;
      let latest: Live | undefined;
      try {
        receipt = await post(profile, csrf, order);
      } finally {
        await q.refetch({ throwOnError: true }).then((result) => {
          latest = result.data;
        });
      }
      if (!latest) throw new Error("unverified");
      return verify(profile, order, receipt, latest);
    },
  });
  const busy = q.isFetching || change.isPending;
  const data = !q.isError ? q.data : undefined;
  const node =
    data?.dag.nodes.find((n) => n.node_id === selected) ?? data?.dag.nodes[0];
  const review =
    data?.plan &&
    !readOnly &&
    csrf &&
    !busy &&
    change.error?.message !== "denied"
      ? (title: string, order: Order) => {
          set({ title, order, data });
        }
      : undefined;
  const visible = pending && pending.data === data && review;
  return (
    <div className="train-desk tw-board">
      <WorkbenchShell
        railLabel="Workflow DAG"
        contextLabel="编排与历史"
        rail={
          <>
            <h1>Workflow DAG · {profile} / develop</h1>
            <div className="tw-modes">
              <button
                type="button"
                disabled={busy}
                onClick={() => {
                  set(undefined);
                  if (change.error?.message !== "denied") change.reset();
                  void q.refetch();
                }}
              >
                刷新看板
              </button>
              <button type="button" disabled={busy} onClick={back}>
                返回列车
              </button>
            </div>
          </>
        }
        context={
          <>
            {node && <Node node={node} root={root} />}
            {review && data && !visible && (
              <Intent
                key={`${node?.node_id}:${data.dag.revision}`}
                node={node}
                data={data}
                review={review}
              />
            )}
            <History profile={profile} root={root} />
          </>
        }
      >
        {change.isPending && <p role="status">正在核对操作…</p>}
        {change.data && (
          <p role="status" className="tw-start">
            {change.data}
          </p>
        )}
        {change.error && (
          <p role="alert">
            {failures[change.error.message] ??
              "结果未核实，请按原记录核对，勿重复提交。"}
          </p>
        )}
        {visible && (
          <section
            className="train-confirm"
            role="alertdialog"
            aria-label="确认列车操作"
          >
            <h2>{pending.title}</h2>
            <p>{profile} / develop</p>
            <code>{JSON.stringify(pending.order)}</code>
            <div className="tw-modes">
              <button
                type="button"
                onClick={() => {
                  set(undefined);
                  change.mutate(pending.order);
                }}
              >
                确认提交
              </button>
              <button
                type="button"
                onClick={() => {
                  set(undefined);
                }}
              >
                取消
              </button>
            </div>
          </section>
        )}
        {q.isFetching ? (
          <p role="status">正在核对画布与组装版本…</p>
        ) : !data ? (
          <p role="alert">
            {q.error instanceof DashboardReadError
              ? `看板不可用（HTTP ${q.error.status}），可返回查看队列。`
              : "快照版本或凭据不一致，已隐藏结果，请刷新看板。"}
          </p>
        ) : (
          <>
            <WorkflowMap
              data={data}
              node={node}
              choose={(id) => {
                set(undefined);
                select(id);
              }}
            />
            <Snapshot data={data} root={root} />
            {!visible && (
              <Dispatch key={data.view.revision} data={data} review={review} />
            )}
          </>
        )}
      </WorkbenchShell>
    </div>
  );
}
