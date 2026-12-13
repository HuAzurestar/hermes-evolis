import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { useLayoutEffect, useRef, useState } from "react";
import { RunAttention } from "./RunAttention.js";
import { RunHeading } from "./RunHeading.js";
import { OpenSession } from "./OpenSession.js";
import { useRunWorkset, worksetRows, worksetSearch } from "./RunWorkset.js";
import type { components } from "../api.js";
import {
  downloadBlobPart,
  getBlobPreview,
  getRunMilestones,
} from "../api/client.js";
import { Disclosure } from "../Disclosure.js";
import { dashboardMeta } from "../route.js";
import { Timestamp, linkClass } from "./readViews.js";

type Schema = components["schemas"];
const stages = [
  "claim",
  "attempt",
  "success",
  "fail",
  "revise",
  "blocked",
] as const;

const railScroll = new Map<string, number>();

export function RunRail({
  profile,
  root,
  runId,
  showSessions,
  liveRun,
}: {
  profile: string;
  root: string;
  runId: string;
  showSessions: boolean;
  liveRun: Schema["RunDetail"] | null;
}) {
  const search = worksetSearch(window.location.search);
  const back = new URLSearchParams(search);
  back.set("selected", runId);
  const query = useRunWorkset(profile, search, true);
  const rows = worksetRows(query.data?.pages);
  const list = useRef<HTMLUListElement>(null);
  const key = `${root}${search}`;
  const hasRows = rows.length > 0;
  useLayoutEffect(() => {
    if (hasRows && list.current)
      list.current.scrollTop = railScroll.get(key) ?? 0;
  }, [key, hasRows]);
  return (
    <nav aria-label="Switch Run" className="space-y-2">
      <a className={linkClass} href={`${root}/runs?${back}`}>
        Back to runs
      </a>
      {query.isPending && <p role="status">Loading Run workset…</p>}
      {query.isError && <p role="alert">Run workset could not be loaded.</p>}
      {query.isSuccess && !rows.some((row) => row.run_id === runId) && (
        <p>Current Run is outside the loaded workset.</p>
      )}
      <ul
        ref={list}
        className="max-h-[65vh] space-y-2 overflow-y-auto"
        onScroll={(event) => {
          railScroll.set(key, event.currentTarget.scrollTop);
        }}
      >
        {rows.map((summary) => {
          const selected = summary.run_id === runId;
          const row = selected && liveRun ? liveRun : summary;
          return (
            <li
              key={row.run_id}
              className="rounded border border-slate-200 p-2"
            >
              <RunHeading
                run={row}
                href={`${root}/runs/${encodeURIComponent(row.run_id)}${search}`}
                current={row.run_id === runId}
              />
              <RunAttention run={row} compact />
              {showSessions && (!selected || liveRun) && (
                <OpenSession {...row} profile={profile} compact />
              )}
            </li>
          );
        })}
      </ul>
      {query.hasNextPage && (
        <button
          type="button"
          disabled={query.isFetching}
          onClick={() => {
            void query.fetchNextPage({ cancelRefetch: false });
          }}
        >
          {query.isFetchNextPageError ? "Retry Run page" : "More Runs"}
        </button>
      )}
    </nav>
  );
}

