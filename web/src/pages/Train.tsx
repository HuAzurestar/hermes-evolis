import { useEffect, useState, useRef, lazy, Suspense } from "react";
import { useQuery } from "@tanstack/react-query";
import { trainQuery, type Entry } from "../api/fleet.js";
import { dashboardMeta } from "../route.js";
import { Canvas } from "./train/Canvas.js";
import { Composer, Modal } from "./train/Composer.js";
import { blocked } from "./train/layout.js";
import { applyFleet, type Intent } from "./train/saveFleet.js";
import "./train/v10.css";
export { trainQuery, trainQuery as trainPreview };
const Legacy = lazy(async () => ({
  default: (await import("./train/Board.js")).Board,
}));
function progress(t: Entry) {
  const done = t.nodes.filter((n) => n.status === "landed").length;
  const count = t.nodes.length;
  return {
    done,
    count,
    status: !count
      ? "草稿"
      : done === count
        ? "已完成"
        : t.paused
          ? "不发车"
          : t.nodes.some(blocked)
            ? "等待处理"
            : "运行中",
  };
}
function bindings(t: Entry) {
  return `项目 ${t.projects.join(" / ") || "未关联"} · Profile ${t.profiles.join(" / ") || "未关联"}`;
}
function Switcher({
  entries,
  current,
  disabled,
  readOnly,
  create,
  choose,
}: {
  entries: Entry[];
  current?: Entry;
  disabled: boolean;
  readOnly: boolean;
  create: () => void;
  choose: (id: string) => void;
}) {
  const [open, show] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    function away(e: Event) {
      if (e.target instanceof Node && !ref.current?.contains(e.target))
        show(false);
    }
    function escape(e: KeyboardEvent) {
      if (e.key === "Escape") show(false);
    }
    document.addEventListener("pointerdown", away);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", away);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);
  return (
    <div ref={ref} className="v10-switch">
      <button
        disabled={disabled}
        className="v10-title"
        aria-expanded={open}
        onClick={() => {
          show(!open);
        }}
      >
        {current?.name ?? "选择列车"} ⌄
      </button>
      {open && (
        <div className="v10-menu">
          <small>切换列车 / 按项目和阶段查看</small>
          {entries.map((t) => {
            const { done, count, status } = progress(t);
            return (
              <button
                key={t.train_id}
                disabled={disabled}
                aria-pressed={t === current}
                onClick={() => {
                  show(false);
                  choose(t.train_id);
                }}
              >
                <span className="v10-row">
                  <strong>{t.name}</strong>
                  <b className={t.paused ? "plan" : "pass"}>● {status}</b>
                </span>
                <small>{bindings(t)}</small>
                <small>
                  {t.target ?? "无目标"} · {done} / {count} 落地 · {t.train_id}
                </small>
                <span className="v10-bar">
                  <span style={{ width: `${(100 * done) / (count || 1)}%` }} />
                </span>
              </button>
            );
          })}
          <button
            className="plan"
            disabled={disabled || readOnly}
            onClick={() => {
              show(false);
              create();
            }}
          >
            ＋ 新建列车
          </button>
        </div>
      )}
    </div>
  );
}
export default function Train(props: { profile: string; root: string }) {
  return <Workspace key={props.profile} {...props} />;
}
function Workspace({ profile, root }: { profile: string; root: string }) {
  const query = useQuery(trainQuery(profile));
  const params = new URLSearchParams(window.location.search);
  const [chosen, choose] = useState(params.get("train"));
  const [node, select] = useState(params.get("node") ?? "");
  const [dag, setDag] = useState(false);
  const [dialog, open] = useState<
    "new" | "settings" | "legacy" | { toggle: Entry } | Entry
  >();
  const [notice, report] = useState<{ ok: boolean; message: string }>();
  const [busy, setBusy] = useState(false);
  const active = useRef<AbortController | null>(null);
  useEffect(
    () => () => {
      active.current?.abort();
    },
    [],
  );
  const entries = query.data ?? [];
  const current =
    chosen === null ? entries[0] : entries.find((t) => t.train_id === chosen);
  const csrf = dashboardMeta("csrf");
  const disabled =
    busy || query.isFetching || query.isError || notice?.ok === false;
  const locked = disabled || !csrf;
  const editable =
    current?.paused && !current.legacy && !current.reservation && csrf;
  function switchTo(id: string) {
    const url = new URL(window.location.href);
    url.searchParams.set("train", id);
    url.searchParams.delete("node");
    window.history.replaceState(null, "", url);
    choose(id);
    select("");
    setDag(false);
    if (notice?.ok) report(undefined);
  }
  function refresh() {
    report(undefined);
    void query.refetch();
  }
  function close() {
    open(undefined);
  }
  async function save(intent: Intent) {
    if (active.current || locked) return;
    const control = new AbortController();
    active.current = control;
    setBusy(true);
    try {
      const result = await applyFleet(profile, csrf, intent, control.signal);
      if (control.signal.aborted) return;
      if (result.id && result.id !== current?.train_id) switchTo(result.id);
      report(result);
      close();
      await query.refetch();
    } finally {
      active.current = null;
      setBusy(false);
    }
  }
  const stats = current && progress(current),
    blocks = current?.nodes.filter(blocked) ?? [];
  function assemble() {
    open(current && editable ? current : "settings");
  }
  return (
    <div className="v10" aria-label="合并列车" role="region">
      <div className="v10-row v10-head">
        <Switcher
          entries={entries}
          current={current}
          disabled={busy}
          readOnly={locked}
          create={() => {
            open("new");
          }}
          choose={switchTo}
        />
        {current && stats && (
          <div className="v10-status">
            <b
              className={
                current.paused ? "plan" : blocks.length ? "warn" : "pass"
              }
            >
              {stats.status}
            </b>
            <small>
              {stats.done}/{stats.count} 落地 · {current.target ?? "无目标"} · r
              {current.revision}
            </small>
          </div>
        )}
        <div className="v10-row v10-tabs">
          <button
            aria-pressed={!dag}
            onClick={() => {
              setDag(false);
            }}
          >
            四泳道
          </button>
          <button
            aria-pressed={dag}
            onClick={() => {
              setDag(true);
            }}
          >
            依赖 DAG
          </button>
        </div>
        {current && (
          <button className="plan" disabled={busy} onClick={assemble}>
            {editable ? "＋ 组装列车" : "查看组装"}
          </button>
        )}
        <button
          aria-label="刷新列车"
          disabled={busy || query.isFetching}
          onClick={refresh}
        >
          ↻
        </button>
        {current && (
          <>
            <button
              className={blocks.length ? "warn" : ""}
              disabled={!blocks.length}
              onClick={() => {
                select(blocks[0].run_id);
              }}
            >
              阻塞 {blocks.length}
            </button>
            <button
              disabled={
                locked ||
                (!current.nodes.length && current.paused) ||
                (!current.target && !editable)
              }
              className={current.paused ? "v10-primary" : ""}
              onClick={() => {
                if (current.target) open({ toggle: current });
                else assemble();
              }}
            >
              {!current.target
                ? "补全目标"
                : current.paused
                  ? "恢复发车"
                  : "暂停发车"}
            </button>
          </>
        )}
      </div>
      {!csrf && (
        <p className="v10-message">只读 · 需要操作员权限才能组装或启停列车。</p>
      )}
      {notice && (
        <p role={notice.ok ? "status" : "alert"} className="v10-message">
          {notice.message}
        </p>
      )}
      {query.isError ? (
        <p role="alert" className="v10-empty">
          列车数据不可用，请刷新重试。
        </p>
      ) : query.isPending ? (
        <p className="v10-empty">正在读取列车…</p>
      ) : current?.nodes.length ? (
        <Canvas
          key={current.train_id}
          {...{ profile, root, train: current, dag, setDag, id: node, select }}
        />
      ) : (
        <div className="v10-empty">
          <strong>
            {current
              ? "空列车 · 尚未组装"
              : entries.length
                ? "请选择有效列车"
                : "尚无列车"}
          </strong>
          {current ? (
            <>
              <p>{bindings(current)}</p>
              <p>尚无工作项。{editable ? "点击「组装列车」选择来源。" : ""}</p>
            </>
          ) : (
            <button
              className="v10-primary"
              disabled={locked}
              onClick={() => {
                open("new");
              }}
            >
              ＋ 新建列车
            </button>
          )}
        </div>
      )}
      {(dialog === "new" ||
        (typeof dialog === "object" && "train_id" in dialog)) && (
        <Composer
          profile={profile}
          busy={busy}
          train={dialog === "new" ? undefined : dialog}
          close={close}
          save={(intent) => {
            void save(intent);
          }}
        />
      )}
      {current && dialog === "settings" && (
        <Modal label={`当前组装 / ${current.name}`} busy={busy} close={close}>
          <section className="v10-summary">
            <p>{bindings(current)}</p>
            <p>
              {profile} · {current.target ?? "未设置目标"} · r{current.revision}
            </p>
            <p>
              {current.legacy
                ? "旧队列，使用原生控制。"
                : current.reservation
                  ? "发车位已预留，组装只读。"
                  : !current.paused
                    ? "暂停后可编辑。"
                    : "只读"}
            </p>
            {current.legacy && current.train_id === "default-develop" && (
              <button
                onClick={() => {
                  open("legacy");
                }}
              >
                原生控制与回执
              </button>
            )}
            {current.nodes.map((n) => (
              <p key={n.run_id}>
                {n.run_id} · {n.fixed_tag ?? n.status}
              </p>
            ))}
          </section>
        </Modal>
      )}
      {current && typeof dialog === "object" && "toggle" in dialog && (
        <Modal
          label={dialog.toggle.paused ? "恢复发车" : "暂停发车"}
          busy={busy}
          close={close}
        >
          <section className="v10-summary">
            {dialog.toggle.name} · {profile} → {dialog.toggle.target} · r
            {dialog.toggle.revision}
            <p>
              只变更本列车的调度状态，不代表已发车或已落地，不中断在途操作。
            </p>
            <button
              disabled={
                locked ||
                dialog.toggle.train_id !== current.train_id ||
                dialog.toggle.revision !== current.revision
              }
              onClick={() => {
                void save({
                  type: dialog.toggle.paused ? "resume" : "pause",
                  train: dialog.toggle,
                });
              }}
            >
              确认{dialog.toggle.paused ? "恢复" : "暂停"}
            </button>
          </section>
        </Modal>
      )}
      {dialog === "legacy" && current?.train_id === "default-develop" && (
        <Modal
          label="默认队列 · develop"
          busy={false}
          close={() => {
            close();
            refresh();
          }}
        >
          <Suspense fallback="加载中…">
            <Legacy
              {...{ root, profile }}
              readOnly={locked}
              back={() => {
                close();
                refresh();
              }}
            />
          </Suspense>
        </Modal>
      )}
    </div>
  );
}
