import type { operations } from "../api.js";
import { apiRoot, runPath, type ReadJson } from "./request.js";

type Operations = {
  inspect: operations["inspectHostApprovals"];
  respond: operations["respondHostApproval"];
};

export async function hostApproval<Action extends keyof Operations>(
  { profile, runId, csrf }: { profile: string; runId: string; csrf: string },
  action: Action,
  body: Operations[Action]["requestBody"]["content"]["application/json"],
): Promise<ReadJson<Operations[Action]>> {
  const response = await fetch(
    `${apiRoot(profile)}${runPath(runId)}/host-approvals/${action}`,
    {
      method: "POST",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        "X-Evolis-CSRF": csrf,
      },
      body: JSON.stringify(body),
      credentials: "same-origin",
      redirect: "error",
      cache: "no-store",
    },
  );
  if (
    !response.ok ||
    response.headers.get("content-type")?.split(";")[0] !== "application/json"
  )
    throw new Error(
      "Host status or receipt could not be confirmed. Inspect a fresh offer before trying again.",
    );
  return (await response.json()) as ReadJson<Operations[Action]>;
}
