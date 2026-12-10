import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { Disclosure } from "./Disclosure.js";
import { graphLayers } from "./pages/WorkflowGraph.js";

function sources(directory: string): string[] {
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const file = join(directory, entry.name);
    if (entry.isDirectory()) return sources(file);
    return /\.tsx?$/.test(entry.name) && !/\.test\./.test(entry.name)
      ? [file]
      : [];
  });
}

describe("Workbench contracts", () => {
  it("does not ship native details or summary elements", () => {
    const files = sources(new URL(".", import.meta.url).pathname);
    expect(files.length).toBeGreaterThan(10);
    expect(
      files.filter((file) =>
        /<\/?(?:details|summary)\b/i.test(readFileSync(file, "utf8")),
      ),
    ).toEqual([]);
  });

  it("does not mount closed disclosure content", () => {
    const html = renderToStaticMarkup(
      <Disclosure title="Inspect">
        <p>private body</p>
      </Disclosure>,
    );
    expect(html).toContain('aria-expanded="false"');
    expect(html).not.toContain("private body");
  });

  it("places multiple prerequisites before a dependent and retains unresolved nodes", () => {
    const n = (id: string, depends_on: string[]) => ({
      id,
      task: id,
      depends_on,
    });
    expect(
      graphLayers([
        n("merge", ["a", "b"]),
        n("a", []),
        n("b", []),
        n("unknown", ["missing"]),
      ]).map((layer) => layer.map(({ id }) => id)),
    ).toEqual([["a", "b"], ["merge"], ["unknown"]]);
  });
});
