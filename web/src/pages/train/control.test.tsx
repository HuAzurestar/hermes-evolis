// @vitest-environment jsdom
import { renderToStaticMarkup } from "react-dom/server";
import { describe, it, expect, vi, afterEach } from "vitest";
import { submit } from "../../api/train.js";
import { Canvas } from "./Graph.js";
import { Assembly } from "./Assembly.js";
import {
  coherent,
  snapshot,
  reconcile,
  type Plan,
  type Graph,
} from "./client.js";

const [solo, left, right] = ["255", "251", "230"].map((key) =>
  key.padEnd(32, "0"),
);
const base = {
  target: "develop",
  revision: 7,
  paused: false,
  pause_reason: "",
} as const;
const config = { ...base, max_pack_size: 4 };
const graph: Graph = { ...base, dag: { nodes: [], startable: [] }, nodes: [] };
const car = (run_id: string) => ({
  run_id,
  branch: `release-20261213000000-${run_id.slice(0, 3)}`,
  fixed_tag: `0.3.46.20261213000000.${run_id.slice(0, 3)}`,
  head_sha: run_id.padEnd(40, "0"),
  no_pack: run_id === solo,
});
const plan: Plan = {
  ...base,
  ready: [solo, left, right],
  blocked: [],
  batches: [[solo], [left, right]],
  assembly: {
    batches: [
      {
        cars: [car(solo)],
        can_prepack: true,
        waiting_for_landing: [],
        split: null,
      },
      {
        cars: [car(left), car(right)],
        can_prepack: false,
        waiting_for_landing: [solo],
        split: { reason: "no_pack", related_run_ids: [solo] },
      },
    ],
  },
};
const data = { graph, plan, queue: plan, config };
const pause = { revision: 7, action: "pause", reason: "Maintenance" } as const;
afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Train snapshots", () => {
  it("sends only config DTO fields with operator CSRF and rejects stale receipts", async () => {
    const send = vi.fn<(req: Request) => Promise<Response>>(() =>
      Promise.resolve(
        Response.json({ ...config, revision: 8, max_pack_size: 3 }),
      ),
    );
    vi.stubGlobal("fetch", send);
    const edit = { action: "config", revision: 7, max_pack_size: 3 } as const;
    expect(await submit("stage", "", edit)).toBe("unavailable");
    expect(send).not.toHaveBeenCalled();
    expect(await submit("stage", "fixture", edit)).toBe(8);
    const [request] = send.mock.calls[0];
    expect(request.url).toBe(
      `${window.location.origin}/api/v1/profiles/stage/train/config?target=develop`,
    );
    expect(request.method).toBe("POST");
    expect(request.headers.get("X-Evolis-CSRF")).toBe("fixture");
    expect(await request.text()).toBe(
      JSON.stringify({ revision: 7, max_pack_size: 3 }),
    );
    expect(
      await submit("stage", "fixture", { ...edit, revision: 8 }),
    ).toBeNull();
  });
  it("keeps only the graph visible until secondary reads complete", async () => {
    const calls: string[] = [];
    vi.stubGlobal("fetch", (url: string) => {
      calls.push(url);
      return Promise.resolve(
        Response.json(
          url.includes("/graph?")
            ? graph
            : url.includes("/config?")
              ? config
              : plan,
        ),
      );
    });
    const preview = vi.fn((view: Graph) => {
      expect(view).toEqual(graph);
      expect(calls).toHaveLength(1);
    });
    expect(coherent(await snapshot("stage", undefined, preview))).toBe(true);
    expect(preview).toHaveBeenCalledTimes(1);
    expect(calls).toHaveLength(4);
  });
  it("keeps 255 solo first and 251 + 230 together, including server landing gates", () => {
    const doc = new DOMParser().parseFromString(
      renderToStaticMarkup(<Assembly {...data} />),
      "text/html",
    );
    const batches = Array.from(doc.querySelectorAll("li"));
    expect(batches).toHaveLength(2);
    expect(batches[0].textContent).toContain(car(solo).fixed_tag);
    expect(batches[1].textContent).toContain(car(left).fixed_tag);
    expect(batches[1].textContent).toContain(car(right).fixed_tag);
    expect(batches[1].textContent).toContain("Prepack blocked");
    expect(batches[1].textContent).toContain("Awaiting landing");
    expect(doc.querySelector("details")).toBeNull();
  });
  it("reads four profile-scoped views and fences missing capability", async () => {
    const get = vi.fn((url: string) =>
      Promise.resolve(
        url.includes("/config?")
          ? new Response(null, { status: 404 })
          : Response.json(url.includes("/graph?") ? graph : plan),
      ),
    );
    vi.stubGlobal("fetch", get);
    const current = await snapshot("stage");
    expect(get.mock.calls.map(([path]) => path)).toEqual(
      ["graph", "queue", "plan", "config"].map(
        (leaf) => `/api/v1/profiles/stage/train/${leaf}?target=develop`,
      ),
    );
    expect(current.config).toBeNull();
    expect(current.plan).toEqual(plan);
    expect(coherent(current)).toBe(false);
  });
  it("does not treat a missing DAG or assembly as an empty train", async () => {
    vi.stubGlobal("fetch", () =>
      Promise.resolve(
        Response.json({ ...base, nodes: [], ready: [], blocked: [] }),
      ),
    );
    const current = await snapshot("stage");
    expect(current.graph).toBeNull();
    expect(current.plan).toBeNull();
    expect(coherent(current)).toBe(false);
  });
  it("rejects mismatched revisions or pause states", () => {
    expect(coherent(data)).toBe(true);
    expect(coherent({ ...data, graph: { ...graph, revision: 8 } })).toBe(false);
    expect(coherent({ ...data, queue: { ...plan, paused: true } })).toBe(false);
  });
  it.each(["conflict", "unavailable", null] as const)(
    "refreshes exactly once after %s",
    async (result) => {
      const send = vi.fn(() => Promise.resolve(result));
      const back = vi.fn(() => Promise.resolve(data));
      const receipt = await reconcile(pause, send, back);
      expect(send).toHaveBeenCalledTimes(1);
      expect(back).toHaveBeenCalledTimes(1);
      expect(receipt.denied).toBe(result === "unavailable");
      if (result === "conflict") expect(receipt.message).toContain("conflict");
    },
  );
  it("does not accept a 200 without the exact revision and matching readback", async () => {
    const updated = {
      ...config,
      paused: true,
      pause_reason: pause.reason,
      revision: 8,
    };
    const write = () => Promise.resolve(updated.revision);
    for (const latest of [
      data,
      { ...data, config: updated },
      { ...data, config: null },
    ]) {
      expect(
        (await reconcile(pause, write, () => Promise.resolve(latest))).message,
      ).toContain("not verified");
    }
    const latest = {
      config: updated,
      plan: { ...plan, ...updated },
      queue: { ...plan, ...updated },
      graph: { ...graph, ...updated },
    };
    expect(
      (await reconcile(pause, write, () => Promise.resolve(latest))).message,
    ).toContain("Verified at revision 8");
    expect(
      (
        await reconcile(
          pause,
          (): Promise<never> => Promise.reject(new Error("lost response")),
          () => Promise.resolve(latest),
        )
      ).message,
    ).toContain("not verified");
  });
});
// Compare memberships, not inferred launch eligibility: both schedules have identical gates.
it.each([true, false])(
  "keeps A+B gates on F and G with B/E grouped: %s",
  (pair) => {
    const ids = Array.from({ length: 7 }, (_, i) => String(i + 1).repeat(32));
    const [a, b, c, d, e, f, g] = ids;
    const nodes: Graph["dag"]["nodes"] = ids.map((id) => ({
      run_id: id,
      workflow_id: "evolis-release-promote",
      no_pack: false,
      priority: 0,
      source_run_id: null,
      lifecycle: "not_created",
      downstream: [a, b].includes(id) ? [f, g] : [],
      after: [f, g].includes(id) ? [a, b] : [],
      unlanded_predecessors: [f, g].includes(id) ? [a, b] : [],
      admission_wait_for: [],
    }));
    const view = { ...graph, dag: { nodes, startable: [] } };
    const doc = new DOMParser().parseFromString(
      renderToStaticMarkup(
        <Canvas
          graph={view}
          selected={nodes[0]}
          select={vi.fn()}
          batches={pair ? [[a], [b, e], [c, d]] : [[a], [b], [e], [c, d]]}
        />,
      ),
      "text/html",
    );
    expect(doc.querySelectorAll("path[marker-end]")).toHaveLength(4);
    expect(doc.querySelectorAll(".train-membership")).toHaveLength(
      pair ? 2 : 1,
    );
    for (const id of [f, g]) {
      const row =
        doc.querySelector(`[title="${id}"]`)?.closest("tr") ??
        doc.querySelector(`tr [title="${id}"]`)?.closest("tr");
      expect(row?.cells[2].textContent).toContain(a.slice(0, 8));
      expect(row?.cells[2].textContent).toContain(b.slice(0, 8));
      expect(row?.cells[3].textContent).toBe("—");
    }
  },
);
