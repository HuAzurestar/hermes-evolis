// @vitest-environment jsdom
import { it, expect, vi, afterEach } from "vitest";
import { graph, groups } from "./layout.js";
import { applyFleet } from "./saveFleet.js";
import {
  submitFleet,
  repository,
  trainQuery,
  type Car,
  type Entry,
  type Source,
  type Command,
} from "../../api/fleet.js";
const [a, b, c, d] = ["a", "b", "c", "d"].map((x) => x.repeat(32));
function car(run_id: string, after: string[] = []): Car {
  return {
    run_id,
    landing_sha: null,
    promotion_run_id: null,
    after,
    status: "completed",
    fixed_tag: "0.3.70.20261225010101.abc",
    head: "a".repeat(40),
    no_pack: false,
    blocked_by: [],
    priority: 0,
  };
}
const draft = { name: "二期", projects: [], profiles: [], target: null };
const train: Entry = {
  ...draft,
  train_id: d,
  revision: 7,
  legacy: false,
  paused: true,
  pause_reason: "draft",
  target_busy: false,
  dispatch_receipt: null,
  reservation: null,
  ready: [],
  batches: [],
  nodes: [],
};
const picks = [a, b, c].map(
  (run_id) =>
    ({ ...car(run_id), version: run_id.repeat(2) }) as unknown as Source,
);
afterEach(() => {
  vi.unstubAllGlobals();
});
it("orders dependencies independently from plan membership", () => {
  const nodes = [car(c, [a, b]), car(a), car(b, [a]), car(d)];
  const layout = graph(nodes);
  expect(layout.valid).toBe(true);
  expect(layout.depth).toBe(3);
  expect(layout.children.get(a)?.map((n) => n.run_id)).toEqual([c, b]);
  expect(
    groups({ ...train, nodes, batches: [[a], [b, c]] }).map((g) =>
      g.map((n) => n.run_id),
    ),
  ).toEqual([[a], [b, c], [d]]);
  expect(graph([car(a, [b]), car(b, [a])]).valid).toBe(false);
  expect(graph([car(a, [b])]).valid).toBe(false);
});
it("keeps landed pairs together without merging unbound or unrelated cars", () => {
  const landed = (id: string, owner: string | null): Car => ({
    ...car(id),
    status: "landed",
    promotion_run_id: owner,
    landing_sha: "f".repeat(40),
  });
  const nodes = [landed(a, c), landed(b, d), landed(c, c), landed(d, null)];
  expect(
    groups({ ...train, nodes }).map((g) => g.map((n) => n.run_id)),
  ).toEqual([[a, c], [b], [d]]);
});
it("isolates profile queries and denies writes without CSRF", async () => {
  expect(trainQuery("stage").queryKey).not.toEqual(
    trainQuery("default").queryKey,
  );
  const request = vi.fn();
  vi.stubGlobal("fetch", request);
  await expect(
    submitFleet("stage", "", {
      action: "create",
      expected_revision: 0,
      idempotency_key: crypto.randomUUID(),
      ...draft,
    }),
  ).rejects.toThrow();
  expect(request).not.toHaveBeenCalled();
});
function transport(
  failure: "conflict" | "wrong train" | "wrong pin" | "lost response",
) {
  const commands: Command[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init: RequestInit) => {
      expect(url).toBe("/api/v1/profiles/stage/train/fleet");
      if (init.method === "POST") {
        if (typeof init.body !== "string") throw new Error("Missing command");
        const cmd = JSON.parse(init.body) as Command;
        commands.push(cmd);
        if (failure === "lost response") throw new Error("offline");
        if (commands.length === 2) return Response.json({}, { status: 409 });
        return Response.json({
          action: cmd.action,
          revision: 8,
          operation_id: cmd.idempotency_key,
          train_id: failure === "wrong train" ? b : d,
        });
      }
      return Response.json({
        repository,
        trains: [
          {
            ...train,
            revision: 8,
            nodes: [
              {
                ...car(a),
                head: failure === "wrong pin" ? "b".repeat(40) : car(a).head,
              },
            ],
          },
        ],
      });
    }),
  );
  return commands;
}
it("checks every committed pin, advances revision once and stops on conflict", async () => {
  const commands = transport("conflict");
  const result = await applyFleet(
    "stage",
    "fixture",
    { type: "save", train, draft, picks },
    new AbortController().signal,
  );
  expect(result.ok).toBe(false);
  expect(result.message).toContain("已核对新增 1 项");
  expect(commands).toHaveLength(2);
  expect(commands[0]).toMatchObject({
    action: "add",
    train_id: d,
    expected_revision: 7,
    run_id: a,
    version: a.repeat(2),
  });
  expect(commands[1]).toMatchObject({
    action: "add",
    train_id: d,
    expected_revision: 8,
    run_id: b,
  });
  expect(commands[1].idempotency_key).not.toBe(commands[0].idempotency_key);
});
it.each(["wrong train", "wrong pin", "lost response"] as const)(
  "never replays after %s",
  async (issue) => {
    const commands = transport(issue);
    const result = await applyFleet(
      "stage",
      "fixture",
      { type: "save", train, draft, picks },
      new AbortController().signal,
    );
    expect(result.ok).toBe(false);
    expect(commands).toHaveLength(1);
    expect(result.message).toContain("已核对新增 0 项");
  },
);
