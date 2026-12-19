import { useState } from "react";
import type { Observation } from "./projection.js";

export type Actor = { id: string; name: string };
export type Message = {
  id: string;
  from: string;
  to: string;
  action: string;
  when: string;
  evidence: string;
  kind: "ack" | "consumed" | "request" | "result" | "observation" | "step";
};

// A fact on one lifeline is not a message to another participant. In
// particular, a scheduled attempt and an accepted wake share a wire state.
export function snapshot(event: Observation) {
  const hook = event.kind === "Hook";
  const consumed = event.wake?.state === "consumed";
  const actors = [
    { id: "caller", name: event.caller },
    { id: "target", name: event.executor },
  ];
  if (event.wake) actors.push({ id: "run", name: "原 Run" });
  const lane = consumed ? "run" : "caller";
  const fact: Message = {
    id: event.key,
    from: lane,
    to: hook ? "target" : lane,
    kind: hook ? "ack" : consumed ? "consumed" : "observation",
    action: event.confirmed,
    when: event.trusted ?? "时间未知",
    evidence: `${event.receipt} ${hook ? "仅服务级签收。" : "调用方向不代表请求已送达。"} 缺失证据：${event.gap}。`,
  };
  return { actors, messages: [fact] };
}

const labels = {
  request: "请求",
  ack: "签收",
  consumed: "原 Run 消费",
  result: "结果",
  observation: "状态记录",
  step: "操作步骤",
};

export function Sequence({
  actors,
  messages,
}: {
  actors: Actor[];
  messages: Message[];
}) {
  const [selected, setSelected] = useState<string | null>(null);
  const index = new Map(actors.map((actor, i) => [actor.id, i]));
  const active = messages.find((m) => m.id === selected);
  return (
    <div className="gw-sequence">
      <div className="gw-canvas" role="group" aria-label="参与方与时序">
        <div
          style={{
            minWidth: `${actors.length * (actors.length <= 3 ? 6 : 8.5)}rem`,
          }}
        >
          <div className="gw-lanes">
            {actors.map((actor) => (
              <strong key={actor.id}>{actor.name}</strong>
            ))}
          </div>
          {messages.map((m) => {
            const from = index.get(m.from),
              to = index.get(m.to);
            if (from === undefined || to === undefined)
              return <p key={m.id}>参与方未知，未绘制连线</p>;
            const center = ((from + to + 1) * 50) / actors.length;
            const placement = {
              left: `${center}%`,
              maxWidth: `${2 * Math.min(center, 100 - center)}%`,
            };
            return (
              <button
                type="button"
                className="gw-hop"
                key={m.id}
                aria-expanded={active === m}
                data-kind={m.kind}
                aria-label={`查看证据 · ${m.action} · ${actors[from].name}${from === to ? "" : ` → ${actors[to].name}`}`}
                onClick={() => {
                  setSelected(active === m ? null : m.id);
                }}
              >
                <span className="gw-lanes" aria-hidden="true">
                  {actors.map((actor) => (
                    <i key={actor.id} />
                  ))}
                </span>
                <b style={placement}>{m.action}</b>
                <span
                  className="gw-vector"
                  data-dir={
                    from === to ? "point" : from < to ? "right" : "left"
                  }
                  style={{
                    left: `${((Math.min(from, to) + 0.5) * 100) / actors.length}%`,
                    width: `${(Math.abs(to - from) * 100) / actors.length}%`,
                  }}
                />
                <small style={placement}>
                  {labels[m.kind]} · {m.when}
                </small>
              </button>
            );
          })}
        </div>
      </div>
      {active && (
        <div className="gw-note" role="status">
          <b>{active.action}</b> · {active.evidence}
        </div>
      )}
    </div>
  );
}
