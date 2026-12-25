import { afterEach, expect, it, vi } from "vitest";
import { boardSnapshot, diagnostic, history } from "./board-read.js";
import type {
  AssemblySelection,
  FirstBatchComparison,
  NativeDispatchReceipt,
} from "./board-wire.js";

const a = "a".repeat(32),
  b = "b".repeat(32),
  op = "c".repeat(32);
const base = "1".repeat(40),
  owner = "d".repeat(32);
const comparison: FirstBatchComparison = {
  preview_source_run_ids: [a, b],
  queue_source_run_ids: [b, a],
  status: "conflict",
  reason: "different_order",
  suggested_action: "review_priorities",
};
const receipt: NativeDispatchReceipt = {
  operation_id: op,
  target: "develop",
  source_run_ids: [a, b],
  pack_id: "e".repeat(32),
  manifest_digest: "e".repeat(64),
  selection_digest: "f".repeat(64),
  pack_run_id: owner,
  promotion_run_id: "9".repeat(32),
  queue_revision: 7,
  base_sha: base,
  head_sha: "2".repeat(40),
  tree_sha: "3".repeat(40),
  merge_sha: "4".repeat(40),
  version: "fixture",
  reason: null,
  smoke_status: "passed",
  status: "completed",
  rollback_merge_sha: null,
};
const selection: AssemblySelection = {
  schema_id: "train.selection.v1",
  operation_id: op,
  target: "develop",
  pack_run_id: owner,
  plan_id: "8".repeat(64),
  base_sha: base,
  queue_revision: 2,
  selection_revision: 3,
  current_revision: 10,
  stale: true,
  dispatchable: false,
  dispatch_receipt: receipt,
  cars: [a, b].map((source_run_id, i) => ({
    node_id: String(i).repeat(32),
    generation: 1,
    no_pack: false,
    source_run_id,
    head_sha: "5".repeat(40),
    fixed_tag: `heat-${i}`,
  })),
};
afterEach(() => {
  vi.unstubAllGlobals();
});
it("does not reclassify ordered conflicts, missing comparisons or null queue heads", () => {
  expect(diagnostic(comparison, [a, b])).toEqual(comparison);
  expect(diagnostic(undefined, [a, b])).toBeNull();
  expect(() =>
    diagnostic(
      {
        ...comparison,
        status: "aligned",
        reason: null,
        suggested_action: null,
      },
      [a, b],
    ),
  ).toThrow();
  expect(() =>
    diagnostic({ ...comparison, suggested_action: "inspect_tail" }, [a, b]),
  ).toThrow();
  const held = {
    ...comparison,
    status: "unavailable",
    queue_source_run_ids: null,
    reason: "tail_reserved",
    suggested_action: "inspect_tail",
  } as const;
  expect(diagnostic(held, [a, b])).toEqual(held);
  expect(() =>
    diagnostic({ ...held, queue_source_run_ids: [] }, [a, b]),
  ).toThrow();
});
it("performs only a scoped GET by full operation ID and preserves stale evidence", async () => {
  const get = vi.fn().mockResolvedValue(Response.json(selection));
  vi.stubGlobal("fetch", get);
  await expect(history("stage", "../dispatch")).rejects.toThrow();
  expect(get).not.toHaveBeenCalled();
  expect(await history("stage", op)).toEqual(selection);
  expect(get).toHaveBeenCalledExactlyOnceWith(
    `/api/v1/profiles/stage/train/assembly/${op}`,
    expect.objectContaining({ cache: "no-store", redirect: "error" }),
  );
});
it.each([
  { operation_id: a },
  { pack_run_id: b },
  { manifest_digest: "6".repeat(64) },
  { source_run_ids: [b, a] },
  { source_run_ids: [a, a] },
  { promotion_run_id: null },
  { merge_sha: null },
  { smoke_status: "failed" },
  { tree_sha: "short" },
  { base_sha: "9".repeat(40) },
  { status: "rollback_reconciled", smoke_status: "failed" },
])("rejects inconsistent per-source evidence %j", async (change) => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      Response.json({
        ...selection,
        dispatch_receipt: { ...receipt, ...change },
      }),
    ),
  );
  await expect(history("stage", op)).rejects.toThrow();
});
it.each(["target_epoch", "queue_revision", "revision", "paused"])(
  "withdraws a split %s snapshot",
  async (key) => {
    const common = {
      revision: 1,
      queue_revision: 2,
      target: "develop",
      target_epoch: 3,
      paused: false,
    };
    const dag = { ...common, schema_id: "train.dag.v1", nodes: [], edges: [] };
    const view = {
      ...common,
      schema_id: "train.assembly.v1",
      batches: [],
      dispatch_slot: null,
      preview_only: true,
      unlinked_source_run_ids: [],
      deferred_source_run_ids: [],
      waiting: [],
      blocked: [],
      first_batch_comparison: {
        status: "empty",
        queue_source_run_ids: [],
        preview_source_run_ids: [],
        reason: null,
        suggested_action: null,
      },
    };
    const get = vi
      .fn()
      .mockResolvedValueOnce(Response.json(dag))
      .mockResolvedValueOnce(Response.json(view))
      .mockResolvedValueOnce(Response.json(dag))
      .mockResolvedValueOnce(
        Response.json({ ...view, [key]: key === "paused" ? true : 9 }),
      );
    vi.stubGlobal("fetch", get);
    const signal = new AbortController().signal;
    expect((await boardSnapshot("stage", signal)).comparison?.status).toBe(
      "empty",
    );
    await expect(boardSnapshot("stage", signal)).rejects.toThrow();
    expect(get).toHaveBeenCalledTimes(4);
  },
);
