import { useState } from "react";
import { WorkbenchShell } from "../../WorkbenchShell.js";
import { Lanes, Inspector } from "./Lanes.js";
import { example, projects, snapshots } from "./scenarios.js";

// No API client, writes, query keys, real Profile or credentials in this subtree.
export function Simulation({ exit }: { exit: () => void }) {
  const [project, setProject] = useState(0);
  const [train, setTrain] = useState(0);
  const [saved, save] = useState<
    Record<string, { step: number; selected?: string } | undefined>
  >({});
  const group = projects[project];
  const { id, keys } = group.trains[train];
  const state = saved[id] ?? { step: 0 };
  const board = example(keys, state.step);
  const current =
    board.tiles.find((t) => t.key === state.selected) ??
    board.tiles.find((t) => t.key === "pack") ??
    board.tiles[0];
  const [b, a, c, d] = keys;
  return (
    <div className="train-desk tw-simulation">
      <WorkbenchShell
        railLabel="模拟工作区"
        contextLabel="模拟节点详情"
        rail={
          <>
            <h1>模拟数据 · 非真实验收</h1>
            <label>
              项目{" "}
              <select
                aria-label="项目"
                value={project}
                onChange={(e) => {
                  setProject(+e.target.value);
                  setTrain(0);
                }}
              >
                {projects.map((item, i) => (
                  <option key={item.name} value={i}>
                    {item.name}
                  </option>
                ))}
              </select>
            </label>
            <label>
              列车{" "}
              <select
                aria-label="列车"
                value={train}
                onChange={(e) => {
                  setTrain(+e.target.value);
                }}
              >
                {group.trains.map((item, i) => (
                  <option key={item.id} value={i}>
                    {item.id} · {item.label}
                  </option>
                ))}
              </select>
            </label>
            <button type="button" onClick={exit}>
              返回真实数据
            </button>
          </>
        }
        context={
          <>
            <p className="tw-badge">模拟 · {id} · 只读</p>
            <Inspector tile={current} simulation />
            <section className="tw-summary">
              <h3>分批示例</h3>
              <p>
                {b} 单发 ·{" "}
                {snapshots[state.step].pack
                  ? `${a} + ${c} 共用 M`
                  : `${c}、${a} 分开发车`}
              </p>
              <p>
                {d} 只依赖 {b} 和 {c} 的落地回执。
              </p>
              <p>发车位 · {board.slot}</p>
            </section>
            <p>此处为独立的开发快照，不调用调度器，不创建 Run。</p>
          </>
        }
      >
        <div className="tw-toolbar tw-demo">
          <label>
            模拟场景{" "}
            <select
              aria-label="模拟场景"
              value={state.step}
              onChange={(e) => {
                save({ ...saved, [id]: { step: +e.target.value } });
              }}
            >
              {snapshots.map((s, i) => (
                <option key={s.label} value={i}>
                  {s.label}
                </option>
              ))}
            </select>
          </label>
          <b>示例 · {id} · 不可发车</b>
        </div>
        <Lanes
          key={id}
          board={board}
          selected={current}
          choose={(t) => {
            save({ ...saved, [id]: { ...state, selected: t.key } });
          }}
        />
      </WorkbenchShell>
    </div>
  );
}
