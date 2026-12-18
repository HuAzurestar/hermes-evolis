import type { Snapshot } from "./types.js";
import { Id, Ids } from "./Graph.js";

const splitReason = {
  no_pack: "Solo policy",
  line_overlap: "Overlapping lines",
  stable_single: "Stable target",
  size_limit: "Batch size limit",
};
const reason = {
  dependencies: "Dependencies",
  pending: "Pending",
  ejected: "Ejected",
  replaced: "Replaced",
};
export function Assembly({
  graph,
  queue,
  plan,
  selected,
  select,
}: Snapshot & { selected?: string; select?: (id: string) => void }) {
  return (
    <>
      <h2>Departure preview</h2>
      {queue ? (
        <p>
          Ready · <Ids ids={queue.ready} />
        </p>
      ) : (
        <p>Queue unavailable</p>
      )}
      {plan ? (
        <ol className="mt-3">
          {plan.assembly.batches.map((batch, index) => (
            <li
              className="train-batch"
              key={batch.cars.map((c) => c.run_id).join("-")}
            >
              <div className="flex flex-wrap items-center justify-between gap-1">
                <h3>预演批次 {index + 1}</h3>
                <span className="text-xs">
                  {batch.cars.length === 1
                    ? "单发预演 · 无需合包"
                    : batch.can_prepack
                      ? "Can prepack"
                      : "Prepack blocked"}
                </span>
              </div>
              {batch.split && (
                <p className="text-xs text-slate-600">
                  Split · {splitReason[batch.split.reason]}{" "}
                  <Ids ids={batch.split.related_run_ids} />
                </p>
              )}
              {batch.cars.map((car) => (
                <div
                  key={car.run_id}
                  className="mt-2 border-t border-slate-200 pt-2"
                >
                  <div className="flex justify-between gap-2">
                    {select ? (
                      <button
                        type="button"
                        className="segment"
                        aria-pressed={selected === car.run_id}
                        onClick={() => {
                          select(car.run_id);
                        }}
                      >
                        <Id id={car.run_id} />
                      </button>
                    ) : (
                      <Id id={car.run_id} />
                    )}
                    {car.no_pack && <span>no_pack</span>}
                  </div>
                  <p className="font-mono text-xs text-slate-600">
                    {car.fixed_tag} · <Id id={car.head_sha} />
                  </p>
                </div>
              ))}
              {batch.waiting_for_landing.length > 0 && (
                <p className="train-warn mt-2">
                  Awaiting landing · <Ids ids={batch.waiting_for_landing} />
                </p>
              )}
            </li>
          ))}
          {!plan.assembly.batches.length && <li>No planned batches.</li>}
        </ol>
      ) : (
        <p>Batch plan unavailable</p>
      )}
      <h3 className="mt-4">Queue admission blockers</h3>
      {queue ? (
        queue.blocked.length ? (
          queue.blocked.map((item) => (
            <p key={item.run_id}>
              <Id id={item.run_id} /> · {reason[item.reason]}{" "}
              <Ids ids={item.wait_for} />
            </p>
          ))
        ) : (
          <p>No queue blockers.</p>
        )
      ) : (
        <p>Blockers unavailable</p>
      )}
      {graph && (
        <p className="mt-2">
          Startable · <Ids ids={graph.dag.startable} />
        </p>
      )}
      <p className="mt-2 text-xs text-slate-600">
        仅为分批预演，不代表已发车。启动、隔离和回滚须走原生流程。
      </p>
    </>
  );
}
