# 双轨轨迹存储与统计口径（POLA-91）

`TrajectoryStore` 是独立的 Profile 级存储接口。它不改变现有 Run 快照、原子 `events/` 或 Checkout 语义。`track=agent|evolis` 使用同一版本化事件信封；调用方提供 `trajectory_id` 及已确认的 Run、Session、Turn 等关联 ID。资产标签应使用 `name@ref`，未知关联留空，不能推断成事实。

- `trajectory/events.jsonl` 是已写入轨迹的事实源。`index.sqlite3` 仅存筛选字段与 JSONL 偏移，可从日志重建；单写者锁内追加、同步文件、更新索引，进程中断后从 SQLite 的最近有效偏移回放。末尾未完成行不是事件。筛选时间窗为 `[start, end)`，统一为 UTC。
- Payload 不作截断或摘要替换。识别到的凭证在落盘前脱敏；大载荷放入 `blobs/`，并以 SHA-256 和字节长度校验引用。`summary` 可选且独立。规则脱敏不能识别所有任意自由文本凭证；接入宿主前要明确采集字段、授权及数据保留策略，不能将原文默认推送给现有 Dashboard 调试转发。
- `summarize` 的结果率分母是调用方选定的一种结束事件，不能混算 Turn、Task 和 Run。没有报告的 Token 保持 `null`，同时返回各字段报告数；零与未报告不同。
- 只对 `agent` 轨的 `llm.usage` 事件累计 Token 和估算费用。Adapter 必须将宿主上报规范化为互斥计价桶：未缓存输入、输出、缓存读、缓存写。Reasoning 是观测指标，不与输出重复计价。缺单价或缺任何非零费率桶的数量视为未计价，而不是估算成零。成本字段是已计价子集，附带计价覆盖数。

当前切片只提供存储和统计 API，尚未接入 Hermes、Evolis 决策写入、CLI 或 Dashboard；不要把单元测试构造的事件当作真实 Run 验收记录。
