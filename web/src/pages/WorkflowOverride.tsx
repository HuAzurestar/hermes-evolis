import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import type { components } from "../api.js";
import { getWorkflowOverride, saveWorkflowOverride } from "../api/client.js";
import { buttonClass, fieldClass } from "./readViews.js";

type Override = components["schemas"]["WorkflowConfiguration"];
export function WorkflowOverride({
  profile,
  name,
  csrf,
}: {
  profile: string;
  name: string;
  csrf: string;
}) {
  const [draft, setDraft] = useState<Override | null>(null);
  const load = useMutation({
    retry: false,
    mutationFn: () => getWorkflowOverride(profile, name),
    onSuccess: setDraft,
  });
  const save = useMutation({
    retry: false,
    mutationFn: (body: Override) =>
      saveWorkflowOverride(profile, name, body, csrf),
    onSuccess: setDraft,
  });
  const busy = load.isPending || save.isPending;
  return (
    <div className="space-y-2">
      {!draft && (
        <button
          type="button"
          className={buttonClass}
          disabled={busy}
          onClick={() => {
            load.mutate();
          }}
        >
          Edit Workflow configuration
        </button>
      )}
      {draft && (
        <form
          className="space-y-2"
          onSubmit={(event) => {
            event.preventDefault();
            save.mutate(draft);
          }}
        >
          <p>
            This override applies only to future Runs. Do not enter secrets.
          </p>
          <label className="grid gap-1">
            Workflow override JSON
            <textarea
              className={fieldClass}
              rows={8}
              required
              maxLength={16000}
              disabled={busy}
              spellCheck={false}
              value={draft.override_json}
              onChange={(event) => {
                setDraft({
                  ...draft,
                  override_json: event.currentTarget.value,
                });
              }}
            />
          </label>
          <button
            type="submit"
            className={buttonClass}
            disabled={busy || save.isError}
          >
            Save Workflow configuration
          </button>{" "}
          <button
            type="button"
            className={buttonClass}
            disabled={busy}
            onClick={() => {
              save.reset();
              setDraft(null);
            }}
          >
            Close editor
          </button>
        </form>
      )}
      {load.isError && (
        <p role="alert">Could not read this Workflow configuration.</p>
      )}
      {save.isError && <p role="alert">{save.error.message}</p>}
      {save.isSuccess && (
        <p role="status">Saved and read back from the Profile.</p>
      )}
    </div>
  );
}
