import { useInfiniteQuery } from "@tanstack/react-query";
import { useVirtualizer } from "@tanstack/react-virtual";
import { useMemo, useRef, useState } from "react";
import type { components } from "../api.js";
import { getEvents, getTree } from "../api/client.js";
import {
  IndexUnavailable,
  ReadError,
  indexUnavailable,
  Timestamp,
  buttonClass,
} from "./readViews.js";

type Schema = components["schemas"];
export type View = "tree" | "events";
type Row = {
  id: string;
  depth: number;
  label: string;
  occurredAt: string;
  detail: string | null;
  task: string | null;
  context: string | null;
};

function treeRows(nodes: Schema["TrajectoryNode"][]): Row[] {
  const depths = new Map<string, number>();
  return nodes.flatMap((node) => {
    if (depths.has(node.node_id)) return [];
    const parentDepth =
      node.parent_id === null ? undefined : depths.get(node.parent_id);
    const depth = parentDepth === undefined ? 0 : parentDepth + 1;
    depths.set(node.node_id, depth);
    return [
      {
        id: node.node_id,
        depth,
        label: node.label,
        occurredAt: node.occurred_at,
        detail: node.narration,
        task: node.task_name,
        context: node.parent_id === null ? null : `Parent: ${node.parent_id}`,
      },
    ];
  });
}

function eventRows(events: Schema["TrajectoryEvent"][]): Row[] {
  const seen = new Set<string>();
  let lastGroup: string | null = null;
  return events.flatMap((event) => {
    if (seen.has(event.event_id)) return [];
    seen.add(event.event_id);
    const group = event.turn_group ?? null;
    const startsTurn = group !== null && group !== lastGroup;
    lastGroup = group;
    return [
      ...(startsTurn
        ? [
            {
              id: `header-${event.event_id}`,
              depth: 0,
              label: "Turn",
              occurredAt: event.occurred_at,
              detail: null,
              task: event.task_name,
              context: null,
            },
          ]
        : []),
      {
        id: event.event_id,
        depth: group === null ? 0 : 1,
        label: event.summary ?? "Recorded event",
        occurredAt: event.occurred_at,
        detail: event.model ?? event.tool ?? null,
        task: event.task_name,
        context: [
          event.track,
          event.kind,
          event.outcome,
          event.provider,
          event.model,
          event.tool,
          event.duration_ms != null ? `${event.duration_ms} ms` : null,
          event.input_tokens != null
            ? `${event.input_tokens} input tokens`
            : null,
          event.output_tokens != null
            ? `${event.output_tokens} output tokens`
            : null,
        ]
          .filter(Boolean)
          .join(" · "),
      },
    ];
  });
}

