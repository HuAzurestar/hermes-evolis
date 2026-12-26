// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import { expect, it, vi } from "vitest";
import {
  preferredWorkspace,
  useWorkspaceList,
  useResults,
} from "./saveFleet.js";

it("honors a preferred workspace and leaves ambiguous lists unselected", () => {
  expect(preferredWorkspace([{ id: "a" }, { id: "b", is_default: true }])).toBe(
    "b",
  );
  expect(preferredWorkspace([{ id: "a" }, { id: "b" }])).toBeNull();
  expect(preferredWorkspace([])).toBeNull();
});

it("loads the saved connection automatically and reuses the page after reopening", async () => {
  const client = new QueryClient();
  const chosen = vi.fn();
  const root = createRoot(document.createElement("div"));
  const csrf = document.createElement("meta");
  csrf.name = "evolis-csrf";
  csrf.content = "fixture";
  document.head.append(csrf);
  const traffic = vi.fn((url: string) =>
    Promise.resolve(
      Response.json(
        url.endsWith("/workspaces")
          ? { workspaces: [{ id: "one", slug: "one", name: "One" }] }
          : url.endsWith("/integrations")
            ? {
                enabled: true,
                default_connection: "saved",
                connection_count: 1,
              }
            : {
                revalidate: true,
                items: [],
                next_cursor: null,
                search_scope: "profile",
                association_only: false,
              },
      ),
    ),
  );
  vi.stubGlobal("fetch", traffic);
  function Panel() {
    useWorkspaceList("default", null, chosen);
    const { data } = useResults("default", {
      kind: "run",
      limit: 5,
      hot_only: false,
      workspace: null,
      project_id: null,
      repository: null,
    });
    return data ? "loaded" : "pending";
  }
  const show = () => {
    flushSync(() => {
      root.render(
        <QueryClientProvider client={client}>
          <Panel />
        </QueryClientProvider>,
      );
    });
  };
  try {
    show();
    await vi.waitFor(() => {
      expect(chosen).toHaveBeenCalledWith({
        connection: "saved",
        workspace_id: "one",
      });
    });
    flushSync(() => {
      root.render(null);
    });
    show();
    expect(
      traffic.mock.calls.filter(([url]) => url.includes("/train/pick")),
    ).toHaveLength(1);
    expect(
      traffic.mock.calls.filter(([url]) => url.endsWith("/workspaces")),
    ).toHaveLength(1);
  } finally {
    root.unmount();
    client.clear();
    csrf.remove();
    vi.unstubAllGlobals();
  }
});
