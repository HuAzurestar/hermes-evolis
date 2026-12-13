import { useState } from "react";
import type { Edit, Graph, Node } from "./control.js";

export function Actions({
  graph,
  selected,
  disabled,
  apply,
}: {
  graph: Graph;
  selected?: Node;
  disabled: boolean;
  apply: (edit: Edit) => void;
}) {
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
          {pending.action === "dep" ? (
            <>
              Add predecessor <code>{pending.after}</code> to{" "}
              <code>{pending.run_id}</code>?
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
      <legend className="mb-2 font-semibold">Operations</legend>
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
    </fieldset>
  );
}
