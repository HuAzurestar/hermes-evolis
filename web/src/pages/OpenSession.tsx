import { useState } from "react";
import type { components } from "../api.js";
import { linkClass } from "./readViews.js";

type Target = Pick<
  components["schemas"]["RunSummary"],
  "session_url" | "resume_command"
>;

function webUrl(value: string | null | undefined) {
  if (!value) return null;
  try {
    const url = new URL(value);
    if (
      !url.username &&
      !url.password &&
      ["https:", "http:"].includes(url.protocol)
    )
      return url.href;
  } catch {
    return null;
  }
  return null;
}

export function OpenSession({ session_url, resume_command }: Target) {
  const [message, setMessage] = useState("");
  const url = webUrl(session_url);
  if (!url && !resume_command) return null;

  async function copy() {
    if (!resume_command) return;
    try {
      await navigator.clipboard.writeText(resume_command);
      setMessage("Resume command copied.");
    } catch {
      setMessage("Clipboard unavailable. Copy the command below.");
    }
  }

  return (
    <div className="flex flex-wrap gap-x-3 gap-y-1 text-sm">
      {url && (
        <a
          className={linkClass}
          href={url}
          target="_blank"
          rel="noopener noreferrer"
        >
          Open Session
        </a>
      )}
      {resume_command && (
        <button type="button" className={linkClass} onClick={() => void copy()}>
          Copy resume command
        </button>
      )}
      {message && (
        <span role="status">
          {message}
          {message.startsWith("Clipboard unavailable") && (
            <code className="block break-all">{resume_command}</code>
          )}
        </span>
      )}
    </div>
  );
}
