import { useQuery } from "@tanstack/react-query";
import { listRunsLite } from "./api/client.js";

export function ApprovalLabel({ profile }: { profile: string }) {
  const { data } = useQuery({
    queryKey: [profile, "runs", "approval-count"],
    queryFn: () => listRunsLite(profile, { limit: 1 }),
    staleTime: 15000,
    retry: false,
    refetchInterval: ({ state }) =>
      state.data?.complete === false && state.dataUpdateCount < 5
        ? 3000
        : false,
  });
  const count = data?.answerable_count ?? 0;
  return (
    <>
      Approvals &amp; input
      <span id="pending-approval-count" aria-live="polite">
        {count > 0 && <span className="approval-count"> {count}</span>}
      </span>
    </>
  );
}
