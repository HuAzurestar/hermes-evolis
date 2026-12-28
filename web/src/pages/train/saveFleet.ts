import { useState, useEffect } from "react";
import { dashboardMeta } from "../../route.js";
import { getIntegrations, multicaDiagnostic } from "../../api/client.js";
import {
  useQueryClient,
  keepPreviousData,
  useQuery,
  queryOptions,
} from "@tanstack/react-query";
import {
  catalog,
  pick,
  repository,
  type Workspace,
  type Catalog,
} from "../../api/fleet.js";
import {
  fleet,
  detailedFleet,
  sources,
  type Candidate,
  type Discovery,
  type Workflow,
  submitFleet,
  type Source,
  type Settings,
  type Entry,
  type Command,
} from "../../api/fleet.js";
import { DashboardReadError } from "../../api/request.js";
export type Selection = {
  item: Candidate;
  query: Discovery;
  workflow: Workflow;
  nodeId: string;
  bindTo?: string;
};
async function pinned(profile: string, item: Candidate, signal: AbortSignal) {
  const page = await sources(profile, { keyword: item.native_id }, signal);
  const source = page.items.find(
    (s) => s.run_id === item.native_id && s.version === item.version,
  );
  if (!source) throw new DashboardReadError(409);
  return source;
}
export type Intent =
  | {
      type: "save";
      draft: Settings;
      picks: (Source | Selection)[];
      train?: Entry;
    }
  | { type: "pause" | "resume"; train: Entry };
function equal(a: string[], b: string[]) {
  return JSON.stringify([...a].sort()) === JSON.stringify([...b].sort());
}
function matches(t: Entry, d: Settings) {
  return (
    t.name === d.name &&
    t.target === d.target &&
    equal(t.projects, d.projects) &&
    equal(t.profiles, d.profiles)
  );
}
export function changed(t: Entry | undefined, d: Settings) {
  return !t || !matches(t, d);
}
export async function applyFleet(
  profile: string,
  csrf: string,
  plan: Intent,
  signal: AbortSignal,
) {
  let current = plan.train,
    added = 0;
  async function commit(command: Command, verify: (row: Entry) => boolean) {
    signal.throwIfAborted();
    const receipt = await submitFleet(profile, csrf, command);
    const rows =
      command.action === "associate"
        ? await detailedFleet(profile, signal)
        : await fleet(profile);
    const row = rows.find((r) => r.train_id === receipt.train_id);
    if (!row || row.revision !== receipt.revision || !verify(row))
      throw new Error("Readback mismatch");
    return row;
  }
  function stamp() {
    return {
      expected_revision: current?.revision ?? 0,
      idempotency_key: crypto.randomUUID(),
    };
  }
  try {
    if (plan.type === "save") {
      const { draft, picks } = plan;
      if (current && (!current.paused || current.legacy || current.reservation))
        throw new Error("Locked");
      if (!current || changed(current, draft)) {
        current = await commit(
          current
            ? {
                ...stamp(),
                action: "edit",
                train_id: current.train_id,
                ...draft,
              }
            : { ...stamp(), action: "create", ...draft },
          (t) => t.paused && matches(t, draft),
        );
      }
      for (const selection of picks) {
        if (current.target === "main") throw new Error("Invalid target");
        const train_id = current.train_id;
        if (
          "item" in selection &&
          (selection.item.kind === "github_pr" ||
            selection.item.kind === "git_tag")
        ) {
          const { item, query } = selection;
          current = await commit(
            {
              ...stamp(),
              train_id,
              action: "associate",
              query,
              key: item.key,
              version: item.version,
            },
            (t) =>
              t.paused &&
              !!t.associations?.some(
                (a) => a.key === item.key && a.version === item.version,
              ),
          );
        } else if ("item" in selection && selection.item.kind !== "run") {
          const { item, query, nodeId, workflow } = selection;
          if (!item.can_declare) throw new Error("Invalid source");
          current = await commit(
            {
              ...stamp(),
              train_id,
              action: "declare",
              node_id: nodeId,
              workflow,
              query,
              key: item.key,
              version: item.version,
              after: [],
              no_pack: false,
            },
            (t) =>
              t.paused &&
              t.nodes.some(
                (n) => n.run_id === nodeId && n.status === "pending",
              ),
          );
        } else {
          const item =
            "item" in selection
              ? await pinned(profile, selection.item, signal)
              : selection;
          const node = "item" in selection ? selection.bindTo : undefined;
          if (
            current.nodes.some((n) => n.run_id === item.run_id) ||
            (node &&
              !current.nodes.some(
                (n) => n.run_id === node && n.status === "pending",
              ))
          )
            throw new Error("Invalid selection");
          const base = {
            ...stamp(),
            train_id,
            run_id: item.run_id,
            version: item.version,
          };
          current = await commit(
            node
              ? { ...base, action: "bind", node_id: node }
              : {
                  ...base,
                  action: "add",
                  after: [],
                  priority: 0,
                  no_pack: false,
                },
            (t) =>
              t.paused &&
              (!node ||
                !t.nodes.some(
                  (n) => n.run_id === node || n.after.includes(node),
                )) &&
              t.nodes.some(
                (n) =>
                  n.run_id === item.run_id &&
                  n.head === item.head &&
                  n.fixed_tag === item.fixed_tag &&
                  n.status === "completed",
              ),
          );
        }
        added++;
      }
    } else {
      const train_id = plan.train.train_id;
      current = await commit(
        plan.type === "pause"
          ? {
              ...stamp(),
              train_id,
              action: "pause",
              reason: "Dashboard 暂停发车",
            }
          : { ...stamp(), train_id, action: "resume" },
        (t) => t.paused === (plan.type === "pause"),
      );
    }
    return {
      id: current.train_id,
      ok: true,
      message: `${current.name} · r${current.revision} 已核对${plan.type === "save" ? `，新增 ${added} 项，保持停发。` : "。"}`,
    };
  } catch (error) {
    const status = error instanceof DashboardReadError ? error.status : 0;
    const reason =
      status === 409
        ? "版本或来源冲突。"
        : status === 403
          ? "无操作权限。"
          : status === 400
            ? "参数或来源无效。"
            : "未能确认最后一次操作。";
    return {
      id: current?.train_id,
      ok: false,
      message: `${reason}已核对新增 ${added} 项${current ? `，最后确认 ${current.name} r${current.revision}` : ""}。后续操作已停止，请刷新核对后再编辑。`,
    };
  }
}

