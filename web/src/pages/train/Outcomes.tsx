import { life } from "./projection.js";
import type { Graph, Node } from "./types.js";

// Deliberately accepts no plan: membership, order and pins are not receipts.
export function Outcomes({
  graph,
  selected,
  root,
  select,
}: {
  graph?: Graph | null;
  selected?: Node;
  root: string;
  select: (id: string) => void;
}) {
  if (!graph) return <p>等待同一版本的列车数据，暂不展示执行结果。</p>;
  if (!selected) return <p>当前列车没有可核对的节点。</p>;
  const source = graph.nodes.find((n) => n.run_id === selected.run_id);
  if (!source) return <p>节点信息不完整，请刷新后核对。</p>;
  const [status, tone] = life[selected.lifecycle];
  return (
    <section className="dashboard-panel tw-outcomes" aria-label="执行核对">
      <div className="tw-toolbar">
        <h2>执行核对</h2>
        <span className="tw-muted">
          队列快照 · {graph.target} · r{graph.revision}
        </span>
      </div>
      <label>
        核对节点
        <select
          value={selected.run_id}
          onChange={(e) => {
            select(e.target.value);
          }}
        >
          {graph.dag.nodes.map((n) => (
            <option key={n.run_id} value={n.run_id}>
              {n.run_id} · {life[n.lifecycle][0]}
            </option>
          ))}
        </select>
      </label>
      <dl className="train-fields">
        <dt>来源 Run</dt>
        <dd>
          {selected.source_run_id ? (
            <a href={`${root}/runs/${selected.source_run_id}`}>
              {selected.source_run_id}
            </a>
          ) : (
            "尚未绑定"
          )}
        </dd>
        <dt>热测标签</dt>
        <dd>{source.fixed_tag || "未提供"}</dd>
        <dt>热测提交</dt>
        <dd>
          <code>{source.head_sha ?? "未提供"}</code>
        </dd>
      </dl>
      <div className="tw-receipts">
        <div>
          <h3>实际合包</h3>
          <b>无法核实</b>
          <p>一期队列未提供车包 ID、实际成员和合包结果。分批预演仅供参考。</p>
        </div>
        <div>
          <h3>实际晋级</h3>
          <b>无法核实</b>
          <p>一期队列未提供晋级 Run、PR 和发车顺序。来源 Run 不是晋级凭据。</p>
        </div>
        <div>
          <h3>节点落地</h3>
          <b data-tone={tone}>队列状态 · {status}</b>
          <p>
            {selected.lifecycle === "landed"
              ? "服务端已标记落地。"
              : "队列未标记落地。"}
            缺少落地提交、目标标签、冒烟和回滚回执。
          </p>
        </div>
      </div>
      <p className="tw-muted">
        热测标签和提交只标识来源，不代表目标版本。缺少回执不代表未执行。
      </p>
    </section>
  );
}
