import { useRef, useState } from "react";
import {
  useIsFetching,
  useIsMutating,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import {
  submitFleet,
  trainQuery,
  type Entry,
  type Car,
} from "../../api/fleet.js";
import { DashboardReadError } from "../../api/request.js";
import { dashboardMeta } from "../../route.js";
import { graph, state } from "./layout.js";
import "./flow.css";

type Change =
  | { action: "dependencies"; run_id: string; after: string[] }
  | { action: "packing"; node_id: string | null; no_pack: boolean };

function sameEdges(ids: string[], other: string[]) {
  const set = new Set(ids);
  return set.size === other.length && other.every((id) => set.has(id));
}

function verified(row: Entry, edit: Change) {
  if (edit.action === "dependencies")
    return row.nodes.some(
      (n) => n.run_id === edit.run_id && sameEdges(n.after, edit.after),
    );
  if (!edit.node_id) return row.no_pack === edit.no_pack;
  return row.nodes.some(
    (n) => n.run_id === edit.node_id && n.no_pack === edit.no_pack,
  );
}

function failure(error: unknown) {
  if (error instanceof DashboardReadError) {
    if (error.status === 409) return "列车版本或状态已变化，请核对后重新编辑。";
    if (error.status === 403) return "无操作权限。";
    if (error.status === 400) return "修改无效，请检查依赖和节点状态。";
  }
  return "无法确认修改结果，请刷新列车核对。";
}

function useEdits(profile: string, train: Entry, locked: boolean) {
  const client = useQueryClient();
  const query = trainQuery(profile);
  const fetching = useIsFetching({ queryKey: query.queryKey });
  const mutationKey = [profile, "train", train.train_id, "edit"];
  const pending = useIsMutating({ mutationKey });
  const csrf = dashboardMeta("csrf");
  const reason =
    !csrf || train.legacy
      ? "只读"
      : train.reservation
        ? "发车位已预留"
        : !train.paused
          ? "暂停发车后可编辑"
          : train.target === "main"
            ? "主分支只读"
            : "";
  const mutation = useMutation({
    mutationKey,
    retry: false,
    networkMode: "always",
    mutationFn: async (edit: Change) => {
      const stamp = {
        train_id: train.train_id,
        expected_revision: train.revision,
        idempotency_key: crypto.randomUUID(),
      };
      const receipt = await submitFleet(profile, csrf, { ...stamp, ...edit });
      await client.cancelQueries({ queryKey: query.queryKey });
      const rows = await client.query({ ...query, staleTime: 0 });
      const row = rows.find((r) => r.train_id === train.train_id);
      if (!row || row.revision !== receipt.revision || !verified(row, edit))
        throw new Error("Readback mismatch");
      return row.revision;
    },
    onError: async () => {
      await client.invalidateQueries({ queryKey: query.queryKey });
    },
  });
  const disabled =
    locked || !!reason || fetching > 0 || pending > 0 || mutation.isPending;
  return { reason, disabled, mutation };
}

function Candidates({
  train,
  node,
  label,
  disabled,
  save,
}: {
  train: Entry;
  node: Car;
  label: (id: string) => string;
  disabled: boolean;
  save: (after: string[]) => void;
}) {
  const [after, setAfter] = useState(node.after);
  const [search, setSearch] = useState("");
  const { children, valid } = graph(train.nodes);
  if (!valid) return <small role="alert">依赖不完整或存在环。</small>;
  // Every descendant would introduce a cycle, even outside the focused view.
  const excluded = new Set([node.run_id]);
  for (const key of excluded)
    for (const child of children.get(key) ?? []) excluded.add(child.run_id);
  const chosen = new Set(after);
  const candidates = train.nodes.filter(
    (n) =>
      chosen.has(n.run_id) ||
      (!excluded.has(n.run_id) &&
        n.status !== "ejected" &&
        n.status !== "replaced"),
  );
  const term = search.trim().toLowerCase();
  const visible = candidates.filter(
    (n) =>
      !term || (label(n.run_id) + " " + n.run_id).toLowerCase().includes(term),
  );
  return (
    <div className="v10-candidates">
      {candidates.length > 6 && (
        <input
          type="search"
          aria-label="搜索前置工作项"
          placeholder="搜索前置工作项"
          value={search}
          onChange={(e) => {
            setSearch(e.target.value);
          }}
        />
      )}
      <div className="v10-options">
        {visible.map((n) => (
          <label key={n.run_id} title={n.run_id}>
            <input
              type="checkbox"
              checked={chosen.has(n.run_id)}
              disabled={
                disabled || (!chosen.has(n.run_id) && chosen.size >= 500)
              }
              onChange={(e) => {
                setAfter(
                  e.target.checked
                    ? [...after, n.run_id]
                    : after.filter((id) => id !== n.run_id),
                );
              }}
            />
            <span>
              {label(n.run_id)}
              <small>
                {state(n)} · {n.run_id.slice(-8)}
              </small>
            </span>
          </label>
        ))}
        {!visible.length && (
          <small>{term ? "未找到匹配项" : "暂无可选前置"}</small>
        )}
      </div>
      <small>已选 {after.length} 项 · 已排除自身及所有下游</small>
      <button
        type="button"
        className="v10-primary"
        disabled={disabled || sameEdges(node.after, after)}
        onClick={() => {
          save(after);
        }}
      >
        保存依赖
      </button>
    </div>
  );
}

export function DependencyEditor({
  profile,
  train,
  node,
  label,
  locked = false,
}: {
  profile: string;
  train: Entry;
  node?: Car;
  label: (id: string) => string;
  locked?: boolean;
}) {
  const { reason, disabled, mutation } = useEdits(profile, train, locked);
  const trigger = useRef<HTMLButtonElement>(null);
  const [draft, setDraft] = useState<number>();
  const editable =
    node && (node.status === "pending" || node.status === "completed");
  const solo = node ? node.no_pack : train.no_pack;
  const open = draft === train.revision;
  if (!node && (train.legacy || typeof train.no_pack !== "boolean"))
    return null;
  if (node && !editable) return null;
  return (
    <div className="v10-editor">
      <div className="v10-edits">
        {node && (
          <button
            type="button"
            ref={trigger}
            aria-expanded={open}
            aria-disabled={disabled}
            disabled={!!reason || locked}
            onClick={() => {
              if (disabled) return;
              setDraft(open ? undefined : train.revision);
              mutation.reset();
            }}
          >
            {open ? "取消编辑" : "编辑依赖"}
          </button>
        )}
        <button
          type="button"
          aria-pressed={solo}
          disabled={!!reason || locked || open}
          aria-disabled={disabled || open}
          onClick={() => {
            if (!disabled)
              mutation.mutate({
                action: "packing",
                node_id: node?.run_id ?? null,
                no_pack: !solo,
              });
          }}
        >
          {!node && "整车"}
          {solo ? "恢复合包" : "改为单发"}
        </button>
      </div>
      {node && reason && <small>{reason}</small>}
      {node && train.no_pack && (
        <small>整车单发中，节点偏好在恢复合包后生效。</small>
      )}
      {node && !train.no_pack && node.effective_no_pack && !node.no_pack && (
        <small>当前工作流仅支持单发。</small>
      )}
      {node && open && (
        <Candidates
          train={train}
          node={node}
          label={label}
          disabled={disabled}
          save={(after) => {
            if (disabled) return;
            trigger.current?.focus({ preventScroll: true });
            mutation.mutate({
              action: "dependencies",
              run_id: node.run_id,
              after,
            });
          }}
        />
      )}
      {mutation.isPending && <small role="status">正在核对…</small>}
      {mutation.isError && (
        <small role="alert" className="warn">
          {failure(mutation.error)}
        </small>
      )}
      {mutation.data === train.revision && (
        <small className="pass" role="status">
          已核对 r{train.revision}
        </small>
      )}
    </div>
  );
}
