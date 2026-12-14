import { submit } from "../api/train.js";
import { snapshot, coherent, reconcile } from "./train/client.js";
import { bindTrain } from "./train/Workspace.js";

const { Train, trainQuery, trainPreview } = bindTrain({
  snapshot,
  coherent,
  reconcile,
  submit,
});
export { trainQuery, trainPreview };
export default Train;
