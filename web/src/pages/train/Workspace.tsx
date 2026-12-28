import { previewGraph } from "./client.js";
import { useQuery, queryOptions } from "@tanstack/react-query";
import { Desk } from "./Desk.js";
import type { Edit, Graph, Snapshot } from "./types.js";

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
export function bindTrain({ snapshot, coherent }: Client) {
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
  function Workspace({ profile, root }: Props) {
    const { data: preview } = useQuery<Graph | null>({
      queryKey: previewKey(profile),
      enabled: false,
    });
    const query = useQuery(trainQuery(profile));
    const { data, isFetching, isError } = query;

    const graph = data ? data.graph : isFetching ? preview : undefined;

    const consistent = !isError && !!data && coherent(data);
    return (
      <Desk
        profile={profile}
        root={root}
        graph={graph}
        data={data}
        consistent={consistent}
        busy={isFetching}
        readOnly
        reload={() => {
          void query.refetch();
        }}
        status={!data && isFetching && <p role="status">正在读取列车…</p>}
      />
    );
  }
  return { Train, trainQuery, trainPreview };
}
