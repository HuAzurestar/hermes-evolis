export type { Graph, Plan, Node, Edit, Snapshot } from "./client.js";

import type { components } from "../../api.js";

export type TrainRun = components["schemas"]["RunSummary"];
export type TrainLabel = { title: string; number: string };
