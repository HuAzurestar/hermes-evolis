# POLA-246 · A0 分层与 POLA-241 本地接口冻结 v1

范围：原 Run `3870a7bf4b8d404ab7bf94d188471c77`，设计 v0.2 不覆盖。r39/r42 是 0.3.47 的历史观测，不是本轮开工测试。用户明确调整开发顺序，提前做独立的 DAG、准入、组装和追踪，不改变真实闭环的验收权。r64 准备成功，r65 开发认领。准备起点 `ab7aac1592bd630b035be7bd8ed9032c910118ca` 已包含当时 main；工作分支随后单独快进至 `cc9179e87e9194be7908c9343489c9c251739102`（0.3.48）。不修改共享等待内核、宿主装配、其他工作树、241 页面、生产配置，也不在此执行远端写入。

| 层 | 放行条件 | 不可混用的证据 |
| --- | --- | --- |
| D 开发 | 已核工单/仓库、设计批准与最新分层要求、236/239/251 已落地基线、隔离环境、原生 ready 回执和本 Run 开发认领。已通过。 | 只放行隔离实现。占位丢后车、重复调度、缺 pack、缺真实自动唤醒都是待解决或待验证项，不再作为 D 先决条件。 |
| I 集成 | 同一候选离线 wheel、临时 Profile、真实 CLI/HTTP 与鉴权、SQLite 并发崩溃恢复、生成契约和守卫；联接原生 pack / promotion、隔离 Git 与 GitHub Actions 适配边界后验证重复拉起、来源核销、基线与批准失效。 | 本地测试报告按用例列覆盖。生产执行器未接、未知写、未对账车外落地、错误归因、人审、安装和回滚矩阵未齐均不得宣称 I 完成。首次迁移 SQL 到 train/store.py 时同步三处 S608 零豁免及反例。本切片复用受保护的 storage 和 run_state，无新 SQL 目录、无历史切流。 |
| P 生产 | 经独立授权、复审、精确候选、真实多车与坏车对照、可见 pack Run、原生确认、晋级 Run、Ready 新轮 CI、批准仍有效、合并/CD、固定版本安装、逐来源回写与回滚演练。238 在同一安装版验证重启换路、唯一投递、原会话实际消费。 | 未授权、未验收。已接收不等于已消费；#230 Ready 历史缺口不因已合并而消失。不得用模拟、画布、离线重装或手动重连替代。 |

## 241 可接范围

使用同一份 `docs/contracts/dashboard-openapi.v1.json` 与 `web/src/generated/dashboard-api.v1.ts` 的 operations，根路径 `/api/v1/profiles/{profile}/train`，当前只支持 develop。旧 `/graph`、`/queue`、`/plan`、`/config` 不改形状。新 GET 走只读 SQLite 同一事务，绝不启动 Run 或探测远端。旧库未迁移返回 503，不要求 UI 修复；无库空图不建库。不同 GET 的 `revision` 不同时重取，不能拼接。`queue_revision` 仅为旧队列版本；`target_epoch` 为已记录的占位变更代次，不代替远端基线 SHA。跨 Profile 不共享状态。

| 使用方 | 方法与 operationId | 语义 |
| --- | --- | --- |
| 编排画布 | GET `/dag` · getTrainDag | `schema_id=train.dag.v1`。以 node_id + generation 标识；definition_digest 为已解析完整定义的规范 JSON SHA-256，run_id 未绑定为空；硬边 predecessor → successor，eligibility.blocked_by 是未落地前驱，actions 是本地候选动作，不代表授权。 |
| 意图编辑 | POST `/dag` · editTrainDag | `declare`、`set_deps`、`set_policy`、`remove`、`bind`。严格请求联合。declare 提交 project_id、issue_id（小写 UUID）、workflow_id、after；priority 与 no_pack 可选。每个项目工单一对逻辑节点，先 `evolis-development`（独立热测，强制 no_pack），再 `evolis-release-promote`（须直接依赖本单热测，可有其他硬边）。依赖和策略修改使代次递增。只允许移除未绑且无下游的节点。 |
| 热测泳道 | GET `/dag` + bind | bind 只关联本 Profile **已登记**的来源 Run；校验已提交的工单、仓库和冻结定义，不能从浏览器自报 SHA 或成功。`unlinked_source_run_ids` 为尚未关联的旧来源。热测 landed 表示已有固定热测交付，不是 develop 落地；下游依赖哪一层必须显式建边。无历史证明不可猜已落地。 |
| 组装台 | GET `/assembly?target=develop` · getTrainAssembly | `schema_id=train.assembly.v1`。复用一期优先级、行冲突、大小和 no_pack 分批。同项目、同 Workflow、同定义才可同批；硬边不受批次影响。`preview_only=true`，`dispatchable=false`；不以预演推断 pack 已存在。`deferred_source_run_ids` 已持久接收，旧队首仍冻结，前车终结时同事务应用。 |
| 精确预演 | POST `/assembly?target=develop` · previewTrainAssembly | 仅 `preview`，提交 expected_target_epoch、plan_id、ordered_nodes（逐项 node_id、generation，原顺序）。写入本地操作回执，不占位、不触发旧本地 pack、不启动合包、审批或发车。receipt 使 board revision 推进，旧计划不可用于新操作。 |
| 发车/追踪 | GET `/assembly` + GET `/operations/{operation_id}` · getTrainOperation | dispatch_slot 为 null 或真实储存的占位。train_id 当前为 pack_id，不是 Run；promotion_run_id 来源于实际绑定。没有证明时 pack_run_id、integration_test、approval_ref、await_state、manifest_digest 保持 null。前车通过后各来源保留晋级 Run 和 merge SHA；无来源证明不解锁。 |

写入均走现有受信代理、Origin、CSRF，统一 `expected_revision` + `idempotency_key`（客户端一次操作一个小写 UUID）。Profile 内现阶段仅现有 Dashboard operator 角色，未宣称识别独立账号；在接入多主体前不得将本地角色当作人签。`200 {operation_id,committed_revision,action,resource_ref,status:"succeeded"}` 只指本地动作。相同键和规范内容重放回原收据，键冲突、旧版本、错代次或旧计划 409；错误沿用 Dashboard Error，400 参数或环，403 无权限，404 未知资源。写结果不确定先读回，不换键重放。CLI 只读 `evolis train dag show`、`assembly show`、`operations show ID`（各加 `--output json`）。

## 不可用的动作与下一轮集成

本地 board 不是新发车器。仅登记已存在来源；真实 Run 创建、跨代替换、异步占包、完整操作历史/多主体、真实审批和发车写接口未开放。旧一期尚无可见 pack owner 时，A 占位，BC 预演，D 完成，A 结束后仍按既有算法重算 BCD；这不是“BC 已经开包”的证据。后续须由真实 pack-intake 冻结 BC，D 才能独立接棒；目标前进必须重验 BC。F/G 的硬边只依赖 A 与 B 落地。当前仅对已入账的来源做防重，尚未对账的外部 squash 仍需精确核验；不自动 close 或 apply。禁止将本契约的本地操作模拟成 Q 消费、生产回执或受保护发车。未升级的客户端不应并行写入新状态；回退前先停止写入、保留原库及收件箱、对账未决项，再经授权恢复兼容版本。
