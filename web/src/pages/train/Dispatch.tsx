import { useState } from "react";
import type { NativeDispatchReceipt } from "./board-wire.js";
import type { Live } from "./commands.js";
import type { Review } from "./Intent.js";
import { dispatchStatus } from "./layout.js";

export function DispatchReceipt({
  receipt,
  name,
}: {
  receipt: NativeDispatchReceipt;
  name: (id: string) => string;
}) {
  const [expanded, expand] = useState(false);
  return (
    <section className="my-3 [overflow-wrap:anywhere]" aria-label="发车回执">
      <h3>
        发车回执 · {receipt.version} · {dispatchStatus(receipt)}
      </h3>
      <p>
        {receipt.source_run_ids.map(name).join(" + ")} → {receipt.target}
      </p>
      <p>
        基线 {receipt.base_sha} → 合包 {receipt.head_sha}
      </p>
      {receipt.merge_sha && <p>合入 {receipt.merge_sha}</p>}
      {receipt.smoke_status && (
        <p className={receipt.smoke_status === "failed" ? "warn" : "pass"}>
          冒烟{receipt.smoke_status === "passed" ? "通过" : "失败"}
        </p>
      )}
      {receipt.rollback_merge_sha && <p>回滚 {receipt.rollback_merge_sha}</p>}
      <div>
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => {
            expand(!expanded);
          }}
        >
          核对来源与 Run
        </button>
        <div hidden={!expanded}>
          <p>来源 Run {receipt.source_run_ids.join(" → ")}</p>
          <p>
            包 {receipt.pack_id} · 合包 Run {receipt.pack_run_id}
          </p>
          {receipt.promotion_run_id && (
            <p>晋级 Run {receipt.promotion_run_id}</p>
          )}
          <p>操作 {receipt.operation_id}</p>
        </div>
      </div>
    </section>
  );
}

export function Dispatch({ data }: { data: Live; review?: Review }) {
  const slot = data.view.dispatch_slot;
  if (slot?.dispatch_receipt)
    return (
      <DispatchReceipt
        receipt={slot.dispatch_receipt}
        name={(id) => id.slice(0, 8)}
      />
    );
  return (
    <section aria-label="发车位">
      <h3>发车位</h3>
      {slot ? (
        <p>已占用 · {slot.source_run_ids.length} 项 · 暂无合包回执</p>
      ) : (
        <p>暂无预留</p>
      )}
    </section>
  );
}
