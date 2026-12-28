import type { Entry } from "../../api/fleet.js";
import { Disclosure } from "../../Disclosure.js";
import { partitionTrain } from "./projection.js";
import { SchedulingHistory } from "./SchedulingHistory.js";
import { state } from "./layout.js";

export function TrainHistory({ train }: { train: Entry }) {
  const { archive } = partitionTrain(train.nodes);
  return (
    <footer className="p-3">
      {!!archive.length && (
        <Disclosure title={`历史归档 · ${archive.length} 项`}>
          <ol className="max-h-64 overflow-auto">
            {archive.map((n) => (
              <li key={n.run_id}>
                {[
                  n.number,
                  n.title || n.source?.title || n.fixed_tag || "历史工作项",
                  state(n),
                  n.landing_sha,
                ]
                  .filter(Boolean)
                  .join(" · ")}
              </li>
            ))}
          </ol>
        </Disclosure>
      )}
      <SchedulingHistory train={train} />
    </footer>
  );
}
