import { useQuery } from "@tanstack/react-query";
import { runId, type Entry } from "../../api/fleet.js";
import { useRunWorkset, worksetRows } from "../RunWorkset.js";
import { readTrainRuns } from "./client.js";
import { partitionTrain } from "./projection.js";
import type { TrainLabel, TrainRun } from "./types.js";

export function trainLabel(
  title?: string | null,
  identifier?: string | null,
): TrainLabel {
  const summary = title?.trim() ?? "";
  const prefix = /^([A-Z][A-Z0-9_]*-\d+|#\d+)(?:\s*[:：]\s*|\s+)(.+)$/u.exec(
    summary,
  );
  const number = identifier?.trim() || prefix?.[1] || "";
  return {
    title: summary,
    number,
  };
}

export function trainLabels(train: Entry, runs: ReadonlyMap<string, TrainRun>) {
  const labels = new Map<string, TrainLabel>();
  for (const node of train.nodes) {
    const id = node.run_id;
    const run = node.placeholder ? undefined : runs.get(id);
    const label = trainLabel(
      node.title || node.source?.title || run?.summary,
      node.number || node.source?.number || run?.issue?.identifier,
    );
    const fallback = node.placeholder
      ? "待绑定 Run"
      : runId.test(id)
        ? `Run · ${id.slice(-8)}`
        : id;
    labels.set(id, {
      title: label.title || label.number || fallback,
      number: label.number || fallback,
    });
  }
  return {
    name: (id: string) => labels.get(id)?.title ?? "未知工作项",
    issue: (id: string) => labels.get(id)?.number ?? "未知工作项",
  };
}

export function useTrainLabels(profile: string, train: Entry, selected = "") {
  const workset = useRunWorkset(profile, "", true);
  const ids = new Set(
    train.nodes.filter((n) => !n.placeholder).map((n) => n.run_id),
  );
  const runs = new Map<string, TrainRun>();
  for (const run of worksetRows(workset.data?.pages)) {
    if (ids.has(run.run_id)) runs.set(run.run_id, run);
  }
  const { current } = partitionTrain(train.nodes);
  const visible = new Set(current.map((n) => n.run_id));
  if (selected) visible.add(selected);
  const missing = train.nodes
    .filter(
      (n) =>
        visible.has(n.run_id) &&
        !n.placeholder &&
        runId.test(n.run_id) &&
        !runs.has(n.run_id) &&
        !n.title,
    )
    .map((n) => n.run_id);
  const extra = useQuery({
    queryKey: [profile, "train", train.train_id, "labels", missing],
    queryFn: ({ signal }) => readTrainRuns(profile, missing, signal),
    enabled: !workset.isPending && missing.length > 0,
    retry: false,
    staleTime: 30000,
  });
  for (const r of extra.data ?? []) runs.set(r.run_id, r);
  return { runs, ...trainLabels(train, runs) };
}
