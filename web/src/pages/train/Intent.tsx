import { useState } from "react";
import type { BoardNode } from "./board-wire.js";
import { kind } from "./WorkflowMap.js";
import type { Live, Order } from "./commands.js";
import { isId } from "./board-read.js";
export type Review = (title: string, order: Order) => void;
const uuid = /^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
export function Intent({
  node: n,
  data,
  review,
}: {
  node?: BoardNode;
  data: Live;
  review: Review;
}) {
  const [project, setProject] = useState(n?.project_id ?? ""),
    [issue, setIssue] = useState(n?.issue_id ?? ""),
    [source, setSource] = useState("");
  const [mode, setMode] = useState("edit");
  const [after, setAfter] = useState(n?.after ?? []);
  const [priority, setPriority] = useState(String(n?.priority ?? 0)),
    [solo, setSolo] = useState(!!n?.no_pack);
  const create = mode !== "edit",
    heat = create ? mode === "heat" : n?.workflow_id === "evolis-development";
  const actions = n?.eligibility.actions ?? [];
  const { dag, view } = data;
  const valid =
    !!priority &&
    Number.isInteger(Number(priority)) &&
    Math.abs(Number(priority)) <= 100;
  const stamp = () => ({
    expected_revision: dag.revision,
    idempotency_key: crypto.randomUUID(),
  });
  const pin = { node_id: n?.node_id ?? "", generation: n?.generation ?? 0 };
  const previous = view.previous_tail_operation_id;
  const change = (value: string) => {
    setMode(value);
    setAfter(
      value === "edit"
        ? (n?.after ?? [])
        : value === "promote" && n?.workflow_id === "evolis-development"
          ? [n.node_id]
          : [],
    );
    setPriority(value === "edit" ? String(n?.priority ?? 0) : "0");
    setSolo(value === "edit" && !!n?.no_pack);
    setProject(n?.project_id ?? "");
    setIssue(value === "heat" ? "" : (n?.issue_id ?? ""));
  };
  return (
    <section aria-label="节点编排">
      <h3>节点编排</h3>
      <div className="tw-modes">
        {[
          ["edit", "当前节点"],
          ["heat", "新增热测"],
          ["promote", "新增晋级"],
        ].map(([key, label]) => (
          <button
            key={key}
            type="button"
            aria-pressed={mode === key}
            onClick={() => {
              change(key);
            }}
          >
            {label}
          </button>
        ))}
      </div>
      {create && (
        <>
          <label>
            项目 UUID
            <input
              value={project}
              onChange={(e) => {
                setProject(e.target.value);
                setAfter([]);
              }}
            />
          </label>
          <label>
            工单 UUID
            <input
              value={issue}
              onChange={(e) => {
                setIssue(e.target.value);
              }}
            />
          </label>
          {!heat && <p>必须选择本单热测作为前驱。</p>}
        </>
      )}
      {(create || actions.includes("set_deps")) && (
        <>
          <label>
            硬前驱（多选）
            <select
              multiple
              value={after}
              onChange={(e) => {
                setAfter(Array.from(e.target.selectedOptions, (o) => o.value));
              }}
            >
              {dag.nodes
                .filter((x) => x.project_id === project && (create || x !== n))
                .map((x) => (
                  <option key={x.node_id} value={x.node_id}>
                    {kind(x)} · {x.issue_id}
                  </option>
                ))}
            </select>
          </label>
          {!create && (
            <button
              type="button"
              onClick={() => {
                review("替换全部硬前驱", {
                  ...stamp(),
                  ...pin,
                  action: "set_deps",
                  after,
                });
              }}
            >
              更新依赖
            </button>
          )}
        </>
      )}
      {(create || actions.includes("set_policy")) && (
        <>
          <label>
            优先级 −100 至 100
            <input
              type="number"
              min={-100}
              max={100}
              value={priority}
              onChange={(e) => {
                setPriority(e.target.value);
              }}
            />
          </label>
          <label>
            <input
              type="checkbox"
              checked={heat || solo}
              disabled={heat}
              onChange={(e) => {
                setSolo(e.target.checked);
              }}
            />{" "}
            禁止合包
          </label>
          {create ? (
            <button
              type="button"
              disabled={!valid || !uuid.test(project) || !uuid.test(issue)}
              onClick={() => {
                review("声明 Workflow · 不创建 Run", {
                  ...stamp(),
                  action: "declare",
                  project_id: project,
                  issue_id: issue,
                  workflow_id: heat
                    ? "evolis-development"
                    : "evolis-release-promote",
                  after,
                  priority: Number(priority),
                  no_pack: heat || solo,
                });
              }}
            >
              声明节点
            </button>
          ) : (
            <button
              type="button"
              disabled={!valid}
              onClick={() => {
                review("调序与合包约束 · 不改变队列的硬限制", {
                  ...stamp(),
                  ...pin,
                  action: "set_policy",
                  priority: Number(priority),
                  no_pack: heat || solo,
                });
              }}
            >
              更新优先级与策略
            </button>
          )}
        </>
      )}
      {!create && actions.includes("bind") && (
        <>
          <label>
            已入队的热测 Run ID
            <input
              value={source}
              onChange={(e) => {
                setSource(e.target.value);
              }}
            />
          </label>
          <button
            type="button"
            disabled={!isId(source)}
            onClick={() => {
              review("绑定现有来源", {
                ...stamp(),
                ...pin,
                action: "bind",
                run_id: source,
              });
            }}
          >
            绑定来源
          </button>
        </>
      )}
      {!create && actions.includes("remove") && (
        <button
          type="button"
          onClick={() => {
            review("移除未启动节点", {
              ...stamp(),
              ...pin,
              action: "remove",
              confirm: "remove-unstarted",
            });
          }}
        >
          移除节点
        </button>
      )}
      {!create && n && !actions.length && (
        <p>服务端未开放节点编辑。核对绑定、前驱或发车位。</p>
      )}
      {!create &&
        previous &&
        n?.source_run_id &&
        n.lifecycle === "ready" &&
        !view.paused &&
        !view.dispatch_slot && (
          <button
            type="button"
            onClick={() => {
              review("请求单车先行 · 新代次且禁止合包，旧尾批必须重验", {
                ...pin,
                ...stamp(),
                action: "select_first",
                source_run_id: n.source_run_id ?? "",
                expected_target_epoch: view.target_epoch,
                expected_queue_revision: view.queue_revision,
                previous_tail_operation_id: previous,
                confirm: "select-single-before-tail",
              });
            }}
          >
            请求在历史尾批前单发
          </button>
        )}
    </section>
  );
}
