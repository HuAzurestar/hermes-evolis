import { SourceLink } from "./SourceLink.js";
import type { Entry, Car } from "../../api/fleet.js";
import { DispatchReceipt } from "./Dispatch.js";

import type { Snapshot } from "./types.js";

export { SchedulingHistory } from "./SchedulingHistory.js";
type FleetProps = {
  train: Entry;
  profile?: string;
};
function memberName(node: Car) {
  return (
    [node.number, node.title].filter(Boolean).join(" · ") ||
    node.fixed_tag ||
    "待绑定 Run"
  );
}

export function AssemblyReceipts({ train }: FleetProps) {
  const names = new Map(
    train.nodes.map((node) => [node.run_id, memberName(node)]),
  );
  const receipt =
    train.legacy && train.dispatch_receipt?.target === train.target
      ? train.dispatch_receipt
      : null;
  const covered = new Set(
    receipt?.status === "completed" ? receipt.source_run_ids : [],
  );
  const landed = train.nodes.filter(
    (node) =>
      node.status === "landed" && node.landing_sha && !covered.has(node.run_id),
  );
  return (
    <section aria-label="组装回执" className="[overflow-wrap:anywhere]">
      {receipt && (
        <DispatchReceipt
          receipt={receipt}
          name={(id) => names.get(id) ?? "待绑定 Run"}
        />
      )}
      {landed.map((node) => (
        <div className="my-3" key={node.run_id}>
          <b>落地回执 · {memberName(node)}</b>
          <p>合入 {node.landing_sha}</p>
          <p>
            来源 Run {node.run_id}
            {node.fixed_tag && " · " + node.fixed_tag}
          </p>
          {node.promotion_run_id && <p>晋级 Run {node.promotion_run_id}</p>}
        </div>
      ))}
      {!receipt && !train.nodes.some((n) => n.status === "landed") && (
        <p>暂无发车或落地回执</p>
      )}
    </section>
  );
}

function FleetAssembly({ train, profile }: FleetProps) {
  const byId = new Map(train.nodes.map((n) => [n.run_id, n]));
  const planned = new Set(train.batches.flat());
  return (
    <section className="v10-summary [overflow-wrap:anywhere]">
      <h3>当前组装方案</h3>
      <p>
        {train.legacy
          ? "旧默认列车仅供查看。新建列车后可编辑组装。"
          : "运行中的列车仅供查看。暂停发车并等待在途批次结束后可编辑组装。"}
      </p>
      {train.associations?.map((a) => (
        <p key={a.key}>
          仅关联 · {a.number} {a.title} <SourceLink item={a} />
        </p>
      ))}
      <p>
        {profile && profile + " · "}
        {train.target ?? "未设置目标"} · {train.nodes.length} 项
      </p>
      {train.batches.map((ids, i) => (
        <p key={ids.join(":")}>
          计划{ids.length > 1 ? "合包" : "单发"} #{i + 1} ·{" "}
          {ids
            .map((id) => {
              const node = byId.get(id);
              return node ? memberName(node) : "待绑定 Run";
            })
            .join(" + ")}
        </p>
      ))}
      {train.nodes
        .filter(
          (n) =>
            !planned.has(n.run_id) &&
            n.status !== "landed" &&
            n.status !== "replaced" &&
            n.status !== "ejected",
        )
        .map((n) => (
          <p key={n.run_id}>
            {memberName(n)} ·{" "}
            {n.effective_no_pack || n.no_pack ? "单发" : "等待调度"}
          </p>
        ))}
      {train.reservation && <p>发车位已预留</p>}
      {train.nodes.some(
        (n) =>
          n.status === "landed" && !n.landing_sha && !train.dispatch_receipt,
      ) && <p>部分工作项已标记落地，缺少合入提交。</p>}
      <AssemblyReceipts train={train} />
    </section>
  );
}

// Older queue snapshots carry only the plan, never evidence of a dispatch.
export function Assembly(
  props:
    | FleetProps
    | (Snapshot & { selected?: string; select?: (id: string) => void }),
) {
  if ("train" in props) return <FleetAssembly {...props} />;
  const batches = props.plan?.assembly.batches;
  if (!batches?.length) return <p>暂无计划批次</p>;
  return (
    <ol>
      {batches.map((batch, i) => (
        <li
          key={batch.cars.map((car) => car.run_id).join(":")}
          className="train-batch"
        >
          <h3>
            计划批次 {i + 1} ·{" "}
            {batch.cars.length === 1
              ? "单发"
              : batch.can_prepack
                ? "可合包"
                : "Prepack blocked"}
          </h3>
          {batch.cars.map((car) => (
            <p key={car.run_id}>
              {car.fixed_tag} · {car.head_sha}
            </p>
          ))}
          {batch.waiting_for_landing.length > 0 && (
            <p>Awaiting landing · {batch.waiting_for_landing.join("、")}</p>
          )}
        </li>
      ))}
    </ol>
  );
}
