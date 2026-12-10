import { ESLint, Linter } from "eslint";
import { describe, expect, it } from "vitest";

const eslint = new ESLint();
const linter = new Linter();

async function limitFor(file) {
  return (await eslint.calculateConfigForFile(file))?.rules?.["max-lines"];
}

function violations(lines, rule) {
  return linter.verify("// sample\n".repeat(lines), [{ rules: { "max-lines": rule } }]);
}

describe("handwritten source line ceilings", () => {
  it.each([
    ["src/pages/New.tsx", 500],
    ["src/api/new.ts", 500],
    ["src/api/client.ts", 528],
    ["src/pages/Trace.tsx", 552],
  ])("enforces the ceiling for %s", async (file, ceiling) => {
    const rule = await limitFor(file);
    expect(rule).toEqual([2, { max: ceiling }]);
    expect(violations(ceiling, rule)).toEqual([]);
    expect(violations(ceiling + 1, rule)).toEqual([
      expect.objectContaining({ ruleId: "max-lines", severity: 2 }),
    ]);
  });

  it.each([
    "src/generated/dashboard-api.v1.ts",
    "src/api/client.test.ts",
    "src/pages/New.spec.tsx",
    "src/__tests__/fixtures.tsx",
  ])("excludes %s", async (file) => {
    expect(await limitFor(file)).toBeUndefined();
  });
});
