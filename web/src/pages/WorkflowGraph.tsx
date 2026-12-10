import { useState, type ReactNode } from "react";
import type { components } from "../api.js";
import { WorkbenchShell } from "../WorkbenchShell.js";

type Node = components["schemas"]["DefinitionNode"];

export function graphLayers(nodes: Node[]): Node[][] {
  const pending = new Map(nodes.map((node) => [node.id, node]));
  const seen = new Set<string>();
  const layers: Node[][] = [];
  while (pending.size) {
    const ready = [...pending.values()].filter((node) =>
      node.depends_on.every((id) => seen.has(id)),
    );
    if (!ready.length) {
      layers.push([...pending.values()]);
      break;
    }
    layers.push(ready);
    ready.forEach((node) => {
      pending.delete(node.id);
      seen.add(node.id);
    });
  }
  return layers;
}

export function WorkflowGraph({ nodes }: { nodes: Node[] }) {
  const [selection, setSelection] = useState<string>();
  const current = nodes.find((node) => node.id === selection);
  const layers = graphLayers(nodes);
  const positions = new Map(
    layers.flatMap((layer, col) =>
      layer.map(
        (node, row) =>
          [node.id, { x: col * 188 + 10, y: row * 92 + 10 }] as const,
      ),
    ),
  );
  const width = layers.length * 188;
  const height = Math.max(1, ...layers.map((layer) => layer.length)) * 92;
  if (!nodes.length) return <p>No dependency nodes.</p>;
  return (
    <div
      className="workflow-graph gap-4"
      aria-label="Workflow dependency graph"
    >
      <div
        className="overflow-auto"
        role="region"
        aria-label="Dependency canvas"
      >
        <div className="relative" style={{ width, height }}>
          <svg
            aria-hidden="true"
            className="pointer-events-none absolute inset-0"
            width={width}
            height={height}
          >
            {nodes.flatMap((node) =>
              node.depends_on.map((dep) => {
                const from = positions.get(dep);
                const to = positions.get(node.id);
                if (!from || !to) return null;
                return (
                  <line
                    key={JSON.stringify([dep, node.id])}
                    x1={from.x + 160}
                    y1={from.y + 32}
                    x2={to.x}
                    y2={to.y + 32}
                    stroke="currentColor"
                    strokeWidth={2}
                  />
                );
              }),
            )}
          </svg>
          {nodes.map((node) => {
            const pos = positions.get(node.id);
            if (!pos) return null;
            return (
              <button
                key={node.id}
                type="button"
                className="segment absolute w-40 truncate text-left"
                title={node.id}
                aria-pressed={current?.id === node.id}
                style={{ left: pos.x, top: pos.y, height: 64 }}
                onClick={() => {
                  setSelection(node.id);
                }}
              >
                {node.id}
              </button>
            );
          })}
        </div>
      </div>
      <aside className="dashboard-panel" aria-label="Selected workflow node">
        {current ? (
          <>
            <strong>{current.id}</strong>
            <p>Task: {current.task}</p>
            <p>
              Declared dependencies: {current.depends_on.join(", ") || "None"}
            </p>
            <p>
              Node Role, Prompt, Tools and gate operators are not exposed by
              this API.
            </p>
          </>
        ) : (
          <p>Select a dependency node to inspect it.</p>
        )}
      </aside>
    </div>
  );
}

export function WorkflowProjectsFrame({
  tab,
  setTab,
  children,
}: {
  tab: "projects" | "workflows";
  setTab: (tab: "projects" | "workflows") => void;
  children: ReactNode;
}) {
  return (
    <WorkbenchShell
      rail={
        <nav className="grid gap-2" aria-label="Workflows and projects mode">
          {(["projects", "workflows"] as const).map((name) => (
            <button
              className="segment"
              key={name}
              type="button"
              aria-pressed={tab === name}
              onClick={() => {
                setTab(name);
              }}
            >
              {name === "projects" ? "Projects" : "Workflows & tasks"}
            </button>
          ))}
        </nav>
      }
      context={
        <p>
          Project bindings and workflow overrides affect future Runs. The
          dependency canvas shows the installed definition, not historical Run
          state.
        </p>
      }
    >
      {children}
    </WorkbenchShell>
  );
}
