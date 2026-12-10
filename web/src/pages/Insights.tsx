import { DailyInsights } from "./DailyInsights.js";
import { useQuery } from "@tanstack/react-query";
import type { components } from "../api.js";
import { getInsights } from "../api/client.js";
import {
  IndexUnavailable,
  ReadError,
  cellClass,
  indexUnavailable,
  linkClass,
} from "./readViews.js";

type Schema = components["schemas"];
type Metrics = Schema["HealthMetrics"];
const integer = new Intl.NumberFormat();
const decimal = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const percent = new Intl.NumberFormat(undefined, {
  style: "percent",
  maximumFractionDigits: 1,
});
const metrics = [
  ["runs_observed", "Runs observed", integer],
  ["completion_rate", "Completion rate", percent],
  ["friction_free_first_pass_rate", "Friction-free first pass", percent],
  ["friction_density", "Friction density", decimal],
  ["waste_rate", "Waste rate", percent],
  ["silent_false_run_count", "Silent false runs", integer],
] as const satisfies readonly (readonly [
  keyof Metrics,
  string,
  Intl.NumberFormat,
])[];

const errorLabels: Record<Schema["ErrorClassCount"]["error_class"], string> = {
  network_transient: "Transient network",
  host_approval: "Host approval",
  state_desync: "State desync",
  idle_spin: "Idle spin",
  validation_contract: "Contract validation",
  model_provider: "Model provider",
  timeout: "Timeout",
  permission_policy: "Permission policy",
};
const frictionLabels: Record<Schema["FrictionCount"]["friction_code"], string> =
  {
    F1: "F1",
    F2: "F2",
    F3: "F3",
    F4: "F4 · Long hang",
    F5: "F5",
    F6: "F6",
    F7: "F7 · False-running",
  };
const dimensionLabels: Record<Schema["HealthBreakdown"]["dimension"], string> =
  {
    workflow: "Workflow",
    model: "Model",
    agent_runtime: "Agent runtime",
  };

function metric(value: number | null, formatter: Intl.NumberFormat) {
  return value === null ? "—" : formatter.format(value);
}

function CountChart({
  title,
  rows,
}: {
  title: string;
  rows: { label: string; count: number }[];
}) {
  const max = rows.reduce((largest, { count }) => Math.max(largest, count), 1);
  return (
    <section className="space-y-2">
      <h2 className="text-lg font-semibold">{title}</h2>
      {rows.length === 0 ? (
        <p>No observations.</p>
      ) : (
        <ul className="space-y-2">
          {rows.map(({ label, count }) => (
            <li
              key={label}
              className="grid grid-cols-[minmax(7rem,1fr)_2fr_auto] items-center gap-3 text-sm"
            >
              <span>{label}</span>
              <span
                aria-hidden="true"
                className="block h-2 rounded bg-slate-500/20"
              >
                <span
                  className="block h-full rounded bg-sky-600 dark:bg-sky-400"
                  style={{ width: `${String((count / max) * 100)}%` }}
                />
              </span>
              <span className="tabular-nums">{integer.format(count)}</span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

export default function Insights({
  profile,
  root,
}: {
  profile: string;
  root: string;
}) {
  const insights = useQuery({
    queryKey: [profile, "insights"],
    queryFn: () => getInsights(profile),
    refetchInterval: ({ state }) =>
      indexUnavailable(state.error) ? 3000 : false,
  });
  const data = insights.data;
  return (
    <section className="space-y-6">
      <h1 className="text-2xl font-semibold">Insights</h1>
      <DailyInsights profile={profile} root={root} />
      {insights.isPending && <p role="status">Loading insights…</p>}
      {indexUnavailable(insights.error) && <IndexUnavailable />}
      {insights.isError && !indexUnavailable(insights.error) && (
        <ReadError
          message="Could not load insights."
          retry={() => {
            void insights.refetch();
          }}
        />
      )}
      {data && (
        <>
          {data.runs_observed === 0 && <p>No runs observed.</p>}
          <dl className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {metrics.map(([key, label, formatter]) => (
              <div key={key} className="rounded border border-slate-500/30 p-3">
                <dt className="text-sm">{label}</dt>
                <dd className="text-xl font-semibold tabular-nums">
                  {metric(data[key], formatter)}
                </dd>
              </div>
            ))}
          </dl>
          <p className="text-sm">— means the metric could not be computed.</p>
          <div className="grid gap-6 md:grid-cols-2">
            <CountChart
              title="Error classes"
              rows={data.error_classes.map(({ error_class, count }) => ({
                label: errorLabels[error_class],
                count,
              }))}
            />
            <CountChart
              title="Friction codes"
              rows={data.friction_codes.map(({ friction_code, count }) => ({
                label: frictionLabels[friction_code],
                count,
              }))}
            />
          </div>
          <section className="space-y-2">
            <h2 className="text-lg font-semibold">Breakdowns</h2>
            {data.breakdowns.length === 0 ? (
              <p>No breakdowns available.</p>
            ) : (
              <div className="overflow-x-auto">
                <table
                  aria-label="Health breakdowns"
                  className="w-full text-left text-sm"
                >
                  <thead>
                    <tr>
                      {[
                        "Dimension",
                        "Group",
                        ...metrics.map(([, label]) => label),
                      ].map((label) => (
                        <th key={label} scope="col" className={cellClass}>
                          {label}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {data.breakdowns.map((row) => (
                      <tr key={JSON.stringify([row.dimension, row.key])}>
                        <td className={cellClass}>
                          {dimensionLabels[row.dimension]}
                        </td>
                        <th scope="row" className={cellClass}>
                          {row.key}
                        </th>
                        {metrics.map(([key, , formatter]) => (
                          <td key={key} className={cellClass}>
                            {metric(row.metrics[key], formatter)}
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
          <section className="space-y-2">
            <h2 className="text-lg font-semibold">Friction hotspots</h2>
            {data.hotspots.length === 0 ? (
              <p>No hotspots observed.</p>
            ) : (
              <div className="overflow-x-auto">
                <table
                  aria-label="Friction hotspots"
                  className="w-full text-left text-sm"
                >
                  <thead>
                    <tr>
                      {[
                        "Repository",
                        "Workflow",
                        "Task",
                        "Subtype",
                        "Detections",
                        "Run revisions",
                      ].map((label) => (
                        <th key={label} scope="col" className={cellClass}>
                          {label}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {data.hotspots.map((row) => (
                      <tr
                        key={JSON.stringify([
                          row.repository,
                          row.workflow,
                          row.task,
                          row.subtype,
                        ])}
                      >
                        <td className={cellClass}>{row.repository}</td>
                        <td className={cellClass}>{row.workflow}</td>
                        <td className={cellClass}>{row.task ?? "Run-level"}</td>
                        <th scope="row" className={cellClass}>
                          {row.subtype}
                        </th>
                        <td className={cellClass}>
                          {integer.format(row.count)}
                        </td>
                        <td className={cellClass}>
                          {row.drilldown.length === 0 ? (
                            "—"
                          ) : (
                            <ul className="space-y-1">
                              {row.drilldown.map(({ run_id, revision }) => (
                                <li key={`${run_id}:${String(revision)}`}>
                                  <a
                                    className={`${linkClass} break-all`}
                                    href={`${root}/runs/${encodeURIComponent(run_id)}?revision=${String(revision)}`}
                                  >
                                    {run_id} · revision {revision}
                                  </a>
                                </li>
                              ))}
                            </ul>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </>
      )}
    </section>
  );
}