export const tabs = {
  multica_issue: "Multica Issue",
  github_issue: "GitHub Issue",
  github_pr: "GitHub PR",
  git_tag: "Git Tag",
  run: "Run",
};
type Kind = keyof typeof tabs;
function projectOptions(data?: Catalog) {
  return (
    data?.projects.map((p) => ({
      id: p.project_id,
      label: [p.number, p.name].filter(Boolean).join(" · "),
    })) ?? []
  );
}
export const pickerCache = { staleTime: 15000, gcTime: 300000 };
export function preferredWorkspace(
  rows: { id: string; is_default?: boolean }[],
) {
  const defaults = rows.filter((row) => row.is_default);
  return rows.length === 1
    ? rows[0].id
    : defaults.length === 1
      ? defaults[0].id
      : null;
}
export function useWorkspaceList(
  profile: string,
  scope: Workspace | null,
  choose: (value: Workspace | null) => void,
) {
  const saved = useQuery({
    queryKey: [profile, "integrations"],
    queryFn: () => getIntegrations(profile),
    retry: false,
  });
  const [name, setName] = useState<string>();
  const connection =
    name ??
    scope?.connection ??
    (saved.data?.enabled ? saved.data.default_connection : null) ??
    "";
  const [manual, load] = useState<string>();
  const requested = manual ?? connection;
  const list = useQuery({
    queryKey: [profile, "train-workspaces", requested],
    queryFn: () =>
      multicaDiagnostic(
        profile,
        "workspaces",
        { connection: requested },
        dashboardMeta("csrf"),
      ),
    enabled: !!requested && !!dashboardMeta("csrf"),
    ...pickerCache,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const preferred = preferredWorkspace(list.data?.workspaces ?? []);
  useEffect(() => {
    if (!scope && preferred && requested && !list.isError)
      choose({ connection: requested, workspace_id: preferred });
  }, [preferred, requested, scope, choose, list.isError]);
  return {
    connection,
    setName,
    load,
    requested,
    list,
    missing: saved.isSuccess && !connection,
  };
}
const firstPage: Discovery = {
  kind: "run",
  workspace: null,
  project_id: null,
  repository: null,
  limit: 5,
  hot_only: false,
  keyword: "",
  cursor: "",
};
export function pickerOptions(profile: string, args: Discovery = firstPage) {
  return queryOptions({
    queryKey: [profile, "train-pick", args],
    queryFn: ({ signal }) => pick(profile, args, signal),
    retry: false,
    ...pickerCache,
    refetchOnWindowFocus: false,
  });
}
export function useResults(
  profile: string,
  filter: Omit<Discovery, "cursor" | "keyword">,
) {
  const [input, set] = useState("");
  const [keyword, search] = useState("");
  const [history, page] = useState<string[]>([]);
  const [workflow, plan] = useState<Workflow>("evolis-development");
  useEffect(() => {
    const timer = setTimeout(() => {
      search(input.trim());
    }, 175);
    return () => {
      clearTimeout(timer);
    };
  }, [input]);
  const args = { ...filter, keyword, cursor: history.at(-1) ?? "" };
  const ready = keyword === input.trim();
  const q = useQuery({
    ...pickerOptions(profile, args),
    enabled: ready,
    placeholderData: keepPreviousData,
  });
  const data = q.data;
  const transitioning = !ready || q.isPlaceholderData;
  const next = data?.next_cursor;
  return {
    args,
    workflow,
    plan,
    input,
    set,
    page,
    data,
    history,
    next,
    transitioning,
    ready,
    q,
  };
}
export function useDraft(profile: string, train?: Entry) {
  const [name, rename] = useState(train?.name ?? "");
  const [projects, bind] = useState(train?.projects ?? []);
  const [profiles, assign] = useState(train?.profiles ?? []);
  const [target, choose] = useState<Settings["target"]>(train?.target ?? null);
  const [scope, setScope] = useState<Workspace | null>(null);
  const [kind, tab] = useState<Kind>("run");
  const [hotOnly, setHotOnly] = useState(false);
  const [project, filterProject] = useState("");
  const [repo, setRepo] = useState("");
  const [picks, select] = useState<Selection[]>([]);
  const base = useQuery({
    ...pickerCache,
    queryKey: [profile, "train-catalog"],
    queryFn: ({ signal }) => catalog(profile, null, signal),
    retry: false,
    refetchOnWindowFocus: false,
  });
  const scoped = useQuery({
    ...pickerCache,
    queryKey: [profile, "train-catalog", scope],
    queryFn: ({ signal }) => catalog(profile, scope, signal),
    enabled: !!scope,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const data = scope ? scoped.data : base.data;
  const options = projectOptions(
    kind === "multica_issue" && scope ? scoped.data : (data ?? base.data),
  );
  const memberships = [
    ...new Map(
      [...projectOptions(base.data), ...projectOptions(scoped.data)].map(
        (o) => [o.id, o],
      ),
    ).values(),
  ];
  const repos = base.data?.repositories ?? {};
  const slugs = Object.keys(repos);
  const executable = slugs.find(
    (r) => r.toLowerCase() === repository.toLowerCase() && repos[r].length,
  );
  const branches = executable ? repos[executable] : [];
  const sourceRepo = repo || executable || slugs[0];
  const client = useQueryClient();
  useEffect(() => {
    if (!sourceRepo) return;
    for (const kind of ["git_tag", "github_pr", "github_issue"] as const) {
      const args = { ...firstPage, kind, repository: sourceRepo };
      void client.query(pickerOptions(profile, args)).catch(() => undefined);
    }
  }, [profile, sourceRepo, client]);
  const github = kind !== "run" && kind !== "multica_issue";
  const filter = {
    kind,
    workspace: kind === "multica_issue" ? (data?.workspace ?? null) : null,
    repository: github ? sourceRepo : null,
    project_id: github ? null : project || null,
    limit: 5,
    hot_only: kind === "run" && hotOnly,
  };
  function toggle(s: Selection) {
    select((old) =>
      old.some((p) => p.item.key === s.item.key)
        ? old.filter((p) => p.item.key !== s.item.key)
        : [...old, s],
    );
  }
  const draft = { name: name.trim(), projects, profiles, target };
  const invalid =
    target === "main" && (picks.length || train?.nodes.length)
      ? "工作项仅支持 develop 或未设置目标。"
      : target && target !== train?.target && !branches.includes(target)
        ? "请核对仓库和目标分支。"
        : projects.length > 256 || profiles.length > 256
          ? "项目与 Profile 各限 256 个。"
          : "";
  const pending =
    train?.nodes.filter(
      (n) =>
        n.placeholder &&
        n.status === "pending" &&
        n.source?.kind === "multica_issue",
    ) ?? [];
  return {
    name,
    rename,
    projects,
    bind,
    profiles,
    assign,
    target,
    choose,
    scope,
    setScope,
    kind,
    tab,
    project,
    hotOnly,
    setHotOnly,
    filterProject,
    setRepo,
    picks,
    select,
    base,
    scoped,
    data,
    options,
    memberships,
    slugs,
    executable,
    branches,
    sourceRepo,
    github,
    filter,
    toggle,
    draft,
    invalid,
    pending,
  };
}
