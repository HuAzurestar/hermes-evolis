import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { checkUpdates, getUpdates, installUpdate } from "../api/client.js";
import type { components } from "../api.js";
import { dashboardMeta } from "../route.js";
import { ReadError, buttonClass } from "./readViews.js";

const messages = {
  idle: "No release check has run yet.",
  busy: "The release service is busy…",
  checked: "Release lookup completed.",
  unavailable: "The release lookup failed.",
  installed:
    "The updater completed or queued the update. Verify the installed CLI version before restarting Dashboard.",
  install_failed:
    "Installation failed. Check for releases again before retrying.",
};

export function ReleaseCheck({ profile }: { profile: string }) {
  const csrf = dashboardMeta("csrf");
  const [includeTest, setIncludeTest] = useState(false);
  const client = useQueryClient();
  const queryKey = [profile, "updates"];
  const status = useQuery({
    queryKey,
    queryFn: () => getUpdates(profile),
    refetchInterval: (query) =>
      query.state.data?.state === "busy" ? 1000 : false,
  });
  const check = useMutation({
    retry: false,
    mutationFn: () => checkUpdates(profile, includeTest, csrf),
    onSettled: () => client.invalidateQueries({ queryKey }),
  });
  const [selection, setSelection] =
    useState<components["schemas"]["ReleaseStatus"]>();
  const install = useMutation({
    retry: false,
    mutationFn: (release: {
      channel: "stable" | "preview" | "test";
      tag: string;
      commit: string;
    }) => installUpdate(profile, { ...release, confirm: "install" }, csrf),
    onSettled: () => client.invalidateQueries({ queryKey }),
  });
  const disabled =
    check.isPending ||
    install.isPending ||
    status.data?.state === "busy" ||
    status.data?.state === "installed";
  return (
    <section className="space-y-2" aria-label="Release checks">
      <h2 className="text-lg font-semibold">Release checks</h2>
      {status.isPending && <p role="status">Loading release status…</p>}
      {status.isError && (
        <ReadError
          message="Could not load release status."
          retry={() => {
            void status.refetch();
          }}
        />
      )}
      {status.data && <p role="status">{messages[status.data.state]}</p>}
      {status.data && status.data.releases.length > 0 && (
        <ul>
          {status.data.releases.map((release) => (
            <li
              key={release.channel}
              className="flex flex-wrap items-center gap-2"
            >
              <span>
                {release.channel}: {release.version}
                {release.newer ? " (update available)" : ""}
              </span>
              {csrf &&
                status.data.state === "checked" &&
                release.newer &&
                release.tag &&
                release.commit && (
                  <button
                    type="button"
                    className={buttonClass}
                    disabled={disabled}
                    onClick={() => {
                      setSelection(release);
                    }}
                  >
                    Review {release.channel} installation
                  </button>
                )}
            </li>
          ))}
        </ul>
      )}
      {csrf && (
        <div className="flex flex-wrap items-center gap-3">
          <label>
            <input
              type="checkbox"
              checked={includeTest}
              disabled={disabled}
              onChange={(event) => {
                setIncludeTest(event.currentTarget.checked);
              }}
            />{" "}
            Include test releases
          </label>
          <button
            type="button"
            className={buttonClass}
            disabled={disabled}
            onClick={() => {
              check.mutate();
            }}
          >
            Check for updates
          </button>
        </div>
      )}
      {csrf && selection && status.data?.state === "checked" && (
        <div
          role="group"
          aria-label="Confirm CLI installation"
          className="space-y-2 rounded border p-3"
        >
          <p>
            Install {selection.channel} {selection.version} ({selection.tag})?
            This replaces the local uv-managed CLI; Windows may close Dashboard
            to finish. It does not change Profile settings.
          </p>
          <button
            type="button"
            className={buttonClass}
            onClick={() => {
              setSelection(undefined);
            }}
          >
            Cancel installation
          </button>{" "}
          <button
            type="button"
            className={buttonClass}
            disabled={disabled}
            onClick={() => {
              const { channel, tag, commit } = selection;
              setSelection(undefined);
              if (tag && commit) install.mutate({ channel, tag, commit });
            }}
          >
            Confirm CLI installation
          </button>
        </div>
      )}
      {install.isError && <p role="alert">{install.error.message}</p>}
      {check.isError && <p role="alert">{check.error.message}</p>}
    </section>
  );
}
