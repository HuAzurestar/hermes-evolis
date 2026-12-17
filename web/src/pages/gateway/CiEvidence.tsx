import { useState } from "react";
import { runIdentity } from "../RunHeading.js";
import type { Run } from "./projection.js";

// The workbench exposes a PR association, not an Actions run/attempt or a
// delivery ID. Keep evidence gaps out of the event count and sequence arrows.
export function CiGaps() {
  return (
    <>
      <dl className="gw-ci-stages">
        {[
          ["CI 完成", "缺少本轮检查结论"],
          ["回执到达", "缺少本轮结果回执"],
          ["唤醒原会话", "缺少关联唤醒记录"],
          ["原 Run 消费", "缺少关联消费回执"],
        ].map(([stage, reason]) => (
          <div key={stage}>
            <dt>{stage}</dt>
            <dd>未知</dd>
            <dd className="gw-hint">{reason}</dd>
          </div>
        ))}
      </dl>
      <p className="gw-hint">
        缺少 CI 运行编号、尝试轮次和关联投递 ID。服务级
        Hook、人工答复唤醒和任务推进均不能证明这次 CI 已被消费。
      </p>
    </>
  );
}

export function CiEvidence({ rows, root }: { rows: Run[]; root: string }) {
  const [selected, select] = useState("");
  const options = rows.flatMap((row) => {
    if (!row.pr_number || !/^[a-f0-9]{32}$/.test(row.run_id)) return [];
    const { prHref, repo, pr } = runIdentity(row);
    return prHref
      ? [
          {
            key: `${row.run_id}:${prHref}`,
            row,
            prHref,
            label: `${repo}#${pr}`,
          },
        ]
      : [];
  });
  if (!options.length && !selected) return null;
  const active = options.find((item) => item.key === selected);
  return (
    <>
      <div className="gw-bar">
        <label>
          核对 CI ·{" "}
          <select
            value={active?.key ?? ""}
            onChange={(e) => {
              select(e.currentTarget.value);
            }}
          >
            <option value="">选择已加载的 PR 与 Run</option>
            {options.map(({ key, row, label }) => (
              <option key={key} value={key}>
                {label} · {row.run_id.slice(0, 8)}
              </option>
            ))}
          </select>
        </label>
        {selected && !active && (
          <span role="status">原 PR 与 Run 的关联已不可见。</span>
        )}
      </div>
      {active && (
        <section className="gw-note" aria-label="CI 证据">
          <div className="gw-bar">
            <a
              href={`${active.prHref}/checks`}
              target="_blank"
              rel="noopener noreferrer"
            >
              {active.label} · 查看检查
            </a>
            <a href={`${root}/runs/${active.row.run_id}`}>
              原 Run · {active.row.run_id.slice(0, 8)}
            </a>
            <span>r{active.row.revision} · 仅确认 PR 归属，不计为事件</span>
          </div>
          <CiGaps />
        </section>
      )}
    </>
  );
}
