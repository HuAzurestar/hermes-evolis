import { useState } from "react";
import type { Edit, Graph, Node, Snapshot } from "./types.js";

export function Actions({
  graph,
  config,
  selected,
  disabled,
  apply,
}: {
  graph: Graph;
  config: Snapshot["config"] | undefined;
  selected?: Node;
  disabled: boolean;
  apply: (edit: Edit) => void;
}) {
  const [panel, setPanel] = useState<"plan" | "add" | "config" | "attach">();
  const [run, setRun] = useState("");
  const [priority, setPriority] = useState("0");
  const [solo, setSolo] = useState(false);
  const [limit, setLimit] = useState(String(config?.max_pack_size ?? ""));
  const [reason, setReason] = useState("");
  const [after, setAfter] = useState("");
  const [pending, review] = useState<Edit>();
  const { revision, paused, nodes } = graph;
  const node = nodes.find((n) => n.run_id === selected?.run_id);
  const options = nodes.filter(
    (n) =>
      n.status !== "replaced" &&
      n.run_id !== node?.run_id &&
      !node?.after.includes(n.run_id),
  );
  const editable = node?.status === "pending" || node?.status === "completed";
  if (pending)
    return (
      <section className="train-confirm">
        <h3>Confirm · develop / r{pending.revision}</h3>
        <p className="my-2">
          {pending.action === "remove" ? (
            `确认出队 ${pending.run_id}？不会取消 Run。`
          ) : pending.action === "replace" ? (
            `用 ${pending.replacement} 替换已隔离来源 ${pending.run_id}？`
          ) : pending.action === "dep" ? (
            <>
              Add predecessor <code>{pending.after}</code> to{" "}
              <code>{pending.run_id}</code>?
            </>
          ) : pending.action === "attach" ? (
            <>
              Bind <code>{pending.replacement}</code> to planned node{" "}
              <code>{pending.run_id}</code>? Dependencies and policy are
              preserved. This does not start a Run.
            </>
          ) : pending.action === "config" ? (
            `Set the maximum batch size to ${pending.max_pack_size}?`
          ) : pending.action === "plan" || pending.action === "add" ? (
            <>
              {pending.action === "plan"
                ? "Create a placeholder for"
                : "Queue existing Run"}{" "}
              <code>{pending.run_id}</code> at priority {pending.priority} ·{" "}
              {pending.no_pack ? "no_pack" : "packing allowed"}?
            </>
          ) : pending.action === "pause" ? (
            `Pause new departures? ${pending.reason}`
          ) : (
            "Resume the train? This does not grant dispatch approval."
          )}
        </p>
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            disabled={disabled}
            className="dashboard-primary"
            onClick={() => {
              review(undefined);
              apply(pending);
            }}
          >
            Confirm change
          </button>
          <button
            type="button"
            onClick={() => {
              review(undefined);
            }}
          >
            Cancel
          </button>
        </div>
      </section>
    );
  return (
    <fieldset disabled={disabled} className="min-w-0 space-y-3">
      <legend className="mb-2 font-semibold">Operations · 队列控制</legend>
      {!panel &&
        node &&
        node.status !== "landed" &&
        node.status !== "replaced" && (
          <>
            <button
              type="button"
              disabled={nodes.some((n) => n.after.includes(node.run_id))}
              onClick={() => {
                review({ action: "remove", run_id: node.run_id, revision });
              }}
            >
              出队
            </button>
            {node.status === "ejected" && (
              <>
                <label>
                  替换来源 ID
                  <input
                    value={run}
                    onChange={(e) => {
                      setRun(e.target.value);
                    }}
                  />
                </label>
                <button
                  type="button"
                  disabled={
                    !/^[a-f0-9]{32}$/.test(run) ||
                    nodes.some((n) => n.run_id === run)
                  }
                  onClick={() => {
                    review({
                      action: "replace",
                      run_id: node.run_id,
                      replacement: run,
                      revision,
                    });
                  }}
                >
                  替换已隔离来源
                </button>
              </>
            )}
          </>
        )}
      <div className="flex flex-wrap gap-1">
        {(
          [
            [undefined, "Control"],
            ["plan", "Plan node"],
            ["add", "Add Run"],
            ["config", "Policy"],
            ["attach", "Bind Run"],
          ] as const
        ).map(([action, label]) => (
          <button
            key={label}
            disabled={
              action === "attach" && selected?.lifecycle !== "not_created"
            }
            type="button"
            className="segment"
            aria-pressed={panel === action}
            onClick={() => {
              setPanel(action);
            }}
          >
            {label}
          </button>
        ))}
      </div>
      {panel === "config" ? (
        <>
          <label className="block">
            Maximum batch size
            <input
              className="block w-full"
              type="number"
              min={1}
              max={16}
              value={limit}
              onChange={(e) => {
                setLimit(e.currentTarget.value);
              }}
            />
          </label>
          <button
            type="button"
            disabled={
              !config ||
              !Number.isInteger(Number(limit)) ||
              Number(limit) < 1 ||
              Number(limit) > 16 ||
              Number(limit) === config.max_pack_size
            }
            onClick={() => {
              review({
                action: "config",
                revision,
                max_pack_size: Number(limit),
              });
            }}
          >
            Review limit
          </button>
        </>
      ) : panel ? (
        <>
          <p>
            {panel === "plan"
              ? "Reserve a node ID only. This does not start a Run."
              : "Register an existing delivery from this Profile. The server verifies its source."}
          </p>
          <label className="block">
            {panel === "plan" ? "Planned node ID" : "Source Run ID"}
            <input
              className="block w-full font-mono"
              placeholder="32 lowercase hex digits"
              maxLength={32}
              value={run}
              onChange={(e) => {
                setRun(e.currentTarget.value);
              }}
            />
          </label>
          {panel !== "attach" && (
            <>
              {" "}
              <label className="block">
                Priority (−100 to 100)
                <input
                  className="block w-full"
                  type="number"
                  min={-100}
                  max={100}
                  value={priority}
                  onChange={(e) => {
                    setPriority(e.currentTarget.value);
                  }}
                />
              </label>
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={solo}
                  onChange={(e) => {
                    setSolo(e.currentTarget.checked);
                  }}
                />
                no_pack · solo only
              </label>
            </>
          )}
          <button
            type="button"
            disabled={
              !/^[a-f0-9]{32}$/.test(run) ||
              nodes.some((n) => n.run_id === run) ||
              (panel !== "attach" &&
                (!priority ||
                  !Number.isInteger(Number(priority)) ||
                  Math.abs(Number(priority)) > 100))
            }
            onClick={() => {
              if (panel === "attach") {
                if (selected?.lifecycle === "not_created")
                  review({
                    action: "attach",
                    revision,
                    run_id: selected.run_id,
                    replacement: run,
                  });
                return;
              }
              review({
                action: panel,
                revision,
                run_id: run,
                priority: Number(priority),
                no_pack: solo,
              });
            }}
          >
            Review node
          </button>
        </>
      ) : (
        <>
          {paused ? (
            <button
              type="button"
              onClick={() => {
                review({ revision, action: "resume" });
              }}
            >
              Resume train
            </button>
          ) : (
            <div className="flex flex-wrap items-end gap-2">
              <label className="min-w-0 flex-1">
                Pause reason
                <input
                  className="block w-full"
                  disabled={disabled}
                  maxLength={300}
                  value={reason}
                  onChange={(e) => {
                    setReason(e.currentTarget.value);
                  }}
                />
              </label>
              <button
                type="button"
                disabled={disabled || !reason.trim()}
                onClick={() => {
                  review({ revision, action: "pause", reason: reason.trim() });
                }}
              >
                Pause train
              </button>
            </div>
          )}
          <label className="block">
            Predecessor for {node?.run_id.slice(0, 8) ?? "selected node"}
            <select
              className="block w-full font-mono text-xs"
              disabled={disabled || !editable || !options.length}
              value={after}
              onChange={(e) => {
                setAfter(e.currentTarget.value);
              }}
            >
              <option value="">Choose a Run</option>
              {options.map((n) => (
                <option key={n.run_id} value={n.run_id}>
                  {n.run_id}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            disabled={
              disabled || !editable || !options.some((n) => n.run_id === after)
            }
            onClick={() => {
              if (node)
                review({ revision, action: "dep", after, run_id: node.run_id });
            }}
          >
            Add dependency
          </button>
          <p className="text-xs text-slate-600">
            Only new edges are supported. Removing a Run is not an edge edit.
          </p>
        </>
      )}
    </fieldset>
  );
}
