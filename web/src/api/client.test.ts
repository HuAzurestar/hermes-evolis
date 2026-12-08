import { describe, expect, it } from "vitest";
import { apiRoot, decodeInvalidation } from "./client.js";
import { parseRoute, profileRunsPath } from "../route.js";

const runId = "a".repeat(32);
describe("dashboard boundaries", () => {
  it("accepts only scoped preview routes", () => {
    expect(parseRoute(`/p/evolis/next/runs/${runId}`)).toMatchObject({
      page: "trace",
      runId,
      legacy: `/p/evolis/legacy/runs/${runId}`,
    });
    expect(parseRoute("/p/evolis/legacy/runs")).toBeNull();
    expect(parseRoute("/p/%2e%2e/next/runs")).toBeNull();
    expect(() => apiRoot("../other")).toThrow();
  });
  it("switches Profile without carrying a Run ID or upgrading preview mode", () => {
    expect(profileRunsPath("/p/evolis/next", "default")).toBe(
      "/p/default/next/runs",
    );
    expect(profileRunsPath("/p/evolis", "default")).toBe("/p/default/runs");
    expect(profileRunsPath("/p/evolis", "../default")).toBeNull();
  });
  it("decodes scope-checked invalidation hints", () => {
    expect(
      decodeInvalidation(
        JSON.stringify({ resource: "trajectory", run_id: runId }),
      ),
    ).toEqual({ resource: "trajectory", run_id: runId });
    expect(decodeInvalidation('{"resource":"runs","run_id":null}')).toEqual({
      resource: "runs",
      run_id: null,
    });
    expect(decodeInvalidation('{"resource":"run","run_id":null}')).toBeNull();
    expect(
      decodeInvalidation('{"resource":"system","run_id":"not-an-id"}'),
    ).toBeNull();
    expect(decodeInvalidation("not JSON")).toBeNull();
  });
});
