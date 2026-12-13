import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import type { components } from "../api.js";
import { getRun } from "../api/client.js";
import { linkClass } from "./readViews.js";

type Target = Pick<
  components["schemas"]["RunSummary"],
  "host_kind" | "session_id" | "session_url" | "resume_command"
> & { profile: string; compact?: boolean; icon?: boolean; allowCopy?: boolean };

// Validate the exact read_session target. Never derive a Dashboard root,
// a history index, or another Run's destination from a deep link.
function webUrl(value: string | null, profile: string, id: string) {
  if (
    !value ||
    !/^https?:\/\/(?:[a-zA-Z0-9.-]+|\[::1\])(?::\d+)?(?:\/[a-zA-Z0-9_-][a-zA-Z0-9._~-]*)*\/chat\?/.test(
      value,
    ) ||
    /[\\\s#]/u.test(value)
  )
    return null;
  try {
    const url = new URL(value);
    if (
      url.protocol !== "https:" &&
      !["127.0.0.1", "[::1]"].includes(url.hostname)
    )
      return null;
    if (url.search !== `?profile=${profile}&resume=${id}`) return null;
    return value;
  } catch {
    return null;
  }
}

// Observe only the live detail already loaded by Trace. Never request or
// borrow a recent Run just to populate the global navigation.
export function CurrentSession({
  profile,
  runId,
}: {
  profile: string;
  runId: string;
}) {
  const { data, isSuccess } = useQuery({
    queryKey: [profile, "run", runId, "latest"],
    queryFn: () => getRun(profile, runId),
    enabled: false,
  });
  if (!isSuccess || data.run_id !== runId)
    return <p>No verified Session link for this Run.</p>;
  return (
    <div>
      Current Run: <OpenSession {...data} profile={profile} compact />
    </div>
  );
}

export function OpenSession({
  profile,
  host_kind,
  session_id,
  session_url,
  resume_command,
  compact = false,
  icon = false,
  allowCopy = false,
}: Target) {
  const [message, setMessage] = useState("");
  const bound =
    host_kind === "hermes" &&
    session_id &&
    /^(?:local-[0-9a-f]{64}|[0-9]{8}_[0-9]{6}_[0-9a-f]{6,12})$/.test(
      session_id,
    ) &&
    /^[a-z0-9][a-z0-9_-]{0,63}$/.test(profile);
  const url = bound ? webUrl(session_url, profile, session_id) : null;
  const command =
    bound &&
    resume_command ===
      `hermes --profile ${profile} --tui --resume ${session_id}`
      ? resume_command
      : null;

  async function copy() {
    if (!command) return;
    try {
      await navigator.clipboard.writeText(command);
      setMessage("Resume command copied.");
    } catch {
      setMessage("Clipboard unavailable. Copy the command below.");
    }
  }

  return (
    <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 text-sm">
      {url ? (
        <>
          {!compact && <span>Hermes Dashboard · Session history</span>}
          <a
            className={linkClass}
            aria-label={icon ? "Open Session" : undefined}
            title={icon ? "Open Session" : undefined}
            href={url}
            target="_blank"
            rel="noopener noreferrer"
          >
            {icon ? "↗" : compact ? "View Session history" : "Open Session"}
          </a>
          {!compact && (
            <span className="text-xs">Viewing does not resume the Run.</span>
          )}
        </>
      ) : (
        <span
          title="No verified Session link for this Run."
          className="text-xs"
        >
          {icon ? (
            <>
              <span className="sr-only">
                No verified Session link for this Run.
              </span>
              —
            </>
          ) : (
            "No verified Session link for this Run."
          )}
        </span>
      )}
      {(!compact || (!icon && allowCopy)) && command && (
        <>
          <button
            type="button"
            className={linkClass}
            onClick={() => void copy()}
          >
            Copy resume command
          </button>
          {message && (
            <span role="status">
              {message}
              {message.startsWith("Clipboard unavailable") && (
                <code className="block break-all">{command}</code>
              )}
            </span>
          )}
        </>
      )}
    </div>
  );
}
