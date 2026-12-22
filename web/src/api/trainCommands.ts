import type { operations } from "../api.js";
import { apiRoot } from "./request.js";
type Input<
  K extends
    | "editTrainDag"
    | "previewTrainAssembly"
    | "prepareTrainPack"
    | "dispatchTrainPack"
    | "releaseTrainDispatch"
    | "reconcileTrainRollback",
> = operations[K]["requestBody"]["content"]["application/json"];
export type EditBoard = Input<"editTrainDag"> | Input<"previewTrainAssembly">;
export type Order =
  | EditBoard
  | Input<"prepareTrainPack">
  | Input<"dispatchTrainPack">
  | Input<"releaseTrainDispatch">
  | Input<"reconcileTrainRollback">;
export function endpoint(order: Order) {
  if ("action" in order) return order.action === "preview" ? "assembly" : "dag";
  if ("run_ids" in order) return "pack";
  if ("pull_request" in order) return "rollback";
  return "confirm" in order ? "release" : "dispatch";
}
export async function post(
  profile: string,
  csrf: string,
  order: Order,
): Promise<unknown> {
  if (!csrf) throw new Error("denied");
  const path = endpoint(order);
  const response = await fetch(
    `${apiRoot(profile)}/train/${path}${path === "dag" ? "" : "?target=develop"}`,
    {
      method: "POST",
      credentials: "same-origin",
      mode: "same-origin",
      cache: "no-store",
      redirect: "error",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        "X-Evolis-CSRF": csrf,
      },
      body: JSON.stringify(order),
    },
  );
  if (response.status === 409) {
    const body = (await response.json()) as { message?: string };
    const code = body.message ?? "";
    if (code === "native_pack_required") throw new Error("native");
    if (
      [
        "source_unavailable",
        "missing_or_duplicate_source",
        "source_mismatch",
        "ambiguous_source_binding",
      ].includes(code)
    )
      throw new Error("source");
    if (
      [
        "conflicting_train_plans",
        "promotion_not_ready",
        "unverified_first_choice",
      ].includes(code)
    )
      throw new Error("plan");
    if (
      [
        "fresh_single_assembly_required",
        "promotion_definition_changed",
      ].includes(code)
    )
      throw new Error("prepare");
    throw new Error("conflict");
  }
  if (response.status === 403) throw new Error("denied");
  if (response.status === 400) throw new Error("invalid");
  if (!(
    response.status === 200 &&
    /^application\/json(?:;|$)/i.test(
      response.headers.get("content-type") ?? "",
    )
  ))
    throw new Error("unverified");
  return response.json();
}
