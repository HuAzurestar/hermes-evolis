import type { components } from "../../api.js";
import { read } from "../../api/request.js";
import { boardSnapshot, history, isId } from "./board-read.js";
import type { TrainOperation } from "./board-wire.js";
import { snapshot, coherent } from "./client.js";
type Schema = components["schemas"];
import type { Order, EditBoard } from "../../api/trainCommands.js";
export { post, type Order } from "../../api/trainCommands.js";
export type Live = Awaited<ReturnType<typeof load>>;
export async function load(profile: string, signal: AbortSignal) {
  const [board, queue] = await Promise.all([
    boardSnapshot(profile, signal),
    snapshot(profile, signal),
  ]);
  const aligned =
    !!board.comparison &&
    Object.hasOwn(board.view, "previous_tail_operation_id") &&
    coherent(queue) &&
    board.view.queue_revision === queue.graph?.revision &&
    board.view.paused === queue.graph.paused;
  return { ...board, plan: aligned ? queue.plan : null };
}
const equal = (a: unknown, b: unknown) =>
  JSON.stringify(a) === JSON.stringify(b);
function requireMatch(ok: unknown): asserts ok {
  if (!ok) throw new Error("unverified");
}
export async function verifyEdit(
  profile: string,
  o: EditBoard,
  r: TrainOperation,
  data: Live,
) {
  const { dag, view } = data;
  requireMatch(
    isId(r.operation_id) &&
      Object.is(r.status, "succeeded") &&
      r.action === o.action &&
      r.committed_revision ===
        o.expected_revision + (o.action === "select_first" ? 2 : 1) &&
      dag.revision === r.committed_revision,
  );
  const saved = await read<TrainOperation>(
    profile,
    `/train/operations/${r.operation_id}`,
  );
  requireMatch(
    saved.operation_id === r.operation_id &&
      saved.action === r.action &&
      saved.resource_ref === r.resource_ref &&
      saved.committed_revision === r.committed_revision &&
      Object.is(saved.status, r.status),
  );
  if (o.action === "preview") {
    requireMatch(r.resource_ref === o.plan_id);
    const batch = data.groups.find((_, i) =>
      equal(
        data.view.batches[i].members.map(({ node_id, generation }) => ({
          node_id,
          generation,
        })),
        o.ordered_nodes,
      ),
    );
    requireMatch(batch);
    return `已记录预演 · 未启动合包。画布 r${dag.revision} · 操作 ${r.operation_id} · ${batch.length > 1 ? "原生交接 " + JSON.stringify({ operation_id: r.operation_id, target: "develop", ordered_source_run_ids: batch, queue_revision: view.queue_revision }) : "单车请单独预合包"}`;
  }
  const id = o.action === "declare" ? r.resource_ref : o.node_id;
  const n = dag.nodes.find((x) => x.node_id === id);
  requireMatch(
    isId(id) &&
      r.resource_ref === (o.action === "select_first" ? o.source_run_id : id),
  );
  if (o.action === "remove") requireMatch(!n);
  else {
    requireMatch(n);
    switch (o.action) {
      case "declare":
        requireMatch(
          n.generation === 1 &&
            n.project_id === o.project_id &&
            n.issue_id === o.issue_id &&
            n.workflow_id === o.workflow_id &&
            equal(n.after, o.after) &&
            n.priority === o.priority &&
            n.no_pack === (o.workflow_id === "evolis-development" || o.no_pack),
        );
        break;
      case "bind":
        requireMatch(
          n.generation === o.generation &&
            n.source_run_id === o.run_id &&
            n.run_id === o.run_id,
        );
        break;
      case "set_deps":
        requireMatch(
          n.generation === o.generation + 1 && equal(n.after, o.after),
        );
        break;
      case "set_policy":
        requireMatch(
          n.generation === o.generation + 1 &&
            n.priority === o.priority &&
            n.no_pack === o.no_pack,
        );
        break;
      case "select_first":
        requireMatch(
          n.generation === o.generation + 1 &&
            n.no_pack &&
            n.source_run_id === o.source_run_id &&
            view.queue_revision === o.expected_queue_revision + 1 &&
            equal(data.plan?.batches[0], [o.source_run_id]),
        );
        break;
    }
  }
  return `已核对画布 r${dag.revision} · 操作 ${r.operation_id}`;
}
export async function verify(
  profile: string,
  o: Order,
  value: unknown,
  data: Live,
) {
  requireMatch(data.plan);
  if ("action" in o)
    return verifyEdit(profile, o, value as TrainOperation, data);
  const { view } = data;
  const slot = view.dispatch_slot;
  const r = value as
    | Schema["PackReceipt"]
    | Schema["DispatchReceipt"]
    | Schema["ReleaseReceipt"]
    | Schema["RollbackReceipt"];
  requireMatch(
    r.target === "develop" &&
      r.revision === view.queue_revision &&
      isId(r.pack_id),
  );
  if ("run_ids" in o) {
    requireMatch(
      "requested" in r &&
        equal(o.run_ids, r.requested) &&
        o.run_ids.length === 1,
    );
    if (r.status === "blocked" || r.status === "no_candidate")
      return `未生成候选：${r.blocked_reason ?? r.status} · 移出 ${r.ejected.join("、") || "无"}`;
    requireMatch(
      Object.is(r.status, "prepared") &&
        equal(r.accepted, o.run_ids) &&
        !r.ejected.length &&
        r.revision === o.revision &&
        r.preparation === "assembled_pending_verification" &&
        !slot &&
        r.head_sha &&
        r.base_sha &&
        r.version,
    );
    return `单车预合包回执 · 待核验，未预留 · 包 ID ${r.pack_id} · ${r.version} · ${r.base_sha} → ${r.head_sha}`;
  }
  requireMatch(o.pack_id === r.pack_id);
  if ("confirm" in o) {
    requireMatch(
      !slot && r.status === "released" && r.revision === o.revision + 1,
    );
    if ("pull_request" in o) {
      requireMatch(
        "merge_sha" in r &&
          Object.is(r.paused, true) &&
          view.paused &&
          /^[a-f0-9]{40}$/.test(r.merge_sha),
      );
      return `已核对回滚 ${r.merge_sha} · 保持暂停`;
    }
    return `已释放发车位 ${r.pack_id} · 不代表已落地`;
  }
  requireMatch(
    r.status === "pending_promotion" &&
      slot?.train_id === r.pack_id &&
      slot.phase === r.status &&
      slot.base_sha === r.base_sha &&
      equal(slot.source_run_ids, r.run_ids) &&
      !slot.promotion_run_id &&
      r.run_ids.length > 0 &&
      r.revision === o.revision,
  );
  if (r.run_ids.length > 1) {
    const native = slot.dispatch_receipt;
    requireMatch(
      native &&
        r.dispatch_receipt &&
        native.head_sha === r.head_sha &&
        native.tree_sha === r.tree_sha &&
        native.version === r.version &&
        native.status === "reserved" &&
        native.queue_revision === r.revision &&
        equal(native, r.dispatch_receipt),
    );
    const selected = await history(profile, native.operation_id);
    requireMatch(equal(selected.dispatch_receipt, native));
  }
  return `已核对发车预留 ${r.pack_id} · ${r.run_ids.join(" → ")} · 等待原生晋级绑定，不是已启动或批准`;
}
