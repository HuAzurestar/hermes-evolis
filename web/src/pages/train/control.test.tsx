// @vitest-environment jsdom
import { renderToStaticMarkup } from "react-dom/server";
import { describe, it, expect, vi, afterEach } from "vitest";
import { Assembly } from "./Assembly.js";
import {
  coherent,
  snapshot,
  submit,
  reconcile,
  type Plan,
  type Graph,
} from "./control.js";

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
  it.each([409, 403, 404, 405, 503])(
    "refreshes once on HTTP %d without replaying a write",
    async (status) => {
      const send = vi.fn<(req: Request) => Promise<Response>>(() =>
        Promise.resolve(new Response(null, { status })),
      );
      const back = vi.fn(() => Promise.resolve(data));
      const result = await reconcile(
        pause,
        () => submit("stage", "fixture", send, pause),
        back,
      );
      expect(send).toHaveBeenCalledTimes(1);
      expect(back).toHaveBeenCalledTimes(1);
      expect(result.denied).toBe([403, 404, 405].includes(status));
      if (status === 409) expect(result.message).toContain("conflict");
      const [request] = send.mock.calls[0];
      expect(request.method).toBe("POST");
      expect(request.url).toMatch(/\/stage\/train\/pause\?target=develop$/);
      expect(request.headers.get("X-Evolis-CSRF")).toBe("fixture");
      expect(await request.json()).toEqual(pause);
    },
  );
  it("does not accept a 200 without the exact revision and matching readback", async () => {
    const updated = {
      ...config,
      paused: true,
      pause_reason: pause.reason,
      revision: 8,
    };
    const write = () =>
      submit(
        "stage",
        "fixture",
        () => Promise.resolve(Response.json(updated)),
        pause,
      );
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
