# 双轨轨迹存储与统计口径（POLA-91）

`TrajectoryStore` 是独立的 Profile 级存储接口。它不改变现有 Run 快照、原子 `events/` 或 Checkout 语义。`track=agent|evolis` 使用同一版本化事件信封；调用方提供 `trajectory_id` 及已确认的 Run、Session、Turn 等关联 ID。资产标签应使用 `name@ref`，未知关联留空，不能推断成事实。

- `trajectory/events.jsonl` 是已写入轨迹的事实源。`index.sqlite3` 仅存筛选字段与 JSONL 偏移，可从日志重建；单写者锁内追加、同步文件、更新索引，进程中断后从 SQLite 的最近有效偏移回放。末尾未完成行不是事件。筛选时间窗为 `[start, end)`，统一为 UTC。
- Payload 不作截断或摘要替换。识别到的凭证在落盘前脱敏；大载荷放入 `blobs/`，并以 SHA-256 和字节长度校验引用。`summary` 可选且独立。规则脱敏不能识别所有任意自由文本凭证；接入宿主前要明确采集字段、授权及数据保留策略，不能将原文默认推送给现有 Dashboard 调试转发。
- `summarize` 的结果率分母是调用方选定的一种结束事件，不能混算 Turn、Task 和 Run。没有报告的 Token 保持 `null`，同时返回各字段报告数；零与未报告不同。
- 只对 `agent` 轨的 `llm.usage` 事件累计 Token 和估算费用。Adapter 必须将宿主上报规范化为互斥计价桶：未缓存输入、输出、缓存读、缓存写。Reasoning 是观测指标，不与输出重复计价。缺单价或缺任何非零费率桶的数量视为未计价，而不是估算成零。成本字段是已计价子集，附带计价覆盖数。

Evolis 业务轨在 Run 快照成功发布后投影 `run.created`、`task.checkout`、`task_tool.started`、`task_tool.finished` 等事件。Agent 宿主工具仍使用 `tool.started` 和 `tool.finished`；统计业务工具时使用 `--outcome-kind task_tool.finished`，无需过滤掉同一 Run 的 Agent Token。旧的试运行记录只读保留，不改写。工作流、任务和已有节点 Prompt 使用冻结定义的内容哈希。发布失败或修订冲突不会生成轨迹。轨迹写入失败不撤销已确认的 Run 决策；诊断日志只记录 Run ID 与修订号。在验证期间，应将真实 Run 采集与单元测试构造的事件明确区分。

Hermes 行为轨默认关闭。通过 `plugins.entries.evolis.settings.trajectory_enabled` 选择启用；它记录宿主 Hook 暴露的观测，不补造缺失 ID 或 Token，也不会保留人机确认答案或保险库工具凭证。队列满时会丢弃观测并告警，不阻塞工作流；因此不能把缺失的观测解释为未发生。成功的 `skill_view` 主文档调用记录返回内容的 SHA-256 指纹；预加载、引用文件和宿主未返回正文的调用不推断版本。

```sh
evolis trajectory timeline --run-id "$RUN_ID"
evolis trajectory timeline --event-id "$EVENT_ID" --raw --json
evolis trajectory stats --outcome-kind task.checkout --group-by run_id --pricing ./pricing.json
evolis trajectory annotate --run-id "$RUN_ID" --outcome-label guide_mismatch
evolis trajectory annotate --run-id "$RUN_ID"
evolis trajectory export-case "$RUN_ID" > before.json
evolis trajectory export-case "$NEW_RUN_ID" > after.json
evolis trajectory compare before.json after.json
```

大于 8 KiB 的载荷默认外置；重复的 LLM 历史消息以内容寻址复用，未修改 v1 原日志。索引可以重建。Multica 子执行仅在已核实的终态写入 `child.span`，没有上报的指标不补零。

标注附带的备注和标注者只用于本地查询。`export-case` 是结构化统计基准，不是可重放的原始提示词包：只导出事件分类、上下文指纹、基线指标与断言占位，不导出任意自由文本或备注。`compare` 显示缺失与不匹配的样本；费用需提供相同计价输入。

Dashboard 的 Trajectory 默认展示摘要和关键标签；需要核对时可显式打开原文详情。含原文的 Profile 目录仅用于本地受控查看，不应共享给未经授权的读者。`test_trajectory_run_smoke.py` 在临时 Profile 中使用真实 Evolis Checkout 验证成功和失败两种路径，但 Hermes Hook 使用回放，不代表已完成真实模型调用的端到端验收。
