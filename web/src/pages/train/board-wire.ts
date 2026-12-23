import type { components, operations } from "../../api.js";
import type { ReadJson } from "../../api/request.js";
export type getTrainDag = ReadJson<operations["getTrainDag"]>;
export type getTrainAssembly = ReadJson<operations["getTrainAssembly"]>;
export type getTrainSelection = ReadJson<operations["getTrainSelection"]>;
export type getTrainAssemblyTail = ReadJson<operations["getTrainAssemblyTail"]>;
export type BoardNode = components["schemas"]["BoardNode"];
export type NativeDispatchReceipt =
  components["schemas"]["NativeDispatchReceipt"];
export type FirstBatchComparison =
  components["schemas"]["FirstBatchComparison"];
export type AssemblyCar = components["schemas"]["AssemblyCar"];
export type DispatchSlot = components["schemas"]["DispatchSlot"];
export type AssemblySelection = components["schemas"]["AssemblySelection"];
export type TrainOperation = components["schemas"]["TrainOperation"];
export type AssemblyBatch = components["schemas"]["AssemblyBatch"];
