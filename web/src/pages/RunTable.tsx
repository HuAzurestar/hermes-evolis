import { useLayoutEffect, useRef } from "react";
import { type Sort, shortIds, compactTime, type RowView } from "./runRows.js";
import { OpenSession } from "./OpenSession.js";
import { statusLabels, worksetStatus } from "./RunWorkset.js";

const columns = [
  "Status",
  "Title",
  "Issue",
  "Project",
  "WF",
  "Task",
  "PR",
  "Sess",
  "Updated",
  "ID",
] as const;
const scroll = new Map<string, number>();
export function RunTable({
  rows,
  end,
  profile,
  listKey,
  sort,
  setSort,
  selected,
  select,
  href,
  now,
}: {
  rows: RowView[];
  end: React.RefObject<HTMLDivElement | null>;
  profile: string;
  listKey: string;
  sort?: Sort;
  setSort: (v: Sort) => void;
  selected?: string;
  select: (id: string) => void;
  href: (id: string) => string;
  now: Date;
}) {
  const ids = shortIds(rows.map((row) => row.values.ID));
  const box = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (box.current) box.current.scrollTop = scroll.get(listKey) ?? 0;
  }, [listKey]);
  return (
    <div
      className="run-list"
      ref={box}
      onScroll={(e) => scroll.set(listKey, e.currentTarget.scrollTop)}
    >
      <table aria-label="Runs">
        <thead>
          <tr>
            {columns.map((key) => (
              <th
                key={key}
                scope="col"
                aria-sort={
                  sort?.key === key
                    ? sort.dir === 1
                      ? "ascending"
                      : "descending"
                    : undefined
                }
              >
                {key === "Sess" ? (
                  key
                ) : (
                  <button
                    type="button"
                    onClick={() => {
                      setSort({
                        key,
                        dir:
                          sort?.key === key
                            ? -sort.dir
                            : key === "Updated"
                              ? -1
                              : 1,
                      });
                    }}
                  >
                    {key}
                    {sort?.key === key && (sort.dir === 1 ? " ↑" : " ↓")}
                  </button>
                )}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map(
            ({
              values: v,
              run,
              status,
              reason,
              attention,
              issueHref,
              prHref,
              workflow,
            }) => {
              const activity = worksetStatus(run);
              const active = selected === v.ID;
              return (
                <tr
                  key={v.ID}
                  data-id={v.ID}
                  aria-selected={active}
                  onClick={(event) => {
                    if (
                      event.target instanceof Element &&
                      !event.target.closest("a,button,input,select") &&
                      !window.getSelection()?.toString()
                    ) {
                      select(v.ID);
                      event.currentTarget
                        .querySelector<HTMLAnchorElement>("th a")
                        ?.focus({ preventScroll: true });
                    }
                  }}
                >
                  <td
                    title={[status, attention.status, attention.next]
                      .filter(Boolean)
                      .join(" · ")}
                  >
                    <strong data-bucket={status}>{status}</strong>
                    {reason !== status &&
                      status !== "Running" &&
                      status !== "Succeeded" && <small>{reason}</small>}
                    {activity && (
                      <span className="sr-only">{statusLabels[activity]}</span>
                    )}
                  </td>
                  <th scope="row">
                    <a
                      onKeyDown={(event) => {
                        if (
                          !(event.target instanceof Element) ||
                          !event.target.closest("tbody") ||
                          !["ArrowDown", "ArrowUp"].includes(event.key) ||
                          event.altKey ||
                          event.ctrlKey ||
                          event.metaKey ||
                          event.shiftKey
                        )
                          return;
                        event.preventDefault();
                        const index = rows.findIndex(
                          (x) => x.run.run_id === selected,
                        );
                        const next = Math.max(
                          0,
                          Math.min(
                            rows.length - 1,
                            index + (event.key === "ArrowDown" ? 1 : -1),
                          ),
                        );
                        if (!rows[next]) return;
                        select(rows[next].run.run_id);
                        const target = box.current
                          ?.querySelectorAll<HTMLAnchorElement>("tbody th a")
                          .item(next);
                        target?.focus({ preventScroll: true });
                        target?.scrollIntoView({
                          block: "nearest",
                          inline: "nearest",
                        });
                      }}

                      href={href(v.ID)}
                      title={run.summary || v.Title}
                      aria-current={active ? "page" : undefined}
                      onClick={(event) => {
                        if (
                          event.button === 0 &&
                          !event.altKey &&
                          !event.metaKey &&
                          !event.shiftKey &&
                          !event.ctrlKey
                        ) {
                          event.preventDefault();
                          select(v.ID);
                        }
                      }}
                    >
                      {v.Title}
                    </a>
                  </th>
                  <td title={v.Issue}>
                    {issueHref ? (
                      <a
                        href={issueHref}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        {v.Issue}
                      </a>
                    ) : (
                      v.Issue || "—"
                    )}
                  </td>
                  <td title={run.project_id ?? v.Project}>
                    {v.Project || "—"}
                  </td>
                  <td title={v.WF}>{workflow}</td>
                  <td title={`${v.Task} · ${run.state}`}>{v.Task || "—"}</td>
                  <td>
                    {prHref ? (
                      <a
                        href={prHref}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        #{v.PR}
                      </a>
                    ) : v.PR >= 0 ? (
                      `#${v.PR}`
                    ) : (
                      "—"
                    )}
                  </td>
                  <td>
                    <OpenSession profile={profile} {...run} compact icon />
                  </td>
                  <td title={run.updated_at ?? undefined}>
                    {compactTime(run.updated_at, now)}
                  </td>
                  <td>
                    <code title={v.ID}>{ids.get(v.ID)}</code>
                  </td>
                </tr>
              );
            },
          )}
        </tbody>
      </table>
      <div ref={end} aria-hidden="true" />
    </div>
  );
}
