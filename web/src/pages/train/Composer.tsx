import { SourceLink } from "./SourceLink.js";
import { useEffect, useRef, type ReactNode } from "react";
import type {
  Candidate,
  Workspace,
  Discovery,
  Entry,
} from "../../api/fleet.js";
import {
  changed,
  tabs,
  useWorkspaceList,
  useResults,
  useDraft,
  type Selection,
  type Intent,
} from "./saveFleet.js";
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
type Kind = keyof typeof tabs;
type Option = { id: string; label: string };

function description(i: Candidate) {
  return [tabs[i.kind], i.scope, i.number, i.title, i.native_id].join(" · ");
}
function Membership({
  title,
  options,
  selected,
  update,
}: {
  title: string;
  options: Option[];
  selected: string[];
  update: (ids: string[]) => void;
}) {
  return (
    <>
      <label>
        {title}
        <select
          value=""
          onChange={(e) => {
            update([...selected, e.target.value]);
          }}
        >
          <option value="" disabled>
            {options.length ? "选择并添加…" : "暂无可选项"}
          </option>
          {options.map((o) => (
            <option key={o.id} value={o.id} disabled={selected.includes(o.id)}>
              {o.label}
            </option>
          ))}
        </select>
      </label>
      {selected.map((id) => (
        <button
          key={id}
          title={id}
          className="max-w-full truncate"
          onClick={() => {
            update(selected.filter((v) => v !== id));
          }}
        >
          {options.find((o) => o.id === id)?.label ?? id} ×
        </button>
      ))}
    </>
  );
}
// prettier-ignore
function WorkspaceSelect({ profile, choose, scope }: { profile: string; choose: (value: Workspace | null) => void; scope: Workspace | null }) {
  const { connection, setName, load, requested, list, missing } = useWorkspaceList(profile, scope, choose);
  return (
    <>
      <div className="v10-row">
        <input
          aria-label="Multica 连接"
          placeholder="已保存的 Multica 连接名"
          value={connection}
          onChange={(e) => {
            setName(e.target.value);
            load("");
            choose(null);
          }}
        />
        <button
          className="shrink-0"
          disabled={!connection.trim() || list.isFetching}
          onClick={() => {
            if (requested) void list.refetch();
            else load(connection.trim());
          }}
        >
          {list.isFetching ? "查询中…" : "获取工作区"}
        </button>
      </div>
      {missing && <small>未配置默认 Multica 连接，请到 Projects / Integrations 配置，或切换到 Run / GitHub。</small>}
      {list.isError && <small role="alert">工作区查询失败，请检查连接和权限。</small>}
      {list.data && (
        <label>
          工作区
          <select
            value={scope?.workspace_id ?? ""}
            onChange={(e) => {
              choose(e.target.value ? { connection: requested, workspace_id: e.target.value } : null);
            }}
          >
            <option value="">{list.data.workspaces.length ? "选择工作区" : "没有可用工作区"}</option>
            {list.data.workspaces.map((w) => (
              <option key={w.id} value={w.id}>
                {w.name || w.slug || w.id}
              </option>
            ))}
          </select>
        </label>
      )}
    </>
  );
}
// prettier-ignore
function Results({
  profile,
  filter,
  picks,
  train,
  toggle,
}: {
  profile: string;
  filter: Omit<Discovery, "cursor" | "keyword">;
  picks: Selection[];
  train?: Entry;
  toggle: (s: Selection) => void;
}) {
  const { args, workflow, plan, input, set, page, data, history, next, ready, q, transitioning } = useResults(profile, filter);
  return (
    <>
      {(args.kind === "multica_issue" || args.kind === "github_issue") && (
        <label>
          占位工作流
          <select
            value={workflow}
            onChange={(e) => {
              plan(e.target.value === "evolis-development" ? "evolis-development" : "evolis-release-promote");
            }}
          >
            <option value="evolis-development">开发 · evolis-development</option>
            <option value="evolis-release-promote">晋级 · evolis-release-promote</option>
          </select>
        </label>
      )}
      <input
        aria-label="搜索来源"
        placeholder="搜索标题、工单编号、PR 或标签"
        maxLength={160}
        value={input}
        onChange={(e) => {
          set(e.target.value);
          page([]);
        }}
      />
      <div className="v10-row v10-pages">
        <small>
          {data?.search_scope === "profile" ? "全 Profile 搜索" : data?.search_scope === "repository" ? "全仓搜索" : "本页筛选"} · 每页 {args.limit} 项
        </small>
        <button
          aria-label="上一页"
          disabled={!history.length || transitioning}
          onClick={() => { page(history.slice(0, -1)); }}
        >
          ‹
        </button>
        第 {history.length + 1} 页
        <button
          aria-label="下一页"
          disabled={!next || transitioning}
          onClick={() => { if (next) page([...history, next]); }}
        >
          ›
        </button>
      </div>
      {transitioning && data && <small role="status">更新中…</small>}
      {data?.association_only && <small>仅关联到列车，不参与发车。</small>}
      {ready && q.isError ? (
        <p role="alert">
          候选不可用，请检查权限。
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
        <p>本页没有匹配项。</p>
      ) : (
        data.items.map((item) => {
          const selected = picks.find((p) => p.item.key === item.key);
          const exists = train?.associations?.some(a => a.key === item.key) || train?.nodes.some((n) => n.source?.key === item.key || (item.kind === "run" && n.run_id === item.native_id));
          const allowed = data.association_only || (item.kind === "run" ? item.can_bind : item.can_declare);
          return (
            <div key={item.key} className="v10-source-row">
            <button
              className="v10-entry"
              title={description(item)}
              aria-pressed={!!selected}
              disabled={transitioning || exists || (!allowed && !selected)}
              onClick={() => {
                toggle(
                  selected ?? {
                    item,
                    query: args,
                    workflow,
                    nodeId: crypto.randomUUID().replaceAll("-", ""),
                  },
                );
              }}
            >
              <span>{exists ? "已加入" : selected ? "☑" : allowed ? "□" : "只读"}</span>
              <b>{item.title}</b>
              <small>
                {item.number} · {item.kind === "run" ? item.native_id.slice(-7) : item.scope}
              </small>
            </button>
            <SourceLink item={item} />
            </div>
          );
        })
      )}
    </>
  );
}
// prettier-ignore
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
  const form = useDraft(profile, train);
  const { branches, sourceRepo, github, filter, toggle, draft, invalid, pending } = form;
  const { picks, select, base, scoped, data, options, slugs, executable } = form;
  const { scope, setScope, kind, tab, project, filterProject, setRepo } = form;
  const { name, rename, projects, bind, profiles, assign, target, choose } = form;
  return (
    <Modal label={train ? `组装列车 / ${train.name}` : "新建列车"} busy={busy} close={close}>
      <fieldset disabled={busy}>
        <div className="v10-picker">
          <section>
            <div className="flex flex-wrap gap-1" aria-label="来源类型">
              {(Object.keys(tabs) as Kind[]).map((k) => (
                <button
                  style={{ padding: "7px 8px", fontSize: 13 }}
                  key={k}
                  aria-pressed={kind === k}
                  onClick={() => { tab(k); }}
                >
                  {tabs[k]}
                </button>
              ))}
            </div>
            {kind === "run" && <label><input type="checkbox" checked={form.hotOnly} onChange={e=>{form.setHotOnly(e.target.checked);}}/> 只看可绑定热测 Run</label>}
            {kind === "multica_issue" && (
              <WorkspaceSelect
                profile={profile}
                scope={scope}
                choose={(value) => {
                  setScope(value);
                  filterProject("");
                }}
              />
            )}
            {github ? (
              <label>
                来源仓库
                <select
                  value={sourceRepo}
                  onChange={(e) => { setRepo(e.target.value); }}
                >
                  {slugs.map((r) => (
                    <option key={r}>{r}</option>
                  ))}
                </select>
              </label>
            ) : (
              <label>
                按项目检索
                <select
                  value={project}
                  onChange={(e) => { filterProject(e.target.value); }}
                >
                  <option value="">全部项目</option>
                  {options.map((o) => (
                    <option key={o.id} value={o.id}>
                      {o.label}
                    </option>
                  ))}
                </select>
              </label>
            )}
            {kind === "multica_issue" && !filter.workspace ? (
              <small>请选择工作区以检索工单，或切换到 Run / GitHub。</small>
            ) : github && !sourceRepo ? (
              <small>没有可用的来源仓库。</small>
            ) : (
              <Results key={JSON.stringify(filter)} {...{ profile, filter, picks, train, toggle }} />
            )}
          </section>
          <section>
            <div className="v10-row">
              <b>已选工作项 {picks.length}</b>
              <small>车内已有 {train?.nodes.length ?? 0} 项</small>
            </div>
            <div className="v10-chosen">
              {!picks.length && (
                <small>
                  可跨页选择 Issue 占位或添加热测 Run。
                  {pending.length > 0 && "选择对应 Run 后可绑定已有占位。"}
                </small>
              )}
              {picks.map((s) => {
                const item = s.item;
                const matches = pending.filter((n) => n.number === item.number && n.source?.project_id === item.project_id);
                return (
                  <div key={item.key}>
                    <button
                      className="v10-entry"
                      title={description(item)}
                      onClick={() => { toggle(s); }}
                    >
                      <b>
                        {item.number} · {item.title}
                      </b>
                      <small>
                        {item.kind === "run"
                          ? `Run · ${item.native_id.slice(-7)}`
                          : item.kind === "git_tag" || item.kind === "github_pr" ? "仅关联" : `${tabs[item.kind]} · ${s.workflow === "evolis-development" ? "开发" : "晋级"}占位`}{" "}
                        ×
                      </small>
                    </button>
                    {item.kind === "run" && matches.length > 0 && (
                      <label>
                        绑定占位
                        <select
                          value={s.bindTo ?? ""}
                          onChange={(e) => {
                            const id = e.target.value;
                            select((old) => old.map((v) => (v === s ? { ...v, bindTo: id || undefined } : v)));
                          }}
                        >
                          <option value="">独立添加 Run</option>
                          {matches.map((n) => (
                            <option key={n.run_id} value={n.run_id} disabled={picks.some((v) => v !== s && v.bindTo === n.run_id)}>
                              {n.number} · {n.title}
                            </option>
                          ))}
                        </select>
                      </label>
                    )}
                  </div>
                );
              })}
            </div>
            <label>
              列车名称
              <input
                value={name}
                maxLength={160}
                placeholder="输入列车名称"
                onChange={(e) => { rename(e.target.value); }}
              />
            </label>
            <Membership title="关联项目" options={form.memberships} selected={projects} update={bind} />
            {!data?.workspace && (
              <button
                onClick={() => { tab("multica_issue"); }}
              >
                从 Multica 工作区加载项目
              </button>
            )}
            <Membership
              title="关联 Profile"
              options={base.data?.profiles.map((id) => ({ id, label: id })) ?? []}
              selected={profiles}
              update={assign}
            />
            <label>
              执行仓库
              <select
                disabled={!executable}
                value={executable ?? ""}
                onChange={() => { choose(null); }}
              >
                {!executable && <option value="">暂无可执行仓库</option>}
                {slugs.map((r) => (
                  <option key={r} disabled={r !== executable}>
                    {r}
                  </option>
                ))}
              </select>
            </label>
            <label>
              目标分支
              <select
                value={target ?? ""}
                onChange={(e) => { choose(branches.find((b) => b === e.target.value) ?? null); }}
              >
                <option value="">未设置 · 草稿可留空</option>
                {target && !branches.includes(target) && <option disabled>{target}</option>}
                {branches.map((b) => (
                  <option key={b}>{b}</option>
                ))}
              </select>
            </label>
            <small>执行 Profile · {profile}</small>
            {(base.isFetching || scoped.isFetching) && <p role="status">正在加载目录…</p>}
            {(base.isError || scoped.isError) && (
              <p role="alert">
                目录加载失败。
                <button
                  onClick={() => { void (base.isError ? base : scoped).refetch(); }}
                >
                  重试
                </button>
              </p>
            )}
          </section>
        </div>
        <div className="v10-row v10-foot">
          <small>{invalid || "逐项保存，失败时保留已保存项。关联项目和 Profile 不改变执行目标。"}</small>
          <button onClick={close}>取消</button>
          <button
            className="v10-primary"
            disabled={!draft.name || !!invalid || (!changed(train, draft) && !picks.length)}
            onClick={() => { save({ type: "save", draft, picks, train }); }}
          >
            {busy ? "正在核对…" : "保存并停发"}
          </button>
        </div>
      </fieldset>
    </Modal>
  );
};
