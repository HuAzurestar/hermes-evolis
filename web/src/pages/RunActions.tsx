import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { getRunActions, submitRunAction } from "../api/client.js";
import { buttonClass, ReadError } from "./readViews.js";

interface Props {
  profile: string;
  runId: string;
  csrf: string;
  recoveryOnly?: boolean;
  revision?: number;
}

type Action =
  | "wake"
  | "retry-ready"
  | "cancel"
  | "interaction-recover"
  | "pause"
  | "resume";

export function RunActions({
  profile,
  runId,
  csrf,
  revision,
  recoveryOnly = false,
}: Props) {
  const client = useQueryClient();
  const [execution, setExecution] = useState<{
    action: "pause" | "resume";
    revision: number;
  } | null>(null);
  const [confirmCancel, setConfirmCancel] = useState<number | null>(null);
  const [confirmRecovery, setConfirmRecovery] = useState<number | null>(null);
  const [reason, setReason] = useState("");
  const [pruneWorktree, setPruneWorktree] = useState(false);
  const options = useQuery({
    queryKey: [profile, "run", runId, "actions"],
    refetchOnMount: revision === undefined ? true : "always",
    queryFn: () => getRunActions(profile, runId),
  });
  const mutation = useMutation({
    retry: false,
    mutationFn: async (action: Action) => {
      if (
        !options.data ||
        options.isFetching ||
        options.isError ||
        (revision !== undefined && revision !== options.data.expected_revision)
      )
        throw new Error("Run actions are unavailable.");
      const { expected_revision, recovery } = options.data;
      switch (action) {
        case "cancel":
          if (confirmCancel !== expected_revision)
            throw new Error("Confirm cancellation for the current revision.");
          return submitRunAction(
            profile,
            runId,
            action,
            {
              expected_revision,
              confirm: "cancel",
              prune_worktree: pruneWorktree,
              reason,
            },
            csrf,
          );
        case "interaction-recover":
          if (!recovery || confirmRecovery !== expected_revision)
            throw new Error("This interaction is no longer recoverable.");
          return submitRunAction(profile, runId, action, recovery, csrf);
        case "pause":
        case "resume":
          if (
            execution?.action !== action ||
            execution.revision !== expected_revision
          )
            throw new Error(
              "Confirm execution control for the current revision.",
            );
          return submitRunAction(
            profile,
            runId,
            action,
            { expected_revision },
            csrf,
          );
        default:
          return submitRunAction(
            profile,
            runId,
            action,
            { expected_revision },
            csrf,
          );
      }
    },
    onSettled: async () => {
      setConfirmCancel(null);
      setConfirmRecovery(null);
      setExecution(null);
      await Promise.all([
        client.invalidateQueries({ queryKey: [profile, "run", runId] }),
        client.invalidateQueries({ queryKey: [profile, "runs"] }),
      ]);
    },
  });
  if (revision !== undefined && options.isFetching)
    return <p role="status">Checking available actions…</p>;
  if (
    revision !== undefined &&
    options.isSuccess &&
    options.data.expected_revision !== revision
  )
    return <p role="alert">Run changed. Refresh before taking action.</p>;
  const values = options.isError ? undefined : options.data;
  const confirming =
    confirmCancel !== null && confirmCancel === values?.expected_revision;
  const recovering =
    confirmRecovery !== null && confirmRecovery === values?.expected_revision;
  if (
    recoveryOnly &&
    !values?.recovery &&
    !mutation.data &&
    !mutation.isError &&
    !options.isError
  )
    return null;
  const executionOffer =
    execution?.revision === values?.expected_revision ? execution : null;
  const controls: { action: Action; label: string }[] = [];
  if (!recoveryOnly && values?.wake)
    controls.push({ action: "wake", label: "Request wake delivery" });
  if (!recoveryOnly && values?.retry_ready)
    controls.push({
      action: "retry-ready",
      label: "Retry failed step (return to Ready)",
    });
  if (values?.recovery && recovering)
    controls.push({
      action: "interaction-recover",
      label: "Confirm recovery",
    });
  if (values?.cancel && confirming)
    controls.push({ action: "cancel", label: "Confirm cancellation" });
  return (
    <section aria-label="Run actions" className="space-y-2">
      {options.isError && (
        <ReadError
          message="Could not load Run actions."
          retry={() => {
            void options.refetch();
          }}
        />
      )}
      {!recoveryOnly &&
        values &&
        (values.pause || values.resume) &&
        !executionOffer && (
          <button
            className={buttonClass}
            type="button"
            disabled={mutation.isPending}
            onClick={() => {
              setExecution({
                action: values.pause ? "pause" : "resume",
                revision: values.expected_revision,
              });
            }}
          >
            {values.pause
              ? "Pause new execution"
              : "Resume execution permission"}
          </button>
        )}
      {executionOffer && (
        <div className="space-y-2">
          <p>
            {executionOffer.action === "pause"
              ? "Pause blocks new Run work. It does not interrupt work already dispatched."
              : "Resume permits work on the saved session. It does not open a session or answer an approval."}
          </p>
          <button
            className={buttonClass}
            type="button"
            disabled={mutation.isPending}
            onClick={() => {
              setExecution(null);
            }}
          >
            Keep current state
          </button>{" "}
          <button
            className={buttonClass}
            type="button"
            disabled={mutation.isPending}
            onClick={() => {
              mutation.mutate(executionOffer.action);
            }}
          >
            Confirm {executionOffer.action}
          </button>
        </div>
      )}
      <div className="flex flex-wrap gap-2">
        {values?.recovery && !recovering && (
          <button
            type="button"
            className={buttonClass}
            disabled={mutation.isPending}
            onClick={() => {
              setConfirmRecovery(values.expected_revision);
            }}
          >
            Recover expired interaction
          </button>
        )}
        {!recoveryOnly && values?.cancel && !confirming && (
          <button
            type="button"
            className={buttonClass}
            disabled={mutation.isPending}
            onClick={() => {
              setReason("");
              setPruneWorktree(false);
              setConfirmCancel(values.expected_revision);
            }}
          >
            Cancel Run
          </button>
        )}
        {controls.map(({ action, label }) => (
          <button
            key={action}
            type="button"
            className={buttonClass}
            disabled={mutation.isPending}
            onClick={() => {
              mutation.mutate(action);
            }}
          >
            {label}
          </button>
        ))}
      </div>
      {recovering && (
        <div className="space-y-2">
          <p>
            Recovery retires this expired offer without approving or declining
            it. Resume the Run to request a fresh offer.
          </p>
          <button
            type="button"
            className={buttonClass}
            disabled={mutation.isPending}
            onClick={() => {
              setConfirmRecovery(null);
            }}
          >
            Keep expired offer
          </button>
        </div>
      )}
      {confirming && (
        <div className="space-y-2">
          <p>
            Cancellation cannot be undone and does not stop dispatched external
            work.
          </p>
          <label className="block">
            Cancellation reason (optional){" "}
            <input
              maxLength={1000}
              value={reason}
              onChange={(event) => {
                setReason(event.currentTarget.value);
              }}
            />
          </label>
          <label className="block">
            <input
              type="checkbox"
              checked={pruneWorktree}
              onChange={(event) => {
                setPruneWorktree(event.currentTarget.checked);
              }}
            />{" "}
            Remove the clean worktree (keep the branch)
          </label>
          <button
            type="button"
            className={buttonClass}
            disabled={mutation.isPending}
            onClick={() => {
              setConfirmCancel(null);
            }}
          >
            Keep Run
          </button>
        </div>
      )}
      {mutation.isError && <p role="alert">{mutation.error.message}</p>}
      {mutation.isSuccess && (
        <p role="status">Recorded at Run revision {mutation.data.revision}.</p>
      )}
    </section>
  );
}
