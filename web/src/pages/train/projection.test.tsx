// @vitest-environment jsdom
import { renderToStaticMarkup } from "react-dom/server";
import { describe, it, expect, vi } from "vitest";
import { example, projects, snapshots } from "./scenarios.js";
import { liveBoard, type Graph, type Plan } from "./projection.js";
import { Outcomes } from "./Outcomes.js";
import { previewGraph } from "./client.js";
import { Desk } from "./Desk.js";
import { Lanes } from "./Lanes.js";
import { Simulation } from "./Simulation.js";

const [a, b, c, d] = ["a", "b", "c", "d"].map((s) => s.repeat(32));
const base = {
  revision: 3,
  paused: false,
  pause_reason: "",
  target: "develop",
} as const;
const nodes: Graph["dag"]["nodes"] = [a, b, c, d].map((id) => ({
  run_id: id,
  after: id === d ? [b, c] : [],
  source_run_id: id === d ? null : id,
  lifecycle: id === d ? "not_created" : id === b ? "landed" : "ready_to_board",
  no_pack: id === b,
  workflow_id: "evolis-release-promote",
  priority: 2,
  downstream: [b, c].includes(id) ? [d] : [],
  unlanded_predecessors: id === d ? [c] : [],
  admission_wait_for: [],
}));
const graph: Graph = {
  ...base,
  dag: { nodes, startable: [] },
  nodes: nodes.map((n) => ({
    ...n,
    branch: null,
    head_sha: null,
    fixed_tag: null,
    status:
      n.lifecycle === "landed"
        ? "landed"
        : n.source_run_id
          ? "completed"
          : "pending",
  })),
};
const plan: Plan = {
  ...base,
  ready: [a, c],
  blocked: [],
  batches: [[a, c]],
  assembly: {
    batches: [
      {
        cars: [a, c].map((run_id) => ({
          run_id,
          head_sha: run_id.padEnd(40, "0"),
          fixed_tag: "test",
          no_pack: false,
          branch: "test",
        })),
        can_prepack: true,
        split: null,
        waiting_for_landing: [],
      },
    ],
  },
};
const doc = (view: React.ReactNode) =>
  new DOMParser().parseFromString(renderToStaticMarkup(view), "text/html");
