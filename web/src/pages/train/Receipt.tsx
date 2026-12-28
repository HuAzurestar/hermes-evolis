import { runId, type Entry, type Car } from "../../api/fleet.js";
import { receiptFor, receiptLabel } from "./layout.js";

export function Receipt({
  train,
  selected,
  root,
}: {
  train: Entry;
  selected: Car;
  root: string;
}) {
  const receipt = receiptFor(train, selected.run_id);
  const promotion = receipt?.promotion_run_id ?? selected.promotion_run_id;
  const label = receiptLabel(train, selected);
  return (
    <>
      {label && <p>{label}</p>}
      {receipt && (
        <small>
          基线 {receipt.base_sha} · 合包 {receipt.head_sha}
        </small>
      )}
      {receipt?.merge_sha && (
        <small>
          合入 {receipt.merge_sha} · 冒烟 {receipt.smoke_status}
        </small>
      )}
      {receipt?.rollback_merge_sha && (
        <small>回滚 {receipt.rollback_merge_sha}</small>
      )}
      {promotion && runId.test(promotion) && (
        <a href={`${root}/runs?selected=${promotion}&train=${train.train_id}`}>
          查看晋级 Run →
        </a>
      )}
    </>
  );
}
