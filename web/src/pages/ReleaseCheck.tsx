import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { checkUpdates, getUpdates } from "../api/client.js";
import { dashboardMeta } from "../route.js";
import { ReadError, buttonClass } from "./readViews.js";

const messages = {
  idle: "No release check has run yet.",
  busy: "The release service is busy…",
  checked: "Release lookup completed.",
  unavailable: "The release lookup failed.",
  installed:
    "An update was submitted. Restart Dashboard to load the new version.",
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
  const disabled =
    check.isPending ||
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
          {status.data.releases.map(({ channel, version, newer }) => (
            <li key={channel}>
              {channel}: {version}
              {newer ? " (update available)" : ""}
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
      {check.isError && <p role="alert">{check.error.message}</p>}
    </section>
  );
}
