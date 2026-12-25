import { useState, useEffect, useRef, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  uuid,
  repository,
  sources,
  type Source,
  type Entry,
  type Settings,
} from "../../api/fleet.js";
import { changed, type Intent } from "./saveFleet.js";

export function Modal({
  label,
  busy,
  close,
  children,
}: {
  label: string;
  busy: boolean;
  close: () => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const box = ref.current;
    box?.showModal();
    return () => {
      box?.close();
    };
  }, []);
  return (
    <dialog
      className="v10-modal"
      ref={ref}
      aria-label={label}
      onCancel={(e) => {
        e.preventDefault();
        if (!busy) close();
      }}
    >
      <div className="v10-row v10-head">
        <strong>{label}</strong>
        <button disabled={busy} onClick={close}>
          关闭 ×
        </button>
      </div>
      {children}
    </dialog>
  );
}
function keys(text: string) {
  return [
    ...new Set(
      text
        .trim()
        .toLowerCase()
        .split(/[\s,，]+/)
        .filter(Boolean),
    ),
  ];
}
function description(i: Source) {
  return `${i.identifier || i.issue_id} · ${i.run_id} · ${i.fixed_tag} · ${i.project_id}`;
}
function Picker({
  profile,
  train,
  picks,
  toggle,
  projects,
}: {
  profile: string;
  train?: Entry;
  picks: Source[];
  toggle: (s: Source) => void;
  projects: string[];
}) {
  const [input, set] = useState({ keyword: "", issue: "", project: "" });
  const [filters, search] = useState(input);
  const [history, page] = useState<string[]>([]);
  useEffect(() => {
    if (filters === input) return;
    const timer = setTimeout(() => {
      search(input);
      page([]);
    }, 300);
    return () => {
      clearTimeout(timer);
    };
  }, [input, filters]);
  const valid =
    !input.project.trim() || uuid.test(input.project.trim().toLowerCase());
  const ready = filters === input && valid;
  const args = {
    keyword: filters.keyword.trim() || undefined,
    issue: filters.issue.trim() || undefined,
    project: filters.project.trim().toLowerCase() || undefined,
    cursor: history.at(-1),
  };
  const q = useQuery({
    queryKey: [profile, "train-sources", args],
    queryFn: ({ signal }) => sources(profile, args, signal),
    enabled: ready,
    retry: false,
    gcTime: 0,
    refetchOnWindowFocus: false,
  });
  const data = ready && q.isSuccess && !q.isFetching ? q.data : undefined;
  const next = data?.next_cursor;
  return (
    <section>
      <b>热测 Run</b> <small>当前 Profile · {profile} · 全范围查询</small>
      <input
        aria-label="搜索热测 Run"
        placeholder="搜索标题、工单编号、Run 或固定标签"
        maxLength={160}
        value={input.keyword}
        onChange={(e) => {
          set({ ...input, keyword: e.target.value });
        }}
      />
      <div className="v10-row">
        <input
          aria-label="按项目检索"
          list="v10-projects"
          placeholder="项目 UUID"
          value={input.project}
          onChange={(e) => {
            set({ ...input, project: e.target.value });
          }}
        />
        <datalist id="v10-projects">
          {projects.map((id) => (
            <option value={id} key={id} />
          ))}
        </datalist>
        <input
          aria-label="按工单检索"
          placeholder="工单号或 UUID"
          value={input.issue}
          maxLength={160}
          onChange={(e) => {
            set({ ...input, issue: e.target.value });
          }}
        />
      </div>
      <div className="v10-row v10-pages">
        <small>按 Run ID · 每页 5 项</small>
        <button
          aria-label="上一页"
          disabled={!ready || !history.length}
          onClick={() => {
            page(history.slice(0, -1));
          }}
        >
          ‹
        </button>
        第 {history.length + 1} 页
        <button
          aria-label="下一页"
          disabled={!next}
          onClick={() => {
            if (next) page([...history, next]);
          }}
        >
          ›
        </button>
      </div>
      {!valid ? (
        <p>请输入完整项目 UUID</p>
      ) : ready && q.isError ? (
        <p role="alert">
          候选不可用，请检查权限或重查。
          <button
            onClick={() => {
              if (history.length) page([]);
              else void q.refetch();
            }}
          >
            重新查询
          </button>
        </p>
      ) : !data ? (
        <p role="status">正在查询…</p>
      ) : !data.items.length ? (
        <p>没有匹配项，请更换关键词。</p>
      ) : (
        data.items.map((i) => {
          const exists = !!train?.nodes.some((n) => n.run_id === i.run_id);
          const selected = picks.some((p) => p.run_id === i.run_id);
          return (
            <button
              key={i.run_id}
              title={description(i)}
              className="v10-entry"
              aria-pressed={selected}
              disabled={exists}
              onClick={() => {
                toggle(i);
              }}
            >
              <span>{exists ? "已加入" : selected ? "☑" : "□"}</span>
              <b>{i.title || i.identifier}</b>
              <small>
                {i.identifier} · {i.run_id.slice(-7)}
              </small>
            </button>
          );
        })
      )}
    </section>
  );
}
export function Composer({
  profile,
  train,
  busy,
  close,
  save,
}: {
  profile: string;
  train?: Entry;
  busy: boolean;
  close: () => void;
  save: (i: Intent) => void;
}) {
  const [name, rename] = useState(train?.name ?? "");
  const [projects, bind] = useState(train?.projects.join(", ") ?? "");
  const [profiles, assign] = useState(train?.profiles.join(", ") ?? "");
  const [target, choose] = useState<Settings["target"]>(train?.target ?? null);
  const [picks, select] = useState<Source[]>([]);
  function toggle(item: Source) {
    select((old) =>
      old.some((i) => i.run_id === item.run_id)
        ? old.filter((i) => i.run_id !== item.run_id)
        : [...old, item],
    );
  }
  const draft = {
    name: name.trim(),
    projects: keys(projects),
    profiles: keys(profiles),
    target,
  };
  const invalid =
    draft.projects.some((p) => !uuid.test(p)) || draft.projects.length > 256
      ? "项目请填写 UUID（最多 256 个）"
      : draft.profiles.some((p) => !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(p)) ||
          draft.profiles.length > 256
        ? "请检查 Profile 名称（最多 256 个）"
        : target === "main" && (picks.length || train?.nodes.length)
          ? "热测 Run 只支持 develop，或留空保存。"
          : "";
  return (
    <Modal
      label={train ? `组装列车 / ${train.name}` : "新建列车"}
      busy={busy}
      close={close}
    >
      <fieldset disabled={busy}>
        <div className="v10-picker">
          <Picker
            {...{ profile, train, picks, toggle, projects: draft.projects }}
          />
          <section>
            <b>已选工作项 {picks.length}</b>
            <small>车内已有 {train?.nodes.length ?? 0} 项</small>
            <div className="v10-chosen">
              {picks.length ? (
                picks.map((i) => (
                  <button
                    className="v10-entry"
                    key={i.run_id}
                    onClick={() => {
                      toggle(i);
                    }}
                    title={description(i)}
                  >
                    <b>{i.title || i.identifier}</b>
                    <small>
                      {i.identifier} · {i.run_id.slice(-7)} ×
                    </small>
                  </button>
                ))
              ) : (
                <small>从左侧勾选，可跨页保留选择。</small>
              )}
            </div>
            <label>
              列车名称
              <input
                value={name}
                maxLength={160}
                onChange={(e) => {
                  rename(e.target.value);
                }}
                placeholder="输入列车名称"
              />
            </label>
            <label>
              关联项目
              <input
                value={projects}
                onChange={(e) => {
                  bind(e.target.value);
                }}
                placeholder="项目 UUID，逗号分隔"
              />
            </label>
            <label>
              关联 Profile
              <input
                value={profiles}
                onChange={(e) => {
                  assign(e.target.value);
                }}
                placeholder="名称，逗号分隔"
              />
            </label>
            <label>
              发布目标
              <select
                value={target ?? ""}
                onChange={(e) => {
                  choose(
                    e.target.value === "develop"
                      ? "develop"
                      : e.target.value === "main"
                        ? "main"
                        : null,
                  );
                }}
              >
                <option value="">未设置 · 草稿可留空</option>
                <option>develop</option>
                <option>main</option>
              </select>
            </label>
            <small>仓库 · {repository}</small>
          </section>
        </div>
        <div className="v10-row v10-foot">
          <small>
            {invalid ||
              "仅支持热测 Run · 逐项保存，失败时已保存项不回滚。关联不改变执行 Profile。"}
          </small>
          <button onClick={close}>取消</button>
          <button
            className="v10-primary"
            disabled={
              !draft.name ||
              !!invalid ||
              (!changed(train, draft) && !picks.length)
            }
            onClick={() => {
              save({ type: "save", draft, picks, train });
            }}
          >
            {busy ? "正在核对…" : "保存并停发"}
          </button>
        </div>
      </fieldset>
    </Modal>
  );
}
