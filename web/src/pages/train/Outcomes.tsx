import { InteractionForm } from "../InteractionForm.js";
import { dashboardMeta } from "../../route.js";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { getRun } from "../../api/client.js";
import { runId, type Entry, type Car } from "../../api/fleet.js";
import type { components } from "../../api.js";
import { runIdentity } from "../RunHeading.js";
import { useRunWorkset, worksetRows } from "../RunWorkset.js";
import { readTrainRuns } from "./client.js";
import { receiptFor } from "./layout.js";
import "./train.css";
import { life } from "./projection.js";
import type { Graph, Node } from "./types.js";

// Deliberately accepts no plan: membership, order and pins are not receipts.
export function Outcomes({
  graph,
  selected,
  root,
  select,
}: {
  graph?: Graph | null;
  selected?: Node;
  root: string;
  select: (id: string) => void;
}) {
  if (!graph) return <p>等待同一版本的列车数据，暂不展示执行结果。</p>;
  if (!selected) return <p>当前列车没有可核对的节点。</p>;
  const source = graph.nodes.find((n) => n.run_id === selected.run_id);
  if (!source) return <p>节点信息不完整，请刷新后核对。</p>;
  const [status, tone] = life[selected.lifecycle];
  return (
    <section className="dashboard-panel tw-outcomes" aria-label="执行核对">
      <div className="tw-toolbar">
        <h2>执行核对</h2>
        <span className="tw-muted">
          队列快照 · {graph.target} · r{graph.revision}
        </span>
      </div>
      <label>
        核对节点
        <select
          value={selected.run_id}
          onChange={(e) => {
            select(e.target.value);
          }}
        >
          {graph.dag.nodes.map((n) => (
            <option key={n.run_id} value={n.run_id}>
              {n.run_id} · {life[n.lifecycle][0]}
            </option>
          ))}
        </select>
      </label>
      <dl className="train-fields">
        <dt>来源 Run</dt>
        <dd>
          {selected.source_run_id && runId.test(selected.source_run_id) ? (
            <a href={`${root}/runs/${selected.source_run_id}`}>
              {selected.source_run_id}
            </a>
          ) : (
            "尚未绑定"
          )}
        </dd>
        <dt>热测标签</dt>
        <dd>{source.fixed_tag || "未提供"}</dd>
        <dt>热测提交</dt>
        <dd>
          <code>{source.head_sha ?? "未提供"}</code>
        </dd>
      </dl>
      <div className="tw-receipts">
        <div>
          <h3>实际合包</h3>
          <b>无法核实</b>
          <p>一期队列未提供车包 ID、实际成员和合包结果。分批预演仅供参考。</p>
        </div>
        <div>
          <h3>实际晋级</h3>
          <b>无法核实</b>
          <p>一期队列未提供晋级 Run、PR 和发车顺序。来源 Run 不是晋级凭据。</p>
        </div>
        <div>
          <h3>节点落地</h3>
          <b data-tone={tone}>队列状态 · {status}</b>
          <p>
            {selected.lifecycle === "landed"
              ? "服务端已标记落地。"
              : "队列未标记落地。"}
            缺少落地提交、目标标签、冒烟和回滚回执。
          </p>
        </div>
      </div>
      <p className="tw-muted">
        热测标签和提交只标识来源，不代表目标版本。缺少回执不代表未执行。
      </p>
    </section>
  );
}

export type FleetRun = components["schemas"]["RunSummary"];

export function useFleetRuns(profile: string, train: Entry) {
  const rows = useRunWorkset(profile, "", true);
  const runs = new Map(
    worksetRows(rows.isError ? undefined : rows.data?.pages)
      .filter((r) => runId.test(r.run_id))
      .map((r) => [r.run_id, r]),
  );
  const receipt = train.dispatch_receipt;
  const sources = new Set(receipt?.source_run_ids);
  const bound =
    receipt &&
    train.legacy &&
    receipt.target === train.target &&
    train.nodes.some((n) => sources.has(n.run_id))
      ? receipt
      : null;
  const missing = [
    ...new Set([
      bound?.promotion_run_id,
      bound?.pack_run_id,
      ...train.nodes
        .filter((n) => n.automatic_stage && n.status !== "landed")
        .flatMap((n) => [n.pack_run_id, n.promotion_run_id]),
    ]),
  ].filter((id): id is string => !!id && runId.test(id) && !runs.has(id));
  const extra = useQuery({
    queryKey: [
      profile,
      "train",
      train.train_id,
      "dispatchRuns",
      train.revision,
      missing,
    ],
    queryFn: ({ signal }) => readTrainRuns(profile, missing, signal),
    enabled: !rows.isPending && missing.length > 0,
    staleTime: 5000,
    retry: false,
  });
  for (const row of extra.data ?? []) runs.set(row.run_id, row);
  return runs;
}

export function prLabel(run?: FleetRun) {
  if (!run) return "";
  const { pr, prHref } = runIdentity(run);
  return prHref && pr ? `PR #${pr}` : "";
}

export function runProgress(
  run?: FleetRun,
): [string, "warn" | "plan" | "idle"] | undefined {
  if (!run) return;
  switch (run.control_state) {
    case "failed":
      return ["执行失败", "warn"];
    case "cancelled":
      return ["已取消", "warn"];
    case "completed":
      return ["执行完成 · 待核对", "idle"];
  }
  if (run.answerable)
    return [
      run.interaction_kind === "approval" ? "等待审批" : "等待答复",
      "warn",
    ];
  if (run.control_state === "paused") return ["已暂停", "warn"];
  if (run.activity === "pending_wake") return ["等待唤醒", "idle"];
  if (run.activity === "stalled" || run.execution_state === "needs_human")
    return ["等待处理", "warn"];
  if (run.activity === "active") return [run.current_task || "运行中", "plan"];
}

