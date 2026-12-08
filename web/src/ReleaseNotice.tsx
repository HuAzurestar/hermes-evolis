import { useQuery } from "@tanstack/react-query";
import { getReleaseNotice } from "./api/client.js";

export default function ReleaseNotice({ profile }: { profile: string }) {
  const { data, isError } = useQuery({
    // This listener-wide check is not invalidated by Profile events.
    queryKey: ["release-notice", profile],
    queryFn: () => getReleaseNotice(profile),
    staleTime: 60_000,
    refetchInterval: (query) => (query.state.data?.checking ? 3_000 : 60_000),
  });
  const message =
    !isError && data?.update
      ? `Evolis ${data.update.version} (${data.update.channel}) is available; running ${data.current_version}.`
      : null;
  return (
    <p
      role="status"
      className={message ? "text-sm font-medium text-slate-700" : "sr-only"}
    >
      {message}
    </p>
  );
}
