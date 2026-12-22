import { read } from "../../api/request.js";
import type {
  getTrainDag,
  getTrainAssembly,
  getTrainAssemblyTail,
  getTrainSelection,
  NativeDispatchReceipt,
  FirstBatchComparison,
  DispatchSlot,
  AssemblyCar,
} from "./board-wire.js";

export const isId = (s: unknown): s is string =>
  typeof s === "string" && /^[0-9a-f]{32}$/.test(s);
const digest = (s: unknown) =>
  typeof s === "string" && /^[0-9a-f]{64}$/.test(s);
const sha = (s: unknown) => typeof s === "string" && /^[0-9a-f]{40}$/.test(s);
const count = (n: number) => Number.isSafeInteger(n) && n >= 0;
const ids = (list: string[]) =>
  Array.isArray(list) && list.every(isId) && new Set(list).size === list.length;
const same = (left: string[], right: string[]) =>
  left.length === right.length && left.every((id, i) => id === right[i]);
function requireData(valid: boolean) {
  if (!valid) throw new Error("Inconsistent train evidence");
}

// Verify evidence against its enclosing selection or slot, never the current preview.
function verifyReceipt(
  r: NativeDispatchReceipt,
  sources: string[],
  owner: string | null,
  base: string | null,
) {
  requireData(
    Object.is(r.target, "develop") &&
      isId(r.operation_id) &&
      isId(r.pack_run_id) &&
      r.pack_run_id === owner &&
      isId(r.pack_id) &&
      digest(r.manifest_digest) &&
      r.pack_id === r.manifest_digest.slice(0, 32) &&
      digest(r.selection_digest) &&
      sha(r.base_sha) &&
      r.base_sha === base &&
      sha(r.head_sha) &&
      sha(r.tree_sha) &&
      count(r.queue_revision) &&
      typeof r.version === "string" &&
      !!r.version &&
      ids(r.source_run_ids) &&
      sources.length >= 2 &&
      sources.length <= 16 &&
      same(sources, r.source_run_ids) &&
      (r.promotion_run_id === null || isId(r.promotion_run_id)),
  );
  const ownerBound = isId(r.promotion_run_id);
  const clean =
    r.merge_sha === null &&
    r.smoke_status === null &&
    r.rollback_merge_sha === null;
  switch (r.status) {
    case "reserved":
      requireData(
        clean && !ownerBound && r.reason === "awaiting_promotion_binding",
      );
      return;
    case "promotion_bound":
      requireData(
        clean && ownerBound && r.reason === "awaiting_promotion_outcome",
      );
      return;
    case "released":
      requireData(clean && r.reason === null);
      return;
    case "completed":
      requireData(
        ownerBound &&
          sha(r.merge_sha) &&
          r.smoke_status === "passed" &&
          r.reason === null &&
          r.rollback_merge_sha === null,
      );
      return;
    case "post_smoke_failed":
      requireData(
        ownerBound &&
          sha(r.merge_sha) &&
          r.smoke_status === "failed" &&
          r.reason === "post_smoke_failed" &&
          r.rollback_merge_sha === null,
      );
      return;
    case "rollback_reconciled":
      requireData(
        ownerBound &&
          sha(r.merge_sha) &&
          r.smoke_status === "failed" &&
          sha(r.rollback_merge_sha) &&
          r.reason === null,
      );
      return;
    default:
      throw new Error("Unknown receipt");
  }
}
function verifySlot(slot: DispatchSlot | null) {
  if (slot === null) return;
  requireData(
    isId(slot.train_id) &&
      ids(slot.source_run_ids) &&
      (slot.promotion_run_id === null || isId(slot.promotion_run_id)) &&
      (slot.pack_run_id === null || isId(slot.pack_run_id)),
  );
  const r = slot.dispatch_receipt;
  if (r === null) return;
  verifyReceipt(r, slot.source_run_ids, slot.pack_run_id, slot.base_sha);
  requireData(
    r.pack_id === slot.train_id &&
      r.manifest_digest === slot.manifest_digest &&
      r.promotion_run_id === slot.promotion_run_id &&
      (slot.phase === "post_smoke_failed"
        ? r.status === "post_smoke_failed"
        : slot.phase === "pending_promotion" &&
          (r.status === "reserved" || r.status === "promotion_bound")),
  );
}
function sources(cars: AssemblyCar[]) {
  const keys = cars.map((c) => c.source_run_id);
  requireData(
    ids(keys) &&
      cars.every(
        (c) =>
          isId(c.node_id) &&
          count(c.generation) &&
          c.generation > 0 &&
          sha(c.head_sha) &&
          typeof c.fixed_tag === "string",
      ),
  );
  return keys;
}
export async function history(
  profile: string,
  id: string,
  signal?: AbortSignal,
) {
  requireData(isId(id));
  const s = await read<getTrainSelection>(
    profile,
    `/train/assembly/${id}`,
    undefined,
    signal,
  );
  requireData(
    Object.is(s.target, "develop") &&
      Object.is(s.schema_id, "train.selection.v1") &&
      Object.is(s.dispatchable, false) &&
      s.operation_id === id &&
      isId(s.pack_run_id) &&
      digest(s.plan_id) &&
      sha(s.base_sha) &&
      typeof s.stale === "boolean" &&
      count(s.selection_revision) &&
      count(s.current_revision) &&
      (s.stale || s.selection_revision === s.current_revision),
  );
  const keys = sources(s.cars);
  requireData(keys.length >= 2 && keys.length <= 16 && count(s.queue_revision));
  if (s.dispatch_receipt !== null) {
    requireData(s.dispatch_receipt.operation_id === id);
    verifyReceipt(s.dispatch_receipt, keys, s.pack_run_id, s.base_sha);
  }
  return s;
}

