// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { ApprovalLabel } from "./ApprovalLabel.js";

it("marks pending approvals and clears the gold count on a runs invalidation", async () => {
  const client = new QueryClient();
  const box = document.createElement("div");
  const root = createRoot(box);
  let count = 2;
  const fetcher = vi.fn(() =>
    Promise.resolve(
      Response.json(
        { awaiting_human: 41, answerable_count: count },
        { headers: { "Content-Type": "application/vnd.evolis.run-lite+json" } },
      ),
    ),
  );
  vi.stubGlobal("fetch", fetcher);
  try {
    root.render(
      <QueryClientProvider client={client}>
        <a href="/approvals">
          <ApprovalLabel profile="default" />
        </a>
      </QueryClientProvider>,
    );
    await vi.waitFor(() => {
      expect(box.querySelector(".approval-count")?.textContent.trim()).toBe(
        "2",
      );
    });
    count = 0;
    await client.invalidateQueries({ queryKey: ["default", "runs"] });
    await vi.waitFor(() => {
      expect(box.textContent).toBe("Approvals & input");
    });
    expect(box.querySelector(".approval-count")).toBeNull();
    expect(fetcher).toHaveBeenCalledTimes(2);
  } finally {
    root.unmount();
    client.clear();
    vi.unstubAllGlobals();
  }
});
