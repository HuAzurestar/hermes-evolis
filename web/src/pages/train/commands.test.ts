import { afterEach, expect, it, vi } from "vitest";
import { endpoint, post, type Order } from "../../api/trainCommands.js";
import { matches } from "../../api/train.js";
import { layout } from "./WorkflowMap.js";
import { verify, type Live } from "./commands.js";
import type { BoardNode } from "./board-wire.js";
const source = "a".repeat(32),
  pack = "b".repeat(32),
  stamp = { expected_revision: 12, idempotency_key: crypto.randomUUID() };
const dispatch = { revision: 3, pack_id: pack };
const operations: [string, Order][] = [
  [
    "dag",
    {
      ...stamp,
      action: "set_policy",
      generation: 2,
      node_id: source,
      no_pack: true,
      priority: 80,
    },
  ],
  [
    "assembly",
    {
      ...stamp,
      action: "preview",
      expected_target_epoch: 4,
      plan_id: "f".repeat(64),
      ordered_nodes: [{ node_id: source, generation: 2 }],
    },
  ],
  ["pack", { revision: 3, run_ids: [source] }],
  ["dispatch", dispatch],
  ["release", { ...dispatch, confirm: "release-unbound" }],
  [
    "rollback",
    { ...dispatch, confirm: "verify-merged-rollback", pull_request: "29" },
  ],
];
afterEach(() => {
  vi.unstubAllGlobals();
});
it.each(operations)(
  "sends a single scoped %s request with no hidden fields",
  async (leaf, order) => {
    const fn = vi
      .fn<(path: string, options: RequestInit) => Promise<Response>>()
      .mockResolvedValue(
        Response.json({ message: "stale_revision" }, { status: 409 }),
      );
    vi.stubGlobal("fetch", fn);
    expect(endpoint(order)).toBe(leaf);
    await expect(post("stage", "", order)).rejects.toThrow("denied");
    expect(fn).not.toHaveBeenCalled();
    await expect(post("stage", "token", order)).rejects.toThrow("conflict");
    expect(fn).toHaveBeenCalledExactlyOnceWith(
      `/api/v1/profiles/stage/train/${leaf}${leaf === "dag" ? "" : "?target=develop"}`,
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify(order),
        redirect: "error",
        headers: {
          "X-Evolis-CSRF": "token",
          Accept: "application/json",
          "Content-Type": "application/json",
        },
      }),
    );
  },
);
it("does not retry a lost reservation or credit a different slot", async () => {
  const fn = vi.fn().mockRejectedValue(new Error("lost"));
  vi.stubGlobal("fetch", fn);
  await expect(post("stage", "token", dispatch)).rejects.toThrow("lost");
  expect(fn).toHaveBeenCalledTimes(1);
  const r = {
    ...dispatch,
    status: "pending_promotion",
    run_ids: [source],
    target: "develop",
    base_sha: "9".repeat(40),
  };
  const slot = {
    train_id: pack,
    phase: r.status,
    base_sha: r.base_sha,
    source_run_ids: [source],
    promotion_run_id: null,
  };
  const data = (s: unknown) =>
    ({ plan: {}, view: { queue_revision: 3, dispatch_slot: s } }) as Live;
  for (const wrong of [
    null,
    { ...slot, train_id: source },
    { ...slot, source_run_ids: [pack] },
    { ...slot, promotion_run_id: source },
  ])
    await expect(verify("stage", dispatch, r, data(wrong))).rejects.toThrow();
  await expect(verify("stage", dispatch, r, data(slot))).resolves.toContain(
    "已核对发车预留",
  );
});
it("requires the original operation and matching generation before recording an edit", async () => {
  const order = operations[0][1];
  const r = {
    operation_id: pack,
    action: "set_policy",
    resource_ref: source,
    committed_revision: 13,
    status: "succeeded",
  };
  const saved = vi
    .fn()
    .mockResolvedValueOnce(Response.json({ ...r, operation_id: source }))
    .mockResolvedValueOnce(Response.json(r))
    .mockResolvedValueOnce(Response.json(r));
  vi.stubGlobal("fetch", saved);
  const latest = (generation: number) =>
    ({
      plan: {},
      dag: {
        revision: 13,
        nodes: [{ node_id: source, generation, priority: 80, no_pack: true }],
      },
    }) as Live;
  await expect(verify("stage", order, r, latest(3))).rejects.toThrow();
  await expect(verify("stage", order, r, latest(2))).rejects.toThrow();
  await expect(verify("stage", order, r, latest(3))).resolves.toContain(
    "已核对",
  );
});
it("folds shared predecessors independent of order, never through a batch", () => {
  const node = (node_id: string, after: string[]) =>
    ({ node_id, after, workflow_id: "evolis-development" }) as BoardNode;
  const ns = [
    node("A", []),
    node("B", []),
    node("F", ["A", "B"]),
    node("G", ["B", "A"]),
    node("D", ["B"]),
  ];
  const { positions } = layout(ns, true);
  expect(positions.get("F")).toBe(positions.get("G"));
  expect(positions.get("D")).not.toBe(positions.get("F"));
  expect(layout(ns, false).cards).toHaveLength(5);
});
it("refuses removal readback that leaves dangling edges", () => {
  const order = { action: "remove", revision: 1, run_id: source } as const;
  const graph = (after: string[]) =>
    ({ dag: { nodes: [{ run_id: pack, after }] } }) as Parameters<
      typeof matches
    >[1];
  expect(matches(order, graph([source]))).toBe(false);
  expect(matches(order, graph([]))).toBe(true);
});
