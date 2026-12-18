import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { gateway, cases } from "./pr240.test.json";
import { Sequence, type Message } from "./Sequence.js";
import { ordered } from "./ordered.js";

// Offline only. Real history uses server-ordered steps, not simulated hops.
function replay(deliver: number[]) {
  const batch = deliver.flatMap((n) => gateway.hops.filter((h) => h.seq === n));
  const { visible, missing } = ordered(batch, (h) => h.seq, 1);
  const messages: Message[] = visible.map((h) => ({
    id: `${gateway.operationId}:${h.seq}`,
    from: h.from,
    to: h.to,
    action: h.action,
    when: `+${h.offsetMs} ms`,
    evidence: h.replyTo ? `回应第 ${h.replyTo} 条` : h.action,
    kind:
      h.kind === "ack" || h.kind === "consumed" || h.kind === "result"
        ? h.kind
        : "request",
  }));
  return { messages, missing };
}
it.each(cases)(
  "isolated PR240 · $expected",
  ({ deliver, visibleThrough, consumed }) => {
    const { messages, missing } = replay(deliver);
    expect(messages).toHaveLength(visibleThrough);
    expect(messages.filter((m) => m.kind === "consumed")).toHaveLength(
      consumed,
    );
    expect(missing).toBe(
      deliver.includes(6) && !deliver.includes(5) ? 5 : null,
    );
    const html = renderToStaticMarkup(
      <Sequence actors={gateway.participants} messages={messages} />,
    );
    expect(html.includes("原 Run 已处理结果")).toBe(consumed === 1);
    expect(html.includes("收到唤醒请求")).toBe(visibleThrough >= 5);
    expect(html.match(/class="gw-hop"/g)).toHaveLength(visibleThrough);
  },
);
it("keeps a pending suffix hidden until backfill and renders by ID, not name", () => {
  const batch = [1, 2, 3, 4, 6];
  expect(replay(batch).missing).toBe(5);
  const { messages } = replay([...batch, 5, 6]);
  expect(messages.map((m) => m.action)).toEqual(
    gateway.hops.map((h) => h.action),
  );
  const actors = [...gateway.participants, { id: "new", name: "Hermes" }];
  const html = renderToStaticMarkup(
    <Sequence
      actors={actors}
      messages={[
        ...messages,
        { ...messages[0], id: "new-hop", from: "new", to: "h" },
      ]}
    />,
  );
  expect(html).toContain("width:75%");
  expect(html).toContain('data-dir="left"');
  expect(html).toContain('data-dir="right"');
});
it("does not fabricate a lane for a missing participant", () => {
  const html = renderToStaticMarkup(
    <Sequence actors={[]} messages={replay([1]).messages} />,
  );
  expect(html).toContain("参与方未知");
  expect(html).not.toContain("gw-vector");
});