export function Milestones({
  task,
  profile,
  runId,
}: {
  profile: string;
  runId: string;
  task?: string;
}) {
  const [stage, setStage] = useState<(typeof stages)[number]>();
  const query = useInfiniteQuery({
    queryKey: [profile, "run", runId, "milestones", stage ?? "all"],
    initialPageParam: undefined as number | undefined,
    queryFn: ({ pageParam }) =>
      getRunMilestones(profile, runId, { stage, before_revision: pageParam }),
    getNextPageParam: (page, _, _param, used) =>
      page.next_before_revision !== null &&
      !used.includes(page.next_before_revision)
        ? page.next_before_revision
        : undefined,
  });
  const rows = new Map(
    query.data?.pages.flatMap((page) =>
      page.items.map((row) => [row.revision, row] as const),
    ),
  );
  const visible = [...rows.values()].filter(
    (row) => !task || row.task_name === task,
  );
  return (
    <section className="space-y-2" aria-label="Checkout milestones">
      <h2>Checkout milestones</h2>
      <label className="grid gap-1">
        Checkout stage
        <select
          value={stage ?? ""}
          onChange={(event) => {
            setStage(stages.find((value) => value === event.target.value));
          }}
        >
          <option value="">All stages</option>
          {stages.map((stage) => (
            <option key={stage}>{stage}</option>
          ))}
        </select>
      </label>
      {query.isPending && <p role="status">Loading milestones…</p>}
      {query.isError && <p role="alert">Milestones unavailable.</p>}
      {query.isSuccess && visible.length === 0 && (
        <p>No matching milestones on loaded pages.</p>
      )}
      <ol className="space-y-2">
        {visible.map((row) => (
          <li className="border-t border-slate-200 pt-2" key={row.revision}>
            <strong>{row.stage}</strong> · {row.task_name} · r{row.revision}
            <br />
            <small>
              <Timestamp value={row.observed_at} />
              {!row.accepted ? " · Not accepted" : ""}
            </small>
          </li>
        ))}
      </ol>
      {query.hasNextPage && (
        <button
          type="button"
          disabled={query.isFetching}
          onClick={() => {
            void query.fetchNextPage();
          }}
        >
          Older milestones
        </button>
      )}
    </section>
  );
}

function BlobPreview({
  profile,
  runId,
  item,
}: {
  profile: string;
  runId: string;
  item: Schema["BlobRef"];
}) {
  const result = useQuery({
    queryKey: [profile, "run", runId, "blob", item.blob_id],
    queryFn: () => getBlobPreview(profile, runId, item.blob_id),
  });
  const [offset, setOffset] = useState(0);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [finished, setFinished] = useState(false);
  const length = Math.min(1024 * 1024, item.byte_size - offset);
  async function download() {
    setBusy(true);
    setMessage("");
    try {
      const file = await downloadBlobPart(
        profile,
        runId,
        item.blob_id,
        offset,
        length,
      );
      const url = URL.createObjectURL(file);
      try {
        const link = document.createElement("a");
        link.href = url;
        link.download = `${item.blob_id}${item.byte_size > length ? `.part-${String(offset)}` : ""}`;
        link.click();
      } finally {
        window.setTimeout(() => {
          URL.revokeObjectURL(url);
        }, 1000);
      }
      setOffset(offset + length);
      setFinished(offset + length === item.byte_size);
      setMessage("Download requested.");
    } catch {
      setMessage("Could not download this byte range.");
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="space-y-2">
      {result.isPending && <p role="status">Loading bounded preview…</p>}
      {result.isError && <p role="alert">Preview unavailable.</p>}
      {result.data && (
        <>
          {result.data.preview_head ? (
            <pre className="whitespace-pre-wrap wrap-anywhere">
              {result.data.preview_head}
            </pre>
          ) : (
            <p>No inline text preview.</p>
          )}
          {result.data.truncated && <p>Preview is truncated.</p>}
        </>
      )}
      {dashboardMeta("csrf") &&
        result.data &&
        item.uri.startsWith("local://") &&
        !finished && (
          <button
            type="button"
            disabled={busy}
            onClick={() => {
              void download();
            }}
          >
            {item.byte_size <= length
              ? "Download original"
              : `Download ${offset.toLocaleString()}–${(offset + length - 1).toLocaleString()} (byte range)`}
          </button>
        )}
      {message && <p role="status">{message}</p>}
    </div>
  );
}

export function BlobEvidence({
  profile,
  runId,
  items,
  truncated,
}: {
  profile: string;
  runId: string;
  items: Schema["BlobRef"][];
  truncated: boolean;
}) {
  return (
    <section aria-label="Registered evidence" className="space-y-2">
      <h2>Registered evidence</h2>
      {truncated && <p>Only a bounded set of references is shown.</p>}
      {items.length === 0 && <p>No registered blobs.</p>}
      {items.map((item) => (
        <div key={item.blob_id} className="dashboard-panel space-y-2">
          <p>
            {item.mime} · {item.byte_size.toLocaleString()} bytes ·{" "}
            <code>{item.blob_id.slice(0, 8)}</code>
          </p>
          <Disclosure title="Preview evidence">
            <BlobPreview profile={profile} runId={runId} item={item} />
          </Disclosure>
        </div>
      ))}
    </section>
  );
}
