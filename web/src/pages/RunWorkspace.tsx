import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import type { components } from "../api.js";
import {
  downloadBlobPart,
  getBlobPreview,
  getRunMilestones,
  listRunsLite,
} from "../api/client.js";
import { Disclosure } from "../Disclosure.js";
import { dashboardMeta } from "../route.js";
import {
  Activity,
  IndexUnavailable,
  Timestamp,
  indexUnavailable,
  linkClass,
} from "./readViews.js";

type Schema = components["schemas"];
const stages = [
  "claim",
  "attempt",
  "success",
  "fail",
  "revise",
  "blocked",
] as const;

export function RunRail({
  profile,
  root,
  runId,
}: {
  profile: string;
  root: string;
  runId: string;
}) {
  const query = useInfiniteQuery({
    queryKey: [profile, "runs", "rail"],
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) =>
      listRunsLite(profile, { cursor: pageParam, limit: 20 }),
    getNextPageParam: (page, _, _param, used) =>
      page.next_cursor && !used.includes(page.next_cursor)
        ? page.next_cursor
        : undefined,
    refetchInterval: ({ state }) =>
      indexUnavailable(state.error) ? 3000 : false,
  });
  const rows = new Map(
    query.data?.pages.flatMap((page) =>
      page.items.map((row) => [row.run_id, row] as const),
    ),
  );
  return (
    <nav aria-label="Switch Run" className="space-y-2">
      <a className={linkClass} href={`${root}/runs`}>
        Back to runs
      </a>
      {query.isPending && <p role="status">Loading recent Runs…</p>}
      {indexUnavailable(query.error) ? (
        <IndexUnavailable />
      ) : (
        query.isError && <p role="alert">Recent Runs are unavailable.</p>
      )}
      {query.data && !query.data.pages[0]?.complete && (
        <p>Run index is incomplete.</p>
      )}
      <ul className="space-y-2">
        {[...rows.values()].map((row) => (
          <li key={row.run_id}>
            <a
              className="block rounded border border-slate-200 p-2"
              aria-current={row.run_id === runId ? "page" : undefined}
              href={`${root}/runs/${row.run_id}`}
            >
              <span className="block">
                {row.workflow_id} · {row.run_id.slice(0, 8)}
              </span>
              <small>
                {row.current_task ?? "No current task"} ·{" "}
                <Activity value={row.activity} />
              </small>
            </a>
          </li>
        ))}
      </ul>
      {query.hasNextPage && (
        <button
          type="button"
          disabled={query.isFetching}
          onClick={() => {
            void query.fetchNextPage();
          }}
        >
          More Runs
        </button>
      )}
    </nav>
  );
}

export function Milestones({
  profile,
  runId,
}: {
  profile: string;
  runId: string;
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
      {query.isSuccess && rows.size === 0 && (
        <p>No milestones for this stage.</p>
      )}
      <ol className="space-y-2">
        {[...rows.values()].map((row) => (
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