type Scope = { profile: string; root: string; train: Entry };

function RunOutcome({
  profile,
  root,
  train,
  id,
  label,
  summary,
}: Scope & { id: string; label: string; summary?: FleetRun }) {
  const query = useQuery({
    queryKey: [profile, "run", id, "latest"],
    queryFn: () => getRun(profile, id),
    enabled: !summary || summary.answerable,
    retry: false,
    staleTime: 0,
  });
  const current =
    query.isSuccess &&
    !query.isFetching &&
    query.data.run_id === id &&
    (!summary ||
      (query.data.workflow_id === summary.workflow_id &&
        query.data.revision >= summary.revision))
      ? query.data
      : undefined;
  const run = current ?? summary;
  const client = useQueryClient();
  const csrf = dashboardMeta("csrf");
  const offer = current?.pending_interaction;
  const valid =
    offer?.kind !== "approval" ||
    offer.expires_at === null ||
    Number.isFinite(Date.parse(offer.expires_at));
  if (!/^\/(?:[A-Za-z0-9_-]+\/)*p\/[a-z0-9_-]+(?:\/next)?$/.test(root))
    return null;
  const href = `${root}/runs?${new URLSearchParams({ selected: id, train: train.train_id }).toString()}`;
  const pr = run && runIdentity(run).prHref;
  const progress =
    run?.control_state === "completed" ? undefined : runProgress(run);
  if (!pr && !progress && !offer && label === "热测") return null;
  return (
    <div className="tw-run-result">
      <div>
        <b>{label}</b>
        {progress && <span className={progress[1]}>{progress[0]}</span>}
        {pr && (
          <a href={pr} target="_blank" rel="noopener noreferrer">
            {prLabel(run)} ↗
          </a>
        )}
      </div>
      {offer && <small>{offer.reason}</small>}
      {offer?.kind === "approval" && offer.expires_at && (
        <small>审批截止 {offer.expires_at}</small>
      )}
      {offer && valid && current.answerable && csrf && (
        <InteractionForm
          key={`${id}:${offer.interaction_id}:${current.revision}`}
          profile={profile}
          runId={id}
          revision={current.revision}
          interaction={offer}
          csrf={csrf}
          onReceipt={() =>
            void client.invalidateQueries({ queryKey: [profile] })
          }
        />
      )}
      {(label !== "热测" || progress?.[1] === "warn" || offer) && (
        <a href={href}>
          {offer?.kind === "approval" ||
          (run?.interaction_kind === "approval" && run.answerable)
            ? "在 Run 中核对审批 →"
            : offer?.kind === "input"
              ? "在 Run 中答复 →"
              : `查看${label}执行记录 →`}
        </a>
      )}
    </div>
  );
}

export function FleetOutcomes({
  train,
  selected,
  profile,
  root,
  pick,
  name,
}: Scope & {
  selected: Car;
  pick: (n: Car) => void;
  name: (id: string) => string;
}) {
  const runs = useFleetRuns(profile, train);
  const byId = new Map(train.nodes.map((n) => [n.run_id, n]));
  const node = byId.get(selected.run_id);
  if (!node) return null;
  const receipt = receiptFor(train, node.run_id);
  const stages = [
    ["热测", node.placeholder ? null : node.run_id],
    ["合包", receipt?.pack_run_id ?? node.pack_run_id],
    ["晋级", receipt ? receipt.promotion_run_id : node.promotion_run_id],
  ] as const;
  return (
    <section className="tw-resolution" aria-label="执行与阻塞">
      {node.automatic_stage === "unconfirmed" && (
        <p className="warn">未确认提交结果，请核对原会话与 Run，勿重复发车。</p>
      )}
      {node.blocked_by.length > 0 && (
        <div className="tw-blockers">
          <b className="warn">等待前置落地</b>
          {node.blocked_by.map((id) => {
            const parent = byId.get(id);
            return parent ? (
              <button
                key={id}
                type="button"
                onClick={() => {
                  pick(parent);
                }}
              >
                定位 {name(id)} →
              </button>
            ) : (
              <small key={id}>{name(id)} · 当前列车中不可用</small>
            );
          })}
        </div>
      )}
      {node.blocked_reason === "awaiting_delivery" && (
        <p className="warn">等待开发 Run 交付热测产物。</p>
      )}
      {node.blocked_reason === "target_required" && (
        <p className="warn">请在组装列车中补全目标分支。</p>
      )}
      {node.blocked_reason === "target_busy" && !receipt && (
        <p className="warn">目标分支正在发车，请等待占用释放。</p>
      )}
      {node.blocked_reason === "paused" && (
        <p className="warn">列车已暂停。核对队列后可恢复发车。</p>
      )}
      {(node.placeholder || !runId.test(node.run_id)) &&
        node.status === "pending" && (
          <p className="warn">
            {node.source?.kind === "github_issue"
              ? "GitHub 工单仅作占位，不会自动启动，也不支持直接绑定。"
              : "此占位项不会自动启动。请在组装列车中选择同一工单的可绑定热测 Run，再选择「绑定占位」。"}
          </p>
        )}
      {receipt?.status === "post_smoke_failed" && (
        <p className="warn">
          合入后冒烟失败，请在晋级 Run 中核对恢复或回滚记录。
        </p>
      )}
      {receipt?.status === "rollback_reconciled" && (
        <p className="warn">已回滚，需重新验证后再发车。</p>
      )}
      {stages.map(([label, id]) =>
        id && runId.test(id) ? (
          <RunOutcome
            key={label + id}
            profile={profile}
            root={root}
            train={train}
            label={label}
            id={id}
            summary={runs.get(id)}
          />
        ) : null,
      )}
    </section>
  );
}
