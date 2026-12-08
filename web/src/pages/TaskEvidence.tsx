import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import type { components } from "../api.js";
import { getEvidencePreview, getRunTask } from "../api/client.js";
import { buttonClass, linkClass, ReadError } from "./readViews.js";

interface TaskProps {
  profile: string;
  runId: string;
  task: string;
}

type Reference = components["schemas"]["TaskEvidence"];

function EvidenceFile({
  profile,
  runId,
  task,
  item,
}: TaskProps & { item: Reference }) {
  const [open, setOpen] = useState(false);
  const result = useQuery({
    queryKey: [profile, "run", runId, "task", task, item.source, item.name],
    queryFn: () =>
      getEvidencePreview(profile, runId, task, {
        name: item.name,
        source: item.source,
      }),
    enabled: open,
  });
  return (
    <>
      <button
        type="button"
        className={buttonClass}
        aria-expanded={open}
        onClick={() => {
          setOpen(!open);
        }}
      >
        {open ? "Hide preview" : `Preview ${item.name}`}
      </button>
      {open && result.isPending && <p role="status">Loading evidence…</p>}
      {open && result.isError && (
        <ReadError
          message="Could not load evidence."
          retry={() => {
            void result.refetch();
          }}
        />
      )}
      {open && result.data && (
        <>
          {result.data.text === null ? (
            <p>No UTF-8 text preview.</p>
          ) : (
            <pre className="whitespace-pre-wrap break-all">
              {result.data.text}
            </pre>
          )}
          {result.data.truncated && <p>Preview limited to the first 64 KiB.</p>}
        </>
      )}
    </>
  );
}

function externalUrl(value: string | null): string | undefined {
  if (!value) return;
  try {
    const url = new URL(value);
    if (
      (url.protocol === "https:" || url.protocol === "http:") &&
      !url.username &&
      !url.password
    )
      return url.href;
  } catch {
    return;
  }
}

export function TaskEvidence(props: TaskProps) {
  const { profile, runId, task } = props;
  const [open, setOpen] = useState(false);
  const result = useQuery({
    queryKey: [profile, "run", runId, "task", task],
    queryFn: () => getRunTask(profile, runId, task),
    enabled: open,
  });
  return (
    <details
      onToggle={(event) => {
        setOpen(event.currentTarget.open);
      }}
    >
      <summary className="cursor-pointer">Task details and evidence</summary>
      {open && result.isPending && <p role="status">Loading task…</p>}
      {open && result.isError && (
        <ReadError
          message="Could not load task."
          retry={() => {
            void result.refetch();
          }}
        />
      )}
      {open && result.data && (
        <div>
          <p>Run revision {result.data.revision}</p>
          {result.data.submission_revision !== null && (
            <p>Submitted at revision {result.data.submission_revision}</p>
          )}
          {result.data.evidence.length === 0 ? (
            <p>No evidence recorded.</p>
          ) : (
            <ul className="space-y-2">
              {result.data.evidence.map((item) => {
                const url = externalUrl(item.url);
                return (
                  <li key={`${item.source}:${item.name}`}>
                    <p className="break-all">
                      {item.name} ({item.source})
                    </p>
                    {item.kind === "file" && (
                      <EvidenceFile {...props} item={item} />
                    )}
                    {item.kind === "url" && url && (
                      <a
                        className={linkClass}
                        href={url}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        Open evidence link
                      </a>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      )}
    </details>
  );
}