describe("Train workspace", () => {
  it("keys source pins by exact ID and keeps node landing separate from receipts", () => {
    const pins = graph.nodes
      .map((n) => ({
        ...n,
        fixed_tag: `heat-${n.run_id}`,
        head_sha: n.run_id.padEnd(40, "0"),
      }))
      .reverse();
    const page = doc(
      <Outcomes
        graph={{ ...graph, nodes: pins }}
        selected={nodes[1]}
        root="/prefix/p/test"
        select={vi.fn()}
      />,
    );
    expect(page.querySelector("a")?.getAttribute("href")).toBe(
      `/prefix/p/test/runs/${b}`,
    );
    expect(page.body.textContent).toContain(`heat-${b}`);
    expect(page.body.textContent).not.toContain(`heat-${c}`);
    expect(page.querySelector(".tw-receipts")?.textContent).toContain(
      "队列状态 · 已落地",
    );
    expect(page.querySelector(".tw-receipts")?.textContent).not.toContain(
      "heat-",
    );
    expect(page.querySelectorAll("a")).toHaveLength(1);
    expect(page.querySelector(".tw-receipts")?.textContent).toMatch(
      /实际合包无法核实.*实际晋级无法核实/,
    );
  });
  it("rejects missing, duplicate or contradictory graph bindings", async () => {
    const [first, landed, ...rest] = graph.nodes;
    const get = vi
      .fn()
      .mockResolvedValueOnce(
        Response.json({ ...graph, nodes: [...graph.nodes].reverse() }),
      );
    vi.stubGlobal("fetch", get);
    try {
      expect(await previewGraph("test")).not.toBeNull();
      for (const bad of [
        { nodes: [first, ...rest] },
        { nodes: [first, first, ...rest] },
        { nodes: [first, { ...landed, status: "completed" }, ...rest] },
        { nodes: [{ ...first, head_sha: "not-a-sha" }, landed, ...rest] },
        {
          dag: {
            ...graph.dag,
            nodes: [{ ...nodes[0], source_run_id: b }, ...nodes.slice(1)],
          },
        },
      ]) {
        get.mockResolvedValueOnce(Response.json({ ...graph, ...bad }));
        expect(await previewGraph("test")).toBeNull();
      }
    } finally {
      vi.unstubAllGlobals();
    }
  });
  it("keeps batch membership out of D's hard prerequisites", () => {
    const board = liveBoard(graph, plan);
    expect(board.edges.filter((e) => e.to === d).map((e) => e.from)).toEqual([
      b,
      c,
    ]);
    expect(board.tiles.filter((t) => t.lane === 2)).toHaveLength(1);
    expect(board.tiles.find((t) => t.key === d)?.status).toContain(
      c.slice(0, 8),
    );
    expect(board.slot).toBeNull();
    expect(board.sequence).toBeNull();
    const page = doc(<Lanes board={board} choose={vi.fn()} />);
    expect(
      page.querySelectorAll('[data-edge="dependency"][marker-end]'),
    ).toHaveLength(2);
    expect(
      page.querySelectorAll('[data-edge="member"][marker-end]'),
    ).toHaveLength(0);
  });
  it("never infers startability even when no predecessor appears outstanding", () => {
    const clear = {
      ...graph,
      dag: {
        nodes: nodes.map((n) => ({ ...n, unlanded_predecessors: [] })),
        startable: [],
      },
    };
    expect(liveBoard(clear, null).tiles.find((t) => t.key === d)?.status).toBe(
      "未创建",
    );
    expect(
      liveBoard(
        { ...clear, dag: { ...clear.dag, startable: [d] } },
        null,
      ).tiles.find((t) => t.key === d)?.status,
    ).toContain("可启动");
  });
  it("does not project stale batches or offer writes when views diverge", () => {
    const page = doc(
      <Desk
        profile="local"
        root="/p/local"
        graph={graph}
        data={{
          graph,
          plan,
          queue: plan,
          config: { ...base, revision: 4, max_pack_size: 2 },
        }}
        consistent={false}
        busy={false}
        readOnly={false}
        apply={vi.fn()}
        status={null}
        demo={vi.fn()}
        reload={vi.fn()}
      />,
    );
    expect(page.querySelector("fieldset:disabled")).not.toBeNull();
    expect(page.querySelector('[data-lane="2"]')).toBeNull();
    expect(page.querySelector('[role="alert"]')).not.toBeNull();
    expect(page.body.textContent).not.toContain("TRN-007");
  });
  it("isolates demonstration from real controls", () => {
    const page = doc(<Simulation exit={vi.fn()} />);
    expect(page.body.textContent).toContain("模拟数据 · 非真实验收");
    expect(page.querySelectorAll("a,fieldset,details,input")).toHaveLength(0);
    expect(page.querySelectorAll(".tw-heads>div")).toHaveLength(4);
    expect(page.querySelectorAll('[data-lane="2"]')).toHaveLength(1);
  });
  it.each(projects.flatMap((p) => p.trains))(
    "preserves gates for $id in all fixtures",
    ({ keys }) => {
      snapshots.forEach((s, index) => {
        const board = example(keys, index);
        expect(board.origin).toBe("simulation");
        expect(
          board.edges
            .filter((e) => e.kind === "dependency")
            .map((e) => [e.from, e.to]),
        ).toEqual([
          [keys[0], keys[3]],
          [keys[2], keys[3]],
        ]);
        expect(board.tiles.filter((t) => t.lane === 2)).toHaveLength(
          s.pack ? 1 : 0,
        );
        expect(
          board.tiles.find((t) => t.key === `heat:${keys[3]}`)?.identity !==
            undefined,
        ).toBe([2, 3].includes(index));
      });
    },
  );
});
