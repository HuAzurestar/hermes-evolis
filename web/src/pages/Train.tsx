import { useState } from "react";
import { useQuery, useMutation } from "@tanstack/react-query";
import { WorkbenchShell } from "../WorkbenchShell.js";
import { dashboardMeta } from "../route.js";
import { Actions } from "./train/Actions.js";
import { Assembly } from "./train/Assembly.js";
import { Canvas, NodeInfo } from "./train/Graph.js";
import {
  snapshot,
  coherent,
  reconcile,
  submit,
  type Edit,
  type Send,
} from "./train/control.js";
import "./train/train.css";

type Props = { profile: string; root: string; send?: Send };
export default function Train(props: Props) {
  return <Desk key={props.profile} {...props} />;
}
function Desk({ profile, root, send }: Props) {
  const [id, select] = useState<string>();
  const [denied, deny] = useState(false);
  const csrf = dashboardMeta("csrf");
  const query = useQuery({
    queryKey: [profile, "train", "develop"],
    queryFn: ({ signal }) => snapshot(profile, signal),
    retry: false,
    staleTime: 0,
    refetchOnWindowFocus: false,
  });
  const { data, isFetching, isError } = query;
  const { graph, config } = data ?? {};
  const selected =
    graph?.dag.nodes.find((n) => n.run_id === id) ?? graph?.dag.nodes[0];
  const consistent = data && coherent(data);
  const readOnly = !send || !csrf || denied;
  const change = useMutation({
    retry: false,
    networkMode: "always",
    mutationFn: async (edit: Edit) => {
      if (
        !send ||
        readOnly ||
        !consistent ||
        isFetching ||
        isError ||
        edit.revision !== graph?.revision
      )
        throw new Error("Review current data first.");
      return reconcile(
        edit,
        () => submit(profile, csrf, send, edit),
        async () => {
          const result = await query.refetch({ throwOnError: true });
          if (!result.data) throw new Error("Readback unavailable");
          return result.data;
        },
      );
    },
    onSuccess: (result) => {
      if (result.denied) deny(true);
    },
  });
  const busy = isFetching || change.isPending;
  return (
    <div className="train-desk">
      <WorkbenchShell
        railLabel="Train status"
        contextLabel="Assembly and operations"
        rail={
          <>
            <div>
              <span className="text-xs font-semibold uppercase tracking-wider text-slate-600">
                {profile} / develop
              </span>
              <h1 className="mb-0">Merge train</h1>
            </div>
            {config && (
              <div>
                <strong
                  className={config.paused ? "train-warn" : "text-emerald-700"}
                >
                  {config.paused ? "Paused" : "Not paused"}
                </strong>{" "}
                · r{config.revision} · Batch limit {config.max_pack_size}
                {config.pause_reason && <p>{config.pause_reason}</p>}
              </div>
            )}
            <button
              type="button"
              disabled={busy}
              onClick={() => {
                change.reset();
                void query.refetch();
              }}
            >
              Refresh
            </button>
          </>
        }
        context={
          <>
            {change.isPending && (
              <p role="status">Checking the latest revision…</p>
            )}
            {change.data && (
              <p role="status" className="mb-3">
                {change.data.message}
              </p>
            )}
            {change.isError && (
              <p role="alert">Refresh and review the current revision.</p>
            )}
            {readOnly && (
              <p className="mb-3 text-slate-600">
                Read only · Operator access unavailable
              </p>
            )}
            {graph && (
              <Actions
                key={`${graph.revision}:${selected?.run_id ?? ""}:${query.dataUpdatedAt}`}
                graph={graph}
                selected={selected}
                disabled={busy || readOnly || !consistent || isError}
                apply={change.mutate}
              />
            )}
            <hr className="my-4 border-slate-200" />
            {data ? <Assembly {...data} /> : <p>Waiting for train data.</p>}
          </>
        }
      >
        {isError || (data && !consistent) ? (
          <p className="dashboard-alert mb-3" role="alert">
            Missing or inconsistent train data. Refresh before editing.{" "}
            {data &&
              Object.entries(data)
                .map(
                  ([name, value]) =>
                    `${name}: ${value ? `r${value.revision}` : "unavailable"}`,
                )
                .join(" · ")}
          </p>
        ) : null}
        <section className="dashboard-panel">
          <h2>Run dependencies</h2>
          {graph ? (
            <>
              <Canvas graph={graph} selected={selected} select={select} />
              {selected && <NodeInfo node={selected} root={root} />}
            </>
          ) : (
            <p role="status">
              {busy ? "Loading dependencies…" : "Graph unavailable"}
            </p>
          )}
        </section>
      </WorkbenchShell>
    </div>
  );
}