// Diagnostic text is selected by server codes, not a client-side scheduling policy.
export const guidance = {
  unlinked_source: ["review_bindings", "来源未关联", "核对节点绑定"],
  waiting_for_landing: [
    "wait_for_landing",
    "等待前驱落地",
    "检查下方未落地前驱",
  ],
  ineligible_source: ["review_dependencies", "来源暂不符合条件", "核对硬依赖"],
  missing_batch: ["review_dependencies", "一侧没有首批", "核对硬依赖"],
  different_order: ["review_priorities", "顺序不同", "检查优先级"],
  different_no_pack: ["review_no_pack", "单发约束不同", "检查禁止合包策略"],
  different_members: ["review_batch_rules", "成员不同", "检查分批规则"],
  paused: ["inspect_pause", "列车暂停", "查看暂停原因"],
  tail_reserved: ["inspect_tail", "后车已预留", "核对后车预留，不以预演覆盖"],
  unverified_front: ["refresh_front", "前车尚未核实", "刷新并核对前车"],
} as const satisfies Record<
  NonNullable<FirstBatchComparison["reason"]>,
  readonly [FirstBatchComparison["suggested_action"], string, string]
>;
export function diagnostic(
  c: FirstBatchComparison | undefined,
  first: string[],
) {
  if (!c) return null;
  const {
    preview_source_run_ids: p,
    queue_source_run_ids: q,
    reason,
    suggested_action: action,
    status,
  } = c;
  requireData(ids(p) && same(first, p) && (q === null || ids(q)));
  if (status === "aligned" || status === "empty") {
    requireData(
      reason === null &&
        action === null &&
        q !== null &&
        same(p, q) &&
        (status === "empty") === (p.length === 0),
    );
  } else {
    requireData(
      reason !== null &&
        Object.hasOwn(guidance, reason) &&
        guidance[reason][0] === action &&
        (status === "unavailable"
          ? q === null &&
            ["paused", "tail_reserved", "unverified_front"].includes(reason)
          : Object.is(status, "conflict") &&
            q !== null &&
            !same(p, q) &&
            !["paused", "tail_reserved", "unverified_front"].includes(reason)),
    );
  }
  return c;
}
function matches(d: getTrainDag, x: getTrainAssembly | getTrainAssemblyTail) {
  return (
    Object.is(x.target, "develop") &&
    x.revision === d.revision &&
    x.queue_revision === d.queue_revision &&
    x.target_epoch === d.target_epoch &&
    x.paused === d.paused
  );
}
export async function boardSnapshot(profile: string, signal: AbortSignal) {
  const [dag, view] = await Promise.all([
    read<getTrainDag>(profile, "/train/dag", undefined, signal),
    read<getTrainAssembly>(
      profile,
      "/train/assembly",
      { target: "develop" },
      signal,
    ),
  ]);
  requireData(
    Object.is(dag.schema_id, "train.dag.v1") &&
      Object.is(dag.target, "develop") &&
      count(dag.revision) &&
      count(dag.queue_revision) &&
      count(dag.target_epoch) &&
      typeof dag.paused === "boolean" &&
      Object.is(view.schema_id, "train.assembly.v1") &&
      Object.is(view.preview_only, true) &&
      matches(dag, view),
  );
  const nodes = new Map(dag.nodes.map((n) => [n.node_id, n]));
  requireData(
    nodes.size === dag.nodes.length &&
      dag.nodes.every(
        (n) =>
          isId(n.node_id) &&
          count(n.generation) &&
          Number.isInteger(n.priority) &&
          typeof n.eligibility.eligible === "boolean" &&
          Array.isArray(n.eligibility.actions) &&
          n.eligibility.actions.every((a) =>
            ["bind", "remove", "set_policy", "set_deps"].includes(a),
          ) &&
          n.generation > 0 &&
          typeof n.issue_id === "string" &&
          digest(n.definition_digest) &&
          (n.eligibility.reason === null ||
            [
              "waiting_for_landing",
              "awaiting_pin",
              "already_bound",
              "paused",
              "landed",
              "unavailable",
            ].includes(n.eligibility.reason)) &&
          typeof n.project_id === "string" &&
          ["evolis-development", "evolis-release-promote"].includes(
            n.workflow_id,
          ) &&
          [
            "declared",
            "bound",
            "ready",
            "reserved",
            "landed",
            "unavailable",
          ].includes(n.lifecycle) &&
          (n.run_id === null || isId(n.run_id)) &&
          (n.source_run_id === null || isId(n.source_run_id)) &&
          typeof n.no_pack === "boolean" &&
          ids(n.after) &&
          n.after.every((k) => nodes.has(k)) &&
          ids(n.eligibility.blocked_by) &&
          n.eligibility.blocked_by.every((k) => n.after.includes(k)) &&
          (n.lifecycle === "landed"
            ? n.workflow_id === "evolis-development"
              ? typeof n.landing_receipt === "string" && !!n.landing_receipt
              : sha(n.landing_receipt)
            : n.landing_receipt === null),
      ),
  );
  const hardEdges = dag.nodes.flatMap((n) =>
    n.after.map((k) => `${k}:${n.node_id}`),
  );
  const edges = new Set(
    dag.edges.map((e) => `${e.predecessor}:${e.successor}`),
  );
  requireData(
    edges.size === dag.edges.length &&
      hardEdges.length === edges.size &&
      hardEdges.every((key) => edges.has(key)),
  );
  requireData(
    ids(view.deferred_source_run_ids) &&
      ids(view.unlinked_source_run_ids) &&
      (view.previous_tail_operation_id == null ||
        isId(view.previous_tail_operation_id)),
  );
  verifySlot(view.dispatch_slot);
  const groups = view.batches.map((batch) => {
    const ordered = sources(batch.members);
    requireData(
      Object.is(batch.dispatchable, false) &&
        ordered.length > 0 &&
        ordered.length <= 16 &&
        Array.isArray(batch.blocked_by) &&
        batch.blocked_by.every((x) =>
          ["native_workflow_required", "slot_busy", "paused"].includes(x),
        ) &&
        (batch.split_reason === null ||
          typeof batch.split_reason === "string") &&
        same(ordered, sources(batch.cars)) &&
        digest(batch.plan_id) &&
        batch.members.every((m, index) => {
          const car = batch.cars[index];
          const n = nodes.get(m.node_id);
          return (
            car.node_id === m.node_id &&
            car.generation === m.generation &&
            car.head_sha === m.head_sha &&
            car.fixed_tag === m.fixed_tag &&
            car.no_pack === m.no_pack &&
            n?.generation === m.generation &&
            n.source_run_id === m.source_run_id &&
            n.project_id === m.project_id &&
            n.issue_id === m.issue_id &&
            n.workflow_id === m.workflow_id &&
            n.definition_digest === m.definition_digest
          );
        }),
    );
    return ordered;
  });
  const comparison = diagnostic(view.first_batch_comparison, groups[0] ?? []);
  let tail = null;
  if (comparison?.reason === "tail_reserved") {
    const t = await read<getTrainAssemblyTail>(
      profile,
      "/train/assembly-tail",
      { target: "develop" },
      signal,
    );
    requireData(
      Object.is(t.schema_id, "train.assembly-tail.v1") &&
        matches(dag, t) &&
        count(t.reservation_revision) &&
        Object.is(t.dispatchable, false) &&
        !!t.reservation &&
        isId(t.reservation.operation_id) &&
        isId(t.reservation.pack_run_id) &&
        digest(t.reservation.plan_id) &&
        sha(t.reservation.base_sha) &&
        count(t.reservation.selection_revision) &&
        sources(t.reservation.cars).length >= 2 &&
        t.reservation.cars.length <= 16,
    );
    verifySlot(t.dispatch_slot);
    const current = view.dispatch_slot;
    const observed = t.dispatch_slot;
    requireData(
      current?.train_id === observed?.train_id &&
        current?.phase === observed?.phase &&
        current?.pack_run_id === observed?.pack_run_id &&
        current?.promotion_run_id === observed?.promotion_run_id &&
        current?.manifest_digest === observed?.manifest_digest &&
        same(current?.source_run_ids ?? [], observed?.source_run_ids ?? []) &&
        current?.dispatch_receipt?.operation_id ===
          observed?.dispatch_receipt?.operation_id,
    );
    tail = t;
  }
  return { dag, view, comparison, tail, groups };
}
