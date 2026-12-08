import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { getBenchmark } from "../api/client.js";
import { buttonClass, ReadError } from "./readViews.js";

interface Props {
  profile: string;
  runId: string;
  tasks: string[];
}

function download(text: string) {
  const url = URL.createObjectURL(
    new Blob([text, "\n"], { type: "application/json" }),
  );
  const link = document.createElement("a");
  link.href = url;
  link.download = "evolis-benchmark.json";
  link.click();
  window.setTimeout(() => {
    URL.revokeObjectURL(url);
  }, 1000);
}

export function BenchmarkPreview({ profile, runId, tasks }: Props) {
  const [open, setOpen] = useState(false);
  const [selection, setSelection] = useState<"failed" | "rework" | "run">(
    "failed",
  );
  const [task, setTask] = useState("");
  const result = useQuery({
    queryKey: [profile, "trajectory", runId, "benchmark", selection, task],
    queryFn: () =>
      getBenchmark(profile, runId, { selection, ...(task && { task }) }),
    enabled: open,
  });
  const text = result.data && JSON.stringify(result.data.artifact, null, 2);
  return (
    <details
      onToggle={(event) => {
        setOpen(event.currentTarget.open);
      }}
    >
      <summary className="cursor-pointer">RSI benchmark</summary>
      <div className="flex flex-wrap gap-3">
        <label>
          Benchmark selection{" "}
          <select
            value={selection}
            onChange={(event) => {
              const value = event.currentTarget.value;
              if (value === "failed" || value === "rework" || value === "run")
                setSelection(value);
            }}
          >
            <option value="failed">Failed cases</option>
            <option value="rework">Rework cases</option>
            <option value="run">All observed cases</option>
          </select>
        </label>
        <label>
          Benchmark target{" "}
          <select
            value={task}
            onChange={(event) => {
              setTask(event.currentTarget.value);
            }}
          >
            <option value="">Run</option>
            {tasks.map((name) => (
              <option key={name}>{name}</option>
            ))}
          </select>
        </label>
      </div>
      {open && result.isPending && <p role="status">Loading benchmark…</p>}
      {open && result.isError && (
        <ReadError
          message="Could not load benchmark."
          retry={() => {
            void result.refetch();
          }}
        />
      )}
      {open && text !== undefined && (
        <>
          <button
            className={buttonClass}
            type="button"
            onClick={() => {
              download(text);
            }}
          >
            Download benchmark JSON
          </button>
          <pre
            className="max-h-96 overflow-auto text-sm"
            aria-label="Benchmark JSON"
          >
            {text}
          </pre>
        </>
      )}
    </details>
  );
}
