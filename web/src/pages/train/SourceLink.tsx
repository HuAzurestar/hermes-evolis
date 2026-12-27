import type { Candidate } from "../../api/fleet.js";

export function SourceLink({ item }: { item?: Candidate | null }) {
  const url = item?.source_url;
  if (!url || !/^https:\/\/[a-z0-9.-]+(:\d+)?\//i.test(url)) return null;
  return (
    <a
      className="v10-source-link"
      href={url}
      target="_blank"
      rel="noopener noreferrer"
      aria-label={`打开原页面 · ${item.number}`}
    >
      打开原页面 ↗
    </a>
  );
}
