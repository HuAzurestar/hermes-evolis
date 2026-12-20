import type { operations } from "../api.js";
import { read, type ReadJson } from "./request.js";

type List = operations["listGatewayOperations"];
type Detail = operations["getGatewayOperation"];
export type GatewayFilters = NonNullable<List["parameters"]["query"]>;
export type GatewayPage = ReadJson<List>;
export type GatewayDetail = ReadJson<Detail>;
export type GatewayOperation = GatewayPage["items"][number];

const path = "/gateway/operations";

export function listGatewayOperations(
  profile: string,
  filters: GatewayFilters,
  signal?: AbortSignal,
) {
  return read<GatewayPage>(profile, path, filters, signal);
}

export function getGatewayOperation(
  profile: string,
  id: Detail["parameters"]["path"]["operation_id"],
  filters: NonNullable<Detail["parameters"]["query"]>,
  signal?: AbortSignal,
) {
  if (!/^[a-f0-9]{64}$/.test(id)) throw new Error("Invalid operation ID.");
  return read<GatewayDetail>(
    profile,
    `${path}/${encodeURIComponent(id)}`,
    filters,
    signal,
  );
}
