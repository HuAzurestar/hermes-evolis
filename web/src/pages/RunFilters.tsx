import { useState } from "react";
import {
  readFilters,
  sorts,
  states,
  statuses,
  statusLabels,
  worksetSearch,
} from "./RunWorkset.js";
import { linkClass, buttonClass, fieldClass } from "./readViews.js";
export function RunFilters({ search, root }: { search: string; root: string }) {
  const filters = readFilters(search);
  const [open, setOpen] = useState(false);
  return (
    <>
      <div className="flex flex-wrap gap-3 items-center text-xs">
        <h1 className="font-semibold text-lg">Runs</h1>{" "}
        <nav
          aria-label="Quick Run filters"
          className="flex flex-wrap items-center gap-2 text-sm"
        >
          {(["", ...statuses] as const).map((status) => {
            const params = new URLSearchParams(search);
            if (status) params.set("status", status);
            else params.delete("status");
            return (
              <a
                key={status}
                className="rounded-full border border-slate-500/40 px-3 py-1 hover:underline aria-[current=page]:bg-blue-700 aria-[current=page]:text-white"
                aria-current={
                  (filters.status ?? "") === status ? "page" : undefined
                }
                href={`${root}/runs${worksetSearch(params.toString())}`}
              >
                {status ? statusLabels[status] : "All"}
              </a>
            );
          })}
          <a className={linkClass} href={`${root}/approvals`}>
            Pending approvals &amp; input
          </a>
        </nav>
        <button
          type="button"
          aria-expanded={open}
          onClick={() => {
            setOpen(!open);
          }}
        >
          Workset filters {open ? "−" : "+"}
        </button>
      </div>
      {open && (
        <div>
          {" "}
          <p className="text-sm">
            Active is a Run filter, not proof of model execution. Inactive Runs
            may still need your input. Completed Runs are separate.
          </p>
          <form
            method="get"
            action={`${root}/runs`}
            className="flex flex-wrap items-end text-sm gap-3"
            onSubmit={(event) => {
              event.preventDefault();
              const params = new URLSearchParams();
              for (const [key, value] of new FormData(event.currentTarget)) {
                if (typeof value === "string" && value.trim())
                  params.set(key, value.trim());
              }
              window.history.pushState(
                null,
                "",
                `${root}/runs${params.size ? `?${params}` : ""}`,
              );
              window.dispatchEvent(new PopStateEvent("popstate"));
            }}
          >
            <label className="grid gap-1">
              Status
              <select
                className={fieldClass}
                name="status"
                defaultValue={filters.status ?? ""}
              >
                <option value="">All</option>
                {statuses.map((status) => (
                  <option key={status} value={status}>
                    {statusLabels[status]}
                  </option>
                ))}
              </select>
            </label>
            <label className="grid gap-1">
              Task state
              <select
                className={fieldClass}
                name="state"
                defaultValue={filters.state ?? ""}
              >
                <option value="">All</option>
                {states.map((state) => (
                  <option key={state}>{state}</option>
                ))}
              </select>
            </label>
            <label className="grid gap-1">
              Workflow
              <input
                className={fieldClass}
                name="workflow_id"
                defaultValue={filters.workflow_id ?? ""}
              />
            </label>
            <label className="grid gap-1">
              Sort
              <select
                className={fieldClass}
                name="sort"
                defaultValue={filters.sort ?? "active_first"}
              >
                {Object.entries(sorts).map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <button className={buttonClass} type="submit">
              Apply filters
            </button>
            <a className={linkClass} href={`${root}/runs`}>
              Clear
            </a>
          </form>
        </div>
      )}
    </>
  );
}
