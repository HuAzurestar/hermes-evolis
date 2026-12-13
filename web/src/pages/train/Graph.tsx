import { graphLayers } from "../WorkflowGraph.js";
import type { Graph, Node } from "./control.js";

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
  selected,
  select,
}: {
  graph: Graph;
  selected?: Node;
  select: (id: string) => void;
}) {
  const nodes = graph.dag.nodes;
  if (!nodes.length) return <p>No nodes on this train.</p>;
  // Layers are for placement only. Admission and readiness come from the API.
  const layers = graphLayers(
    nodes.map((n) => ({
      id: n.run_id,
      task: n.workflow_id,
      depends_on: n.after,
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
              x: 18 + col * 250,
              y: 18 + ((rows - layer.length) / 2 + row) * 126,
            },
          ] as const,
      ),
    ),
  );
  const width = layers.length * 250 - 22,
    height = rows * 126 + 16;
  return (
    <div className="train-canvas" role="region" aria-label="Dependency canvas">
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
          {nodes.flatMap((n) =>
            n.after.map((parent, index) => {
              const a = positions.get(parent),
                b = positions.get(n.run_id);
              if (!a || !b) return null;
              const active =
                selected?.run_id === parent || selected?.run_id === n.run_id;
              const x = a.x + 192,
                y = a.y + 53,
                end = b.y + (106 * (index + 1)) / (n.after.length + 1);
              // Long edges travel in the outer gutter, never behind a node.
              const lane = y > end ? height - 8 : 8;
              const path =
                b.x - a.x > 250
                  ? `M${x} ${y} h18 V${lane} H${b.x - 22} V${end} H${b.x - 2}`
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
                  <span className="text-xs text-slate-600">P {n.priority}</span>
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
  );
}
export function NodeInfo({ node, root }: { node: Node; root: string }) {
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
        <dt>Downstream</dt>
        <dd>
          <Ids ids={node.downstream} />
        </dd>
      </dl>
    </section>
  );
}
