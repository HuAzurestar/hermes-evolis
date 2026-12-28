import { useState } from "react";
import { useSelectedViewport } from "./useSelectedViewport.js";
import { graphLayers } from "../WorkflowGraph.js";
import type { Graph, Node } from "./types.js";

const lifecycle: Record<Node["lifecycle"], string> = {
  not_created: "Not created",
  missing_run: "Run missing",
  running: "Running",
  awaiting_pin: "Awaiting pin",
  failed: "Failed",
  cancelled: "Cancelled",
  ready_to_board: "Ready to board",
  waiting_for_predecessors: "Waiting for predecessors",
  landed: "Landed",
  ejected: "Ejected",
  replaced: "Replaced",
};
export function Id({ id }: { id: string }) {
  return <code title={id}>{id.slice(0, 8)}</code>;
}
export function Ids({ ids }: { ids: string[] }) {
  return ids.length ? (
    <span className="inline-flex flex-wrap gap-x-2">
      {ids.map((id) => (
        <Id key={id} id={id} />
      ))}
    </span>
  ) : (
    <>—</>
  );
}
export function Canvas({
  graph,
  batches,
  selected,
  select,
}: {
  graph: Graph;
  batches?: string[][];
  selected?: Node;
  select: (id: string) => void;
}) {
  const [layer, setLayer] = useState<
    "All" | "Dependencies" | "Batches" | "Focus"
  >("All");
  const viewport = useSelectedViewport(selected?.run_id);
  const [fold, setFold] = useState(false);
  const groups = (batches ?? []).filter((ids) => ids.length > 1);
  const batchIndex = new Map(
    batches?.flatMap((ids, index) => ids.map((id) => [id, index + 1] as const)),
  );
  // Keep simultaneous batches on separate tracks, away from the dependency gutter.
  const extra = groups.length * 7;
  const peers = selected && groups.find((ids) => ids.includes(selected.run_id));
  const focus = new Set([
    selected?.run_id,
    ...(selected?.after ?? []),
    ...(selected?.downstream ?? []),
    ...(peers ?? []),
  ]);
  const nodes = graph.dag.nodes.filter(
    (n) => layer !== "Focus" || !selected || focus.has(n.run_id),
  );
  const byParents = new Map<string, Node[]>();
  for (const node of nodes) {
    const key =
      node.after.length && fold
        ? [...node.after].sort().join(":")
        : `node:${node.run_id}`;
    const group = byParents.get(key);
    if (group) group.push(node);
    else byParents.set(key, [node]);
  }
  if (!nodes.length) return <p>No nodes on this train.</p>;
  // Layers are for placement only. Admission and readiness come from the API.
  const layers = graphLayers(
    nodes.map((n) => ({
      id: n.run_id,
      task: n.workflow_id,
      depends_on: n.after.filter(
        (id) => layer !== "Focus" || !selected || focus.has(id),
      ),
    })),
  );
  const rows = Math.max(...layers.map((layer) => layer.length));
  const positions = new Map(
    layers.flatMap((layer, col) =>
      layer.map(
        ({ id }, row) =>
          [
            id,
            {
              x: 18 + col * (250 + extra),
              y: 18 + ((rows - layer.length) / 2 + row) * 126,
            },
          ] as const,
      ),
    ),
  );
  const width = layers.length * (250 + extra) - 22,
    height = rows * 126 + 16 + extra;
  return (
    <>
      <div
        className="mb-3 flex flex-wrap gap-1"
        role="group"
        aria-label="Visible relations"
      >
        {(["All", "Dependencies", "Batches", "Focus"] as const).map(
          (option) => (
            <button
              key={option}
              type="button"
              className="segment"
              disabled={
                (option === "Batches" && !batches) ||
                (option === "Focus" && !selected)
              }
              aria-pressed={layer === option}
              onClick={() => {
                setLayer(option);
              }}
            >
              {option}
            </button>
          ),
        )}
      </div>
      <div
        ref={viewport}
        className="train-canvas"
        role="region"
        aria-label="Dependency canvas"
      >
        <div className="relative" style={{ width, height }}>
          <svg
            aria-hidden="true"
            className="absolute inset-0"
            width={width}
            height={height}
          >
            <defs>
              <marker
                id="train-arrow"
                markerWidth="7"
                markerHeight="7"
                refX="6"
                refY="3"
                orient="auto"
              >
                <path d="M0 0L6 3L0 6Z" fill="var(--dashboard-muted)" />
              </marker>
            </defs>
            {layer !== "Dependencies" &&
              groups.map((ids, track) => {
                const members = ids.flatMap((id) => {
                  const pos = positions.get(id);
                  return pos ? [pos] : [];
                });
                if (members.length < 2) return null;
                const lane = height - extra + track * 7;
                const offset = 200 + track * 7;
                return (
                  <path
                    key={ids.join("-")}
                    className="train-membership"
                    fill="none"
                    strokeDasharray="5 4"
                    strokeWidth={2}
                    d={
                      members
                        .map(
                          ({ x, y }) =>
                            `M${x + 192} ${y + 80} H${x + offset} V${lane}`,
                        )
                        .join(" ") +
                      ` M${Math.min(...members.map((m) => m.x)) + offset} ${lane} H${Math.max(...members.map((m) => m.x)) + offset}`
                    }
                  />
                );
              })}
            {layer !== "Batches" &&
              nodes.flatMap((n) =>
                n.after.map((parent, index) => {
                  const a = positions.get(parent),
                    b = positions.get(n.run_id);
                  if (!a || !b) return null;
                  const active =
                    selected?.run_id === parent ||
                    selected?.run_id === n.run_id;
                  const x = a.x + 192,
                    y = a.y + 53,
                    end = b.y + (106 * (index + 1)) / (n.after.length + 1);
                  // Long edges travel in the outer gutter, never behind a node.
                  const lane = y > end ? height - extra - 12 : 8;
                  const path =
                    b.x - a.x > 250 + extra
                      ? `M${x} ${y} h${18 + extra} V${lane} H${b.x - 22} V${end} H${b.x - 2}`
                      : `M${x} ${y} C${x + 32} ${y} ${b.x - 32} ${end} ${b.x - 2} ${end}`;
                  return (
                    <path
                      key={`${parent}-${n.run_id}`}
                      d={path}
                      fill="none"
                      stroke={
                        active
                          ? "var(--dashboard-action)"
                          : "var(--dashboard-muted)"
                      }
                      strokeWidth={active ? 2 : 1.5}
                      markerEnd="url(#train-arrow)"
                    />
                  );
                }),
              )}
          </svg>
          {nodes.map((n) => {
            const pos = positions.get(n.run_id);
            return (
              pos && (
                <button
                  key={n.run_id}
                  type="button"
                  className="train-node segment"
                  style={{ left: pos.x, top: pos.y }}
                  aria-pressed={selected?.run_id === n.run_id}
                  aria-label={`${n.run_id} · ${lifecycle[n.lifecycle]}`}
                  onClick={() => {
                    select(n.run_id);
                  }}
                >
                  <span className="flex justify-between">
                    <Id id={n.run_id} />
                    <span className="text-xs text-slate-600">
                      P {n.priority}
                    </span>
                  </span>
                  <span className="text-sm" data-life={n.lifecycle}>
                    {lifecycle[n.lifecycle]}
                  </span>
                  <span className="text-xs text-slate-600">
                    {n.no_pack
                      ? "no_pack · solo"
                      : `Predecessors: ${n.after.length}`}
                  </span>
                </button>
              )
            );
          })}
        </div>
      </div>
      <div className="my-2 flex flex-wrap items-center gap-4 text-xs text-slate-600">
        <span>━━▶ Prerequisite</span>
        <span className="train-key">┄┄ Planned batch (not a dependency)</span>
      </div>
      <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
        <h3>Queue &amp; dependencies</h3>
        <button
          type="button"
          className="segment"
          aria-pressed={fold}
          onClick={() => {
            setFold(!fold);
          }}
        >
          Group same prerequisites
        </button>
      </div>
      <div className="train-table">
        <table>
          <thead>
            <tr>
              <th>Run / node</th>
              <th>State</th>
              <th>After</th>
              <th>Preview</th>
            </tr>
          </thead>
          <tbody>
            {[...byParents.values()].map((group) => (
              <tr key={group[0].run_id}>
                <td>
                  {group.map((n) => (
                    <button
                      key={n.run_id}
                      className="segment"
                      type="button"
                      title={n.run_id}
                      aria-pressed={selected?.run_id === n.run_id}
                      onClick={() => {
                        select(n.run_id);
                      }}
                    >
                      <Id id={n.run_id} />
                    </button>
                  ))}
                </td>
                <td>
                  {group.map((n) => (
                    <div key={n.run_id}>{lifecycle[n.lifecycle]}</div>
                  ))}
                </td>
                <td>
                  <Ids ids={group[0].after} />
                </td>
                <td>
                  {group.map((n) => {
                    const i = batchIndex.get(n.run_id);
                    return (
                      <div key={n.run_id}>
                        {i !== undefined ? `Batch ${i}` : "—"}
                        {n.no_pack && " · solo"}
                      </div>
                    );
                  })}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}
export function NodeInfo({
  node,
  root,
  batches,
}: {
  node: Node;
  root: string;
  batches?: string[][];
}) {
  const batch = batches?.find((ids) => ids.includes(node.run_id));
  return (
    <section className="mt-4">
      <h3>Selected node</h3>
      <p className="my-1 font-mono text-sm">
        {node.source_run_id ? (
          <a href={`${root}/runs/${node.source_run_id}`}>
            {node.source_run_id}
          </a>
        ) : (
          node.run_id
        )}
      </p>
      <p>
        {node.workflow_id} · {lifecycle[node.lifecycle]}
        {node.no_pack && " · no_pack"}
      </p>
      <dl className="train-fields mt-3">
        <dt>Predecessors</dt>
        <dd>
          <Ids ids={node.after} />
        </dd>
        <dt>Awaiting landing</dt>
        <dd>
          <Ids ids={node.unlanded_predecessors} />
        </dd>
        <dt>Admission waits for</dt>
        <dd>
          <Ids ids={node.admission_wait_for} />
        </dd>
        {batch && (
          <>
            <dt>Preview peers</dt>
            <dd>
              <Ids ids={batch.filter((id) => id !== node.run_id)} />
            </dd>
          </>
        )}
        <dt>Downstream</dt>
        <dd>
          <Ids ids={node.downstream} />
        </dd>
      </dl>
    </section>
  );
}
