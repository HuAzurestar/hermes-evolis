import { useState, type ReactNode } from "react";
import { Owner, Progress, Status, Trusted } from "./Details.js";
import { missing, type Endpoint, type Observation } from "./projection.js";

type Column<T> = {
  label: string;
  value: (row: T) => string | number;
  cell?: (row: T) => ReactNode;
};
export function eventColumns(root: string): Column<Observation>[] {
  return [
    {
      label: "业务目的与对象 · 方向 · 结果",
      value: (e) => e.purpose + e.target,
      cell: (e) => (
        <span className="gw-purpose">
          <strong>
            {e.purpose} · {e.target}
          </strong>
          <span>
            {e.caller} → {e.executor}
          </span>
          <span>
            <Status event={e} /> · {e.result}
          </span>
        </span>
      ),
    },
    {
      label: "Owner / Run",
      value: (e) => e.owner?.run_id ?? "",
      cell: (e) => <Owner event={e} root={root} />,
    },
    {
      label: "端点 / 传输",
      value: (e) => e.endpoint,
      cell: (e) => (
        <>
          {e.endpoint}
          <br />
          <span className="gw-hint">
            {e.kind} · {e.transport}
          </span>
        </>
      ),
    },
    {
      label: "Stage",
      value: (e) => e.stages.map(([name]) => name).join(),
      cell: (e) => <Progress event={e} />,
    },

    {
      label: "最后可信时间",
      value: (e) => (e.trusted ? Date.parse(e.trusted) : 0),
      cell: (e) => <Trusted value={e.trusted} />,
    },
  ];
}
export const endpointColumns: Column<Endpoint>[] = [
  {
    label: "Endpoint",
    value: (e) => e.key,
    cell: (e) => (
      <span className="gw-purpose">
        <strong>{e.key}</strong>
        <span>{e.purpose}</span>
      </span>
    ),
  },
  {
    label: "调用者 → 服务对象",
    value: (e) => e.caller,
    cell: (e) => (
      <>
        {e.caller} → {e.service}
      </>
    ),
  },
  { label: "健康采样", value: () => missing },
  { label: "Transport", value: (e) => e.transport },
  {
    label: "Events · 可见",
    value: (e) => e.events.length,
    cell: (e) => e.events.length || "—",
  },
  {
    label: "投递拒绝",
    value: (e) => e.events.filter((event) => event.status === "Failed").length,
    cell: (e) =>
      e.kind === "Wake" &&
      e.events.length &&
      !e.events.some((event) => event.status === "Unknown")
        ? e.events.filter((event) => event.status === "Failed").length
        : "—",
  },
  {
    label: "最后可信时间",
    value: (e) => (e.trusted ? Date.parse(e.trusted) : 0),
    cell: (e) => <Trusted value={e.trusted} />,
  },
];

type Sort = { index: number; direction: number };
export function Grid<T extends { key: string }>({
  rows,
  columns,
  selected,
  select,
  empty,
  heading,
  identify,
}: {
  rows: T[];
  columns: Column<T>[];
  selected: string | null;
  select: (id: string) => void;
  empty: string;
  heading: string;
  identify: (row: T) => string;
}) {
  const [sort, setSort] = useState<Sort[]>([]);
  const sorted = [...rows].sort((a, b) => {
    for (const { index, direction } of sort) {
      const get = columns[index].value;
      const x = get(a),
        y = get(b);
      if (x !== y) return direction * (x < y ? -1 : 1);
    }
    return 0;
  });
  return (
    <div className="gw-scroll">
      <table aria-label={heading}>
        <thead>
          <tr>
            {columns.map(({ label }, index) => {
              const position = sort.findIndex((s) => s.index === index);
              const direction = sort[position]?.direction;
              return (
                <th
                  key={label}
                  scope="col"
                  aria-sort={
                    position === 0
                      ? direction === 1
                        ? "ascending"
                        : "descending"
                      : undefined
                  }
                >
                  <button
                    type="button"
                    onClick={(e) => {
                      const next = {
                        index,
                        direction: direction === 1 ? -1 : 1,
                      };
                      setSort(
                        e.shiftKey && sort.length && sort[0].index !== index
                          ? [sort[0], next]
                          : [next],
                      );
                    }}
                  >
                    {label}
                    {position >= 0 &&
                      ` ${direction === 1 ? "↑" : "↓"}${sort.length > 1 ? position + 1 : ""}`}
                  </button>
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody>
          {sorted.map((row, i) => (
            <tr
              key={row.key}
              data-selected={row.key === selected}
              onClick={(e) => {
                if (
                  e.target instanceof Element &&
                  !e.target.closest("a,button")
                )
                  select(row.key);
              }}
            >
              {columns.map(({ label, cell, value }, j) => (
                <td key={label}>
                  {j === 0 ? (
                    <button
                      type="button"
                      aria-label={`查看 ${identify(row)}`}
                      aria-pressed={row.key === selected}
                      onClick={() => {
                        select(row.key);
                      }}
                      onKeyDown={(e) => {
                        if (e.key !== "ArrowDown" && e.key !== "ArrowUp")
                          return;
                        e.preventDefault();
                        const offset = e.key === "ArrowDown" ? 1 : -1;
                        const next =
                          i + offset < 0 ? undefined : sorted.at(i + offset);
                        if (!next) return;
                        select(next.key);
                        const tr = e.currentTarget.closest("tr");
                        const sibling =
                          offset === 1
                            ? tr?.nextElementSibling
                            : tr?.previousElementSibling;
                        sibling?.querySelector("button")?.focus();
                      }}
                    >
                      {cell ? cell(row) : value(row)}
                    </button>
                  ) : cell ? (
                    cell(row)
                  ) : (
                    value(row)
                  )}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      {!rows.length && (
        <p role="status" className="gw-empty">
          {empty}
        </p>
      )}
    </div>
  );
}