function VirtualRows({ rows, view }: { rows: Row[]; view: View }) {
  const viewport = useRef<HTMLDivElement>(null);
  const [selected, setSelected] = useState<string>();
  const rowHeight = 56;
  // The virtualizer tracks scrolling outside React's memoization model.
  // eslint-disable-next-line react-hooks/incompatible-library
  const virtualizer = useVirtualizer({
    count: rows.length,
    getScrollElement: () => viewport.current,
    estimateSize: () => rowHeight,
    getItemKey: (index) => rows[index]?.id ?? index,
    overscan: 6,
  });
  const inspected = rows.find((row) => row.id === selected);
  const label = view === "tree" ? "Narrated nodes" : "Redacted events";
  return (
    <>
      <p className="text-sm" role="status">
        {rows.length} {view === "tree" ? "nodes" : "events"} loaded.
      </p>
      {/* Keyboard users need a focusable viewport to scroll beyond the mounted rows. */}
      <div
        ref={viewport}
        className="h-[min(55vh,30rem)] overflow-auto rounded border border-slate-500/40"
        role="region"
        aria-label={label}
        // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex
        tabIndex={0}
      >
        <ol
          className="relative m-0 list-none p-0"
          style={{ height: virtualizer.getTotalSize() }}
        >
          {virtualizer.getVirtualItems().map((item) => {
            const row = rows[item.index];

            return (
              <li
                key={item.key}
                aria-posinset={item.index + 1}
                aria-setsize={rows.length}
                className="absolute inset-x-0 top-0 border-b border-slate-500/25"
                style={{
                  transform: `translateY(${String(item.start)}px)`,
                  height: rowHeight,
                }}
              >
                <button
                  type="button"
                  aria-pressed={row.id === selected}
                  onClick={() => {
                    setSelected((current) =>
                      current === row.id ? undefined : row.id,
                    );
                  }}
                  className="grid h-full w-full content-center text-left text-sm hover:bg-slate-500/10 focus-visible:outline focus-visible:-outline-offset-2"
                  style={{
                    paddingInlineStart: 12 + Math.min(row.depth, 12) * 12,
                    paddingInlineEnd: 12,
                  }}
                >
                  <span className="truncate font-medium">{row.label}</span>
                  <span className="truncate">
                    <Timestamp value={row.occurredAt} />
                    {row.task && ` · ${row.task}`}
                    {row.detail && ` · ${row.detail}`}
                  </span>
                </button>
              </li>
            );
          })}
        </ol>
      </div>
      {inspected && (
        <section
          aria-label="Selected trajectory entry"
          className="rounded border border-slate-500/40 p-3 text-sm"
        >
          <h3 className="font-semibold">{inspected.label}</h3>
          <p>
            <Timestamp value={inspected.occurredAt} />
            {inspected.task && ` · ${inspected.task}`}
          </p>
          {inspected.context && (
            <p className="break-all">{inspected.context}</p>
          )}
          {inspected.detail && (
            <p className="whitespace-pre-wrap break-words">
              {inspected.detail}
            </p>
          )}
        </section>
      )}
    </>
  );
}

const trajectoryRetry = { cancelRefetch: false };

export function Trajectory({
  profile,
  runId,
  view,
}: {
  profile: string;
  runId: string;
  view: View;
}) {
  const tree = useInfiniteQuery({
    queryKey: [profile, "trajectory", runId, "tree"],
    enabled: view === "tree",
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) => getTree(profile, runId, pageParam),
    refetchInterval: ({ state }) =>
      indexUnavailable(state.error) ? 3000 : false,
    getNextPageParam: (last, _pages, _cursor, used) =>
      last.next_cursor !== null && !used.includes(last.next_cursor)
        ? last.next_cursor
        : undefined,
  });
  const events = useInfiniteQuery({
    queryKey: [profile, "trajectory", runId, "events"],
    enabled: view === "events",
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) => getEvents(profile, runId, pageParam),
    refetchInterval: ({ state }) =>
      indexUnavailable(state.error) ? 3000 : false,
    getNextPageParam: (last, _pages, _cursor, used) =>
      last.next_cursor !== null && !used.includes(last.next_cursor)
        ? last.next_cursor
        : undefined,
  });
  const query = view === "tree" ? tree : events;
  const rows = useMemo(
    () =>
      view === "tree"
        ? treeRows(tree.data?.pages.flatMap((page) => page.items) ?? [])
        : eventRows(events.data?.pages.flatMap((page) => page.items) ?? []),
    [view, tree.data, events.data],
  );
  const more = () => {
    void query.fetchNextPage(trajectoryRetry);
  };
  return (
    <div className="space-y-2">
      {query.isPending && <p role="status">Loading trajectory…</p>}
      {indexUnavailable(query.error) && <IndexUnavailable />}
      {query.isError && !indexUnavailable(query.error) && (
        <ReadError
          message={
            query.isFetchNextPageError
              ? "Could not load more trajectory entries."
              : "Could not load trajectory."
          }
          retry={
            query.isFetchNextPageError
              ? more
              : () => {
                  void query.refetch();
                }
          }
        />
      )}
      {query.data && rows.length === 0 && <p>No trajectory entries.</p>}
      {rows.length > 0 && <VirtualRows key={view} rows={rows} view={view} />}
      {query.hasNextPage && !query.isFetchNextPageError && (
        <button
          className={buttonClass}
          type="button"
          disabled={query.isFetching}
          onClick={more}
        >
          {query.isFetchingNextPage ? "Loading more…" : "Load more"}
        </button>
      )}
    </div>
  );
}
