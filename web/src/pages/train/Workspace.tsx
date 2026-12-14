import { previewGraph } from "./client.js";
import { useState } from "react";
import { useQuery, useMutation, queryOptions } from "@tanstack/react-query";
import { Desk } from "./Desk.js";
import { dashboardMeta } from "../../route.js";
import { Simulation } from "./Simulation.js";
import type { Edit, Graph, Snapshot } from "./types.js";

// Inject the existing #229 HTTP boundary, never a write capability into Simulation.
type Receipt = number | "conflict" | "unavailable" | null;
type Client = {
  snapshot: (
    profile: string,
    signal?: AbortSignal,
    preview?: (graph: Graph) => void,
  ) => Promise<Snapshot>;
  coherent: (data: Snapshot) => boolean;
  submit?: (profile: string, csrf: string, edit: Edit) => Promise<Receipt>;
  reconcile: (
    edit: Edit,
    write: () => Promise<Receipt>,
    refresh: () => Promise<Snapshot>,
  ) => Promise<{ message: string; denied: boolean }>;
};
export function bindTrain({ snapshot, coherent, submit, reconcile }: Client) {
  type Props = { profile: string; root: string };
  const previewKey = (profile: string) =>
    [profile, "train", "develop", "preview"] as const;
  function trainPreview(profile: string) {
    return queryOptions({
      queryKey: previewKey(profile),
      queryFn: ({ signal }) => previewGraph(profile, signal),
      retry: false,
      staleTime: 5000,
      gcTime: 10000,
    });
  }
  function trainQuery(profile: string) {
    return queryOptions({
      queryKey: [profile, "train", "develop"],
      // A pointer prefetch can own the in-flight request before the desk mounts.
      // Share the read-only first projection with the mounting observer, never with writes.
      queryFn: ({ signal, client }) => {
        const key = previewKey(profile);
        // A warm graph is only a read-only placeholder. Revalidate all four
        // views on entry and never attach a plan or controls to the placeholder.
        const warm = client.getQueryState(key);
        if (warm?.data && Date.now() - warm.dataUpdatedAt < 5000)
          return snapshot(profile, signal);
        client.setQueryData<Graph | null>(key, null);
        if (client.getQueryData([profile, "train", "develop"]))
          return snapshot(profile, signal);
        return snapshot(profile, signal, (graph) => {
          if (!signal.aborted) client.setQueryData(key, graph);
        });
      },
      retry: false,
      staleTime: 1000,
      refetchOnWindowFocus: false,
    });
  }
  function Train(props: Props) {
    return <Workspace key={props.profile} {...props} />;
  }
  function Workspace(props: Props) {
    const [sim, setSim] = useState(false);
    const [denied, deny] = useState(false);
    if (sim)
      return (
        <Simulation
          exit={() => {
            setSim(false);
          }}
        />
      );
    return (
      <Live
        {...props}
        denied={denied}
        deny={deny}
        demo={() => {
          setSim(true);
        }}
      />
    );
  }
  function Live({
    profile,
    root,
    denied,
    deny,
    demo,
  }: Props & {
    denied: boolean;
    deny: (v: boolean) => void;
    demo: () => void;
  }) {
    const { data: preview } = useQuery<Graph | null>({
      queryKey: previewKey(profile),
      enabled: false,
    });
    const csrf = dashboardMeta("csrf");
    const query = useQuery(trainQuery(profile));
    const { data, isFetching, isError } = query;

    const graph = data ? data.graph : isFetching ? preview : undefined;

    const consistent = !isError && !!data && coherent(data);
    const readOnly = !csrf || denied || !submit;
    const change = useMutation({
      retry: false,
      networkMode: "always",
      mutationFn: async (edit: Edit) => {
        if (
          readOnly ||
          !consistent ||
          isFetching ||
          edit.revision !== graph?.revision
        )
          throw new Error("Review current data first.");
        return reconcile(
          edit,
          () => submit(profile, csrf, edit),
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
      <Desk
        profile={profile}
        root={root}
        graph={graph}
        data={data}
        consistent={consistent}
        busy={busy}
        readOnly={readOnly}
        apply={change.mutate}
        demo={demo}
        reload={() => {
          change.reset();
          void query.refetch();
        }}
        status={
          <>
            {change.isPending && <p role="status">正在核对最新版本…</p>}
            {change.data && <p role="status">{change.data.message}</p>}
            {change.isError && <p role="alert">请刷新并核对当前版本。</p>}
          </>
        }
      />
    );
  }
  return { Train, trainQuery, trainPreview };
}
