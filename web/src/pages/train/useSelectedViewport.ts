import { useEffect, useRef } from "react";

// Keep the selected card visible after a relayout without stealing keyboard focus.
export function useSelectedViewport(id?: string, revision?: number) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!id) return;
    const card = ref.current?.querySelector("[aria-pressed=true]");
    if (card && typeof card.scrollIntoView === "function")
      card.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [id, revision]);
  return ref;
}
