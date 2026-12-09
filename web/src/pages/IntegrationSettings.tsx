import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import type { components } from "../api.js";
import {
  getIntegrationSettings,
  saveIntegrationSettings,
} from "../api/client.js";
import { buttonClass, fieldClass } from "./readViews.js";

type Settings = components["schemas"]["IntegrationConfiguration"];
export function IntegrationSettings({
  profile,
  csrf,
}: {
  profile: string;
  csrf: string;
}) {
  const client = useQueryClient();
  const [draft, setDraft] = useState<Settings | null>(null);
  const [confirming, setConfirming] = useState(false);
  const load = useMutation({
    retry: false,
    mutationFn: () => getIntegrationSettings(profile),
    onSuccess: setDraft,
  });
  const save = useMutation({
    retry: false,
    mutationFn: (body: Settings) =>
      saveIntegrationSettings(profile, body, csrf),
    onSuccess: async (saved) => {
      setDraft(saved);
      await client.invalidateQueries({ queryKey: [profile, "integrations"] });
    },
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
          Edit Multica settings
        </button>
      )}
      {draft && (
        <div className="space-y-2">
          <p>
            Enter only local settings and credential reference names. Do not
            enter tokens or passwords. Changing connection identity can
            invalidate existing Run bindings.
          </p>
          <label className="grid gap-1">
            Multica settings JSON
            <textarea
              className={fieldClass}
              rows={12}
              maxLength={16000}
              disabled={busy || confirming}
              spellCheck={false}
              value={draft.settings_json}
              onChange={(event) => {
                setDraft({
                  ...draft,
                  settings_json: event.currentTarget.value,
                });
              }}
            />
          </label>
          {confirming ? (
            <div className="space-y-2">
              <p>
                Replace saved Multica settings for this Profile? This does not
                test the connection.
              </p>
              <button
                type="button"
                className={buttonClass}
                disabled={busy}
                onClick={() => {
                  setConfirming(false);
                }}
              >
                Keep editing
              </button>{" "}
              <button
                type="button"
                className={buttonClass}
                disabled={busy}
                onClick={() => {
                  setConfirming(false);
                  save.mutate(draft);
                }}
              >
                Confirm Multica settings
              </button>
            </div>
          ) : (
            <button
              type="button"
              className={buttonClass}
              disabled={busy || save.isError}
              onClick={() => {
                save.reset();
                setConfirming(true);
              }}
            >
              Review Multica settings
            </button>
          )}{" "}
          <button
            type="button"
            className={buttonClass}
            disabled={busy}
            onClick={() => {
              setDraft(null);
              setConfirming(false);
              save.reset();
            }}
          >
            Close settings editor
          </button>
        </div>
      )}
      {load.isError && (
        <p role="alert">Could not read saved Multica settings.</p>
      )}
      {save.isError && <p role="alert">{save.error.message}</p>}
      {save.isSuccess && (
        <p role="status">Multica settings saved and read back.</p>
      )}
    </div>
  );
}
