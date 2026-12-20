import { skipToken, useQuery } from "@tanstack/react-query";
import { ordered } from "./ordered.js";
import { Sequence } from "./Sequence.js";
import { Disclosure } from "../../Disclosure.js";
import { getRun } from "../../api/client.js";
import { getRunMilestones } from "../../api/workbench.js";

import { delegationEvent, type Run, type OwnerRef } from "./projection.js";
import type { components } from "../../api.js";

// Only request the selected Q row. Do not expand every Run or retain a full
// RunDetail in the Gateway cache. Never reuse an older revision on read error.
export function useDelegation(profile: string, row?: Run) {
  return useQuery({
    queryKey: [
      profile,
      "run",
      row?.run_id,
      "gateway-delegation",
      row?.revision,
      row?.current_task,
    ],
    queryFn: row
      ? async () =>
          delegationEvent(row, await getRun(profile, row.run_id, row.revision))
      : skipToken,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: "always",
  });
}

export function taskHistory(
  owner: OwnerRef,
  page: components["schemas"]["MilestonePage"],
) {
  if (
    page.run_id !== owner.run_id ||
    page.revision !== owner.revision ||
    !owner.current_task
  )
    return null;
  return ordered(
    page.items.filter(
      (item) =>
        item.task_name === owner.current_task &&
        item.revision <= owner.revision,
    ),
    (item) => item.revision,
  ).visible;
}
export function OwnerHistory({
  profile,
  owner,
}: {
  profile: string;
  owner: OwnerRef;
}) {
  return (
    <Disclosure title="Owner 操作记录" className="gw-history">
      <CheckoutHistory profile={profile} owner={owner} />
    </Disclosure>
  );
}
function CheckoutHistory({
  profile,
  owner,
}: {
  profile: string;
  owner: OwnerRef;
}) {
  const history = useQuery({
    queryKey: [
      profile,
      "run",
      owner.run_id,
      "gateway-owner",
      owner.revision,
      owner.current_task,
    ],

    retry: false,
    queryFn: () => getRunMilestones(profile, owner.run_id, {}),
  });
  const items = history.data && taskHistory(owner, history.data);
  return (
    <>
      <p className="gw-hint">
        同一 Run 与 Task，按提交修订顺序。无调用关联 ID，不计作投递回执。
      </p>
      {history.isError || items === null ? (
        <p role="alert">读取失败或修订不符，未关联。</p>
      ) : !items ? (
        <p role="status">正在读取…</p>
      ) : !items.length ? (
        <p>本页无匹配记录。</p>
      ) : (
        <Sequence
          actors={[
            {
              id: "owner",
              name: `Owner · ${owner.current_task ?? "未知"} · 修订顺序`,
            },
          ]}
          messages={items.map((item) => ({
            id: String(item.revision),
            from: "owner",
            to: "owner",
            kind: "observation",
            action: `r${item.revision} · ${item.task_name} · ${item.stage} · ${item.accepted ? "已接纳" : "未接纳"}`,
            when: item.observed_at ?? "时间未知",
            evidence: `${item.state_before} → ${item.state_after} · Owner 修订，不代表网关签收或消费。`,
          }))}
        />
      )}
      {history.data?.truncated && <p>仅显示最近一页。</p>}
    </>
  );
}

export function Coverage({
  panel,
}: {
  panel?: components["schemas"]["SystemPanel"];
}) {
  return (
    <Disclosure
      className="gw-coverage"
      title="证据范围与契约缺口 · 外部 Agent / HTTP(S) / WS / RPC / 子进程"
    >
      <dl>
        <dt>外部 Agent</dt>
        <dd>
          按需核对 Q
          委派目标和重试次数；实际调用者实例、执行实例和结果回执未知。
        </dd>
        <dt>HTTP(S)</dt>
        <dd>
          只有服务级 Hook 接收记录。外层 TLS、请求来源及独立 HTTP 调用未接入。
        </dd>
        <dt>WS / RPC</dt>
        <dd>传输通道与调用方式未接入；不从宿主名或错误码反推。</dd>
        <dt>进程快照</dt>
        <dd>
          Daemon · {panel?.daemon?.state ?? "未知"}
          <br />
          {panel?.subprocesses.length
            ? panel.subprocesses
                .map((p) => `${p.component} · ${p.state}`)
                .join("、")
            : "子进程状态未接入"}
          。进程不是端点，未提供与调用关联的进程实例或退出回执。
        </dd>
        <dt>调用链</dt>
        <dd>
          缺少操作、父调用、事件、端点实例和尝试标识，逐步时间与健康采样未接入。只显示可核事实，不按时间或工单拼接。
        </dd>
      </dl>
    </Disclosure>
  );
}
