import {
  fleet,
  submitFleet,
  type Source,
  type Settings,
  type Entry,
  type Command,
} from "../../api/fleet.js";
import { DashboardReadError } from "../../api/request.js";
export type Intent =
  | { type: "save"; draft: Settings; picks: Source[]; train?: Entry }
  | { type: "pause" | "resume"; train: Entry };
function equal(a: string[], b: string[]) {
  return JSON.stringify([...a].sort()) === JSON.stringify([...b].sort());
}
function matches(t: Entry, d: Settings) {
  return (
    t.name === d.name &&
    t.target === d.target &&
    equal(t.projects, d.projects) &&
    equal(t.profiles, d.profiles)
  );
}
export function changed(t: Entry | undefined, d: Settings) {
  return !t || !matches(t, d);
}
export async function applyFleet(
  profile: string,
  csrf: string,
  plan: Intent,
  signal: AbortSignal,
) {
  let current = plan.train,
    added = 0;
  async function commit(command: Command, verify: (row: Entry) => boolean) {
    signal.throwIfAborted();
    const receipt = await submitFleet(profile, csrf, command);
    const rows = await fleet(profile);
    const row = rows.find((r) => r.train_id === receipt.train_id);
    if (!row || row.revision !== receipt.revision || !verify(row))
      throw new Error("Readback mismatch");
    return row;
  }
  function stamp() {
    return {
      expected_revision: current?.revision ?? 0,
      idempotency_key: crypto.randomUUID(),
    };
  }
  try {
    if (plan.type === "save") {
      const { draft, picks } = plan;
      if (current && (!current.paused || current.legacy || current.reservation))
        throw new Error("Locked");
      if (!current || changed(current, draft)) {
        current = await commit(
          current
            ? {
                ...stamp(),
                action: "edit",
                train_id: current.train_id,
                ...draft,
              }
            : { ...stamp(), action: "create", ...draft },
          (t) => t.paused && matches(t, draft),
        );
      }
      for (const item of picks) {
        if (
          current.target === "main" ||
          current.nodes.some((n) => n.run_id === item.run_id)
        )
          throw new Error("Invalid selection");
        current = await commit(
          {
            ...stamp(),
            action: "add",
            train_id: current.train_id,
            run_id: item.run_id,
            version: item.version,
            after: [],
            priority: 0,
            no_pack: false,
          },
          (t) =>
            t.paused &&
            t.nodes.some(
              (n) =>
                n.run_id === item.run_id &&
                n.head === item.head &&
                n.fixed_tag === item.fixed_tag &&
                n.status === "completed",
            ),
        );
        added++;
      }
    } else {
      const train_id = plan.train.train_id;
      current = await commit(
        plan.type === "pause"
          ? {
              ...stamp(),
              train_id,
              action: "pause",
              reason: "Dashboard 暂停发车",
            }
          : { ...stamp(), train_id, action: "resume" },
        (t) => t.paused === (plan.type === "pause"),
      );
    }
    return {
      id: current.train_id,
      ok: true,
      message: `${current.name} · r${current.revision} 已核对${plan.type === "save" ? `，新增 ${added} 项，保持停发。` : "。"}`,
    };
  } catch (error) {
    const status = error instanceof DashboardReadError ? error.status : 0;
    const reason =
      status === 409
        ? "版本或来源冲突。"
        : status === 403
          ? "无操作权限。"
          : status === 400
            ? "参数或来源无效。"
            : "未能确认最后一次操作。";
    return {
      id: current?.train_id,
      ok: false,
      message: `${reason}已核对新增 ${added} 项${current ? `，最后确认 ${current.name} r${current.revision}` : ""}。后续操作已停止，请刷新核对后再编辑。`,
    };
  }
}
