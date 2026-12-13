import { snapshot, coherent, reconcile } from "./train/client.js";
import { bindTrain } from "./train/Workspace.js";

// Inject the operator transport from src/api only. Without it the desk is read-only.
export function connectTrain(
  submit?: Parameters<typeof bindTrain>[0]["submit"],
) {
  return bindTrain({ snapshot, coherent, reconcile, submit });
}
const { Train, trainQuery } = connectTrain();
export { trainQuery };
export default Train;
