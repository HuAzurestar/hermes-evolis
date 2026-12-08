import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import type { components } from "../api.js";
import { getFeedbackHistory, submitRunAction } from "../api/client.js";
import { buttonClass } from "./readViews.js";

const labels = [
  "pass",
  "ui_quality",
  "prompt_drift",
  "guide_mismatch",
  "env_failure",
] as const satisfies readonly components["schemas"]["FeedbackRequest"]["label"][];

interface Props {
  profile: string;
  runId: string;
  csrf: string;
  tasks: string[];
}

export function FeedbackForm({ profile, runId, csrf, tasks }: Props) {
  const [label, setLabel] = useState<(typeof labels)[number]>("pass");
  const [note, setNote] = useState("");
  const [task, setTask] = useState("");
  const [open, setOpen] = useState(false);
  const queryClient = useQueryClient();
  const key = [profile, "rsi-feedback", runId];
  const history = useQuery({
    queryKey: [...key, task],
    queryFn: () => getFeedbackHistory(profile, runId, task),
    enabled: open,
  });
  const save = useMutation({
    retry: false,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: key }),
    mutationFn: () =>
      submitRunAction(
        profile,
        runId,
        "rsi/feedback",
        { label, note, task: task || null },
        csrf,
      ),
  });
  return (
    <details
      onToggle={(event) => {
        setOpen(event.currentTarget.open);
      }}
    >
      <summary className="cursor-pointer">RSI feedback</summary>
      <form
        className="flex flex-wrap items-end gap-3"
        onSubmit={(event) => {
          event.preventDefault();
          if (!save.isPending) save.mutate();
        }}
      >
        <label className="grid gap-1">
          Feedback label
          <select
            value={label}
            onChange={(event) => {
              const selected = labels.find(
                (item) => item === event.currentTarget.value,
              );
              if (selected) setLabel(selected);
            }}
          >
            {labels.map((item) => (
              <option key={item}>{item}</option>
            ))}
          </select>
        </label>
        <label className="grid gap-1">
          Feedback target
          <select
            value={task}
            onChange={(event) => {
              setTask(event.currentTarget.value);
            }}
          >
            <option value="">Run</option>
            {tasks.map((item) => (
              <option key={item}>{item}</option>
            ))}
          </select>
        </label>
        <label className="grid gap-1">
          Feedback note (optional)
          <input
            maxLength={240}
            value={note}
            onChange={(event) => {
              setNote(event.currentTarget.value);
            }}
          />
        </label>
        <button className={buttonClass} disabled={save.isPending} type="submit">
          Save feedback
        </button>
      </form>
      <p className="text-sm">
        Notes are stored locally. Do not include credentials.
      </p>
      {save.isSuccess && <p role="status">Feedback recorded.</p>}
      {save.isError && <p role="alert">{save.error.message}</p>}
      {open && history.isError && (
        <p role="alert">Feedback history is unavailable.</p>
      )}
      {open &&
        history.data &&
        (history.data.entries.length ? (
          <ul aria-label="Recent feedback">
            {history.data.entries.map(
              ({ event_id, label: entryLabel, note: entryNote }) => (
                <li key={event_id}>
                  <strong>{entryLabel}</strong>
                  {entryNote && ` — ${entryNote}`}
                </li>
              ),
            )}
          </ul>
        ) : (
          <p>No feedback recorded for this target.</p>
        ))}
    </details>
  );
}
