// @vitest-environment jsdom
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import type { Entry, Car } from "../../api/fleet.js";
import { Assembly, SchedulingHistory } from "./Assembly.js";

const a = "a".repeat(32),
  b = "b".repeat(32);
function node(run_id: string): Car {
  return {
    run_id,
    number: "POLA-42",
    title: "检查目标",
    node_id: run_id,
    placeholder: false,
    effective_no_pack: false,
    blocked_reason: null,
    after: [],
    blocked_by: [],
    priority: 0,
    no_pack: false,
    status: "completed",
    fixed_tag: null,
    head: null,
    landing_sha: null,
    promotion_run_id: null,
  };
}
const train: Entry = {
  train_id: "default-develop",
  name: "一期",
  target: "develop",
  legacy: true,
  revision: 4,
  projects: [],
  profiles: [],
  paused: false,
  pause_reason: "",
  reservation: null,
  target_busy: false,
  ready: [a, b],
  batches: [[a, b]],
  nodes: [node(a), node(b)],
  dispatch_receipt: null,
  no_pack: false,
};
const receipt: NonNullable<Entry["dispatch_receipt"]> = {
  target: "develop",
  operation_id: "f".repeat(32),
  pack_id: "1".repeat(32),
  pack_run_id: "2".repeat(32),
  promotion_run_id: "3".repeat(32),
  queue_revision: 3,
  manifest_digest: "1".repeat(64),
  selection_digest: "4".repeat(64),
  source_run_ids: [b, a],
  base_sha: "5".repeat(40),
  head_sha: "6".repeat(40),
  tree_sha: "7".repeat(40),
  merge_sha: "8".repeat(40),
  rollback_merge_sha: "9".repeat(40),
  version: "v1.2.3",
  status: "rollback_reconciled",
  smoke_status: "failed",
  reason: null,
};
function render(changes: Partial<Entry>) {
  return new DOMParser().parseFromString(
    renderToStaticMarkup(<Assembly train={{ ...train, ...changes }} />),
    "text/html",
  );
}
it("orders tied audit timestamps by descending event ID without mutating the snapshot", () => {
  const recent = [2, 4, 1, 3].map((event_id) => ({
    event_id,
    action: ["", "resume", "reserve", "release", "pause"][event_id],
    created_at: "2026-12-23T10:00:00.000Z",
    pack_id: null,
    operation_id: null,
    promotion_run_id: null,
  }));
  const doc = new DOMParser().parseFromString(
    renderToStaticMarkup(<SchedulingHistory train={{ ...train, recent }} />),
    "text/html",
  );
  const history = doc.querySelector('[aria-label="调度记录"]');
  if (!history) throw new Error("missing history");
  expect(history.textContent).toMatch(
    /暂停发车.*释放发车位.*预留发车位.*恢复发车/,
  );
  expect(history.querySelectorAll(":scope > div > time")).toHaveLength(3);
  expect(history.querySelector("[hidden]")?.textContent).toContain("恢复发车");
  expect(recent.map((r) => r.event_id)).toEqual([2, 4, 1, 3]);
});
it("keeps a plan and a target lock separate from a receipt", () => {
  const doc = render({
    legacy: false,
    train_id: a,
    reservation: b,
    dispatch_receipt: receipt,
    recent: [],
  });
  expect(doc.body.textContent).toContain("计划合包");
  expect(doc.querySelector('[aria-label="调度记录"]')).toBeNull();
  expect(doc.body.textContent).not.toContain(receipt.version);
  expect(doc.querySelector("input,button,select")).toBeNull();
  expect(
    render({ target: "main", dispatch_receipt: receipt }).body.textContent,
  ).not.toContain(receipt.version);
});
it("uses receipt order, smoke failure and actual rollback evidence", () => {
  const text = render({ dispatch_receipt: receipt }).body.textContent;
  for (const value of [
    b + " → " + a,
    receipt.version,
    receipt.merge_sha,
    receipt.rollback_merge_sha,
    "冒烟失败",
    "已回滚",
  ])
    expect(text).toContain(value);
  expect(text).not.toContain("冒烟通过");
});
it("shows a single landing only with a recorded commit", () => {
  const landed = {
    ...node(a),
    status: "landed" as const,
    landing_sha: "d".repeat(40),
  };
  const doc = render({ batches: [], nodes: [landed] });
  expect(doc.body.textContent).toContain(landed.landing_sha);
  expect(doc.body.textContent).not.toContain("冒烟通过");
  expect(render({ nodes: [node(a)] }).body.textContent).toContain(
    "暂无发车或落地回执",
  );
});
it("distinguishes unavailable history from an empty log", () => {
  const doc = new DOMParser().parseFromString(
    renderToStaticMarkup(<SchedulingHistory train={train} />),
    "text/html",
  );
  expect(doc.body.textContent).toContain("调度记录不可用");
  expect(doc.body.textContent).not.toContain("暂无调度记录");
});
it("shows reserved pack evidence without claiming approval or landing", () => {
  const doc = render({
    dispatch_receipt: {
      ...receipt,
      status: "reserved",
      promotion_run_id: null,
      merge_sha: null,
      reason: "awaiting_promotion_binding",
      rollback_merge_sha: null,
      smoke_status: null,
    },
  });
  const panel = doc.querySelector('[aria-label="发车回执"]');
  expect(panel?.textContent).toContain("已预留");
  expect(panel?.textContent).toContain(receipt.pack_run_id);
  expect(panel?.textContent).not.toMatch(/晋级 Run|冒烟通过|已落地|已批准/);
});
it("explains a read-only placeholder without leaking queue identifiers", () => {
  const item = {
    ...node("00000236".padStart(32, "0")),
    number: null,
    title: null,
    placeholder: true,
  };
  const text = render({ nodes: [item], batches: [], ready: [] }).body
    .textContent;
  expect(text).toContain("待绑定 Run");
  expect(text).toContain("旧默认列车仅供查看");
  expect(text).not.toMatch(/00000236|未分批|调度记录/);
});
