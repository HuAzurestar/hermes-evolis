import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import type { components } from "./api.js";
import ReleaseNotice from "./ReleaseNotice.js";

function render(data?: components["schemas"]["ReleaseNotice"]) {
  const client = new QueryClient();
  if (data) client.setQueryData(["release-notice", "stage"], data);
  return renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <ReleaseNotice profile="stage" />
    </QueryClientProvider>,
  );
}

it.each([undefined, false, true])(
  "leaves the notice empty when no newer release is known (checking: %s)",
  (checking) => {
    const html = render(
      checking === undefined
        ? undefined
        : { current_version: "0.4.0", checking, update: null },
    );
    expect(html).not.toContain("is available");
  },
);

it("announces both versions without an update control", () => {
  const html = render({
    current_version: "0.4.0",
    checking: false,
    update: { channel: "preview", version: "0.4.1" },
  });
  expect(html).toContain('role="status"');
  expect(html).toContain("Evolis 0.4.1 (preview) is available; running 0.4.0.");
  expect(html).not.toMatch(/<(a|button|form)\b/);
});
