import { useInfiniteQuery } from "@tanstack/react-query";
import { listRuns } from "../api/client.js";
import type { components, operations } from "../api.js";

type Filters = Omit<
  NonNullable<operations["listRuns"]["parameters"]["query"]>,
  "cursor" | "limit" | "view"
>;
export const statuses = ["active", "completed", "inactive"] as const;
export const states = ["C", "P", "R", "Q", "B", "E", "F", "S"] as const;
export const sorts = {
  active_first: "Execution eligible first",
  created_desc: "Newest created",
  updated_desc: "Recently updated",
} as const;

function readFilters(search: string): Filters {
  const params = new URLSearchParams(search);
  const status = statuses.find((value) => value === params.get("status"));
  const state = states.find((value) => value === params.get("state"));
  const sort = (Object.keys(sorts) as (keyof typeof sorts)[]).find(
    (value) => value === params.get("sort"),
  );
  const workflow_id = params.get("workflow_id")?.trim();
  return {
    ...(status && { status }),
    ...(state && { state }),
    ...(sort && { sort }),
    ...(workflow_id && { workflow_id }),
  };
}

export function worksetSearch(search: string) {
  const params = new URLSearchParams(readFilters(search));
  return params.size ? `?${params}` : "";
}

export function useRunWorkset(
  profile: string,
  search: string,
  forRail = false,
) {
  const filters = readFilters(search);
  return useInfiniteQuery({
    queryKey: [profile, "runs", "infinite", filters],
    refetchOnMount: !forRail,
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) =>
      listRuns(profile, { ...filters, cursor: pageParam, view: "workbench" }),
    refetchInterval: ({ state }) =>
      state.data?.pages.some((page) => page.complete === false) ? 3000 : false,
    getNextPageParam: (last, _pages, _param, used) =>
      last.next_cursor !== null && !used.includes(last.next_cursor)
        ? last.next_cursor
        : undefined,
  });
}

export function worksetRows(pages?: components["schemas"]["RunPage"][]) {
  const seen = new Set<string>();
  return (
    pages?.flatMap((page) =>
      page.items.filter((item) => {
        if (seen.has(item.run_id)) return false;
        seen.add(item.run_id);
        return true;
      }),
    ) ?? []
  );
}

export { readFilters };
