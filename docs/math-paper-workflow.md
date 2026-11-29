# 数学论文 Workflow（POLA-92，开发中）

`math-paper` 处理论文或演练父卡及其 Git 仓库，不是 Evolis 功能开发工单 POLA-92。资产使用 `evolis install --profile <专用测试 Profile> --add-asset math-paper` 选装。真实演练可用 `examples/math-paper-smoke` 的示例，无需真实论文。

## 参数与权限

- 在 `evolis/repositories.json` 注册论文仓库，并为该仓库设置 `default_workflow: math-paper`；通过操作方显式提供的论文父卡链接进入。入单时确认冻结的空间和父卡 ID。仅以工作流名启动不会冻结 Multica 连接和角色。
- 在 Multica 集成中按连接和工作区配置 `lean`、`writer`、`pdf-builder` 三名不同的 Agent。派发使用 Run 冻结的绑定，不从工单正文猜测仓库或角色。旧 Run 无冻结范围时可兼容既有 `multica.json` 与 `multica-roles.json`；不将旧配置重新设为新 Run 的必要条件。Windows 是运行平台偏好，验收时仍要记录实际节点。
- `evolis/math-paper.json` 包含 `repository`（`owner/repo`）、`lean_dir`（如 `.` 或 `proofs`）、`tex_entry`（如 `paper/main.tex`）和 `reviewer_id`（指定 Multica 人工审阅成员的 UUID）。从实测 PR checkout 解析实际文件时，还须验证符号链接不会使路径离开 checkout。

## 交接与回流

| 阶段 | 角色 | 可推进下一阶段的证据 |
| --- | --- | --- |
| 1 | Lean（GPT／Codex，优先 Windows） | 工作分支和提交；`lake build` 退出码为零，形式化对象无 `sorry`；定理、关键引理、证明思路和假设的交接摘要 |
| 2 | Writer（Gemini） | 消费已接受的证明交接；只修改论文，维护术语／符号对应；返回原 PR 和精确 `head`，GitHub 必须证实该 `head` 包含当轮已接受的 Lean 提交 |
| 3 | PDF Builder（专用，优先 Windows） | 在该 `head` 编译，不改源；回读退出码、缺失引用、严重告警、页数及审批线程的 PDF 附件 |

每个角色单独绑定 staged 子卡。先验证实时父卡、scope 和角色；派发时保存写入意图和子卡身份，遇到不确定结果按原请求回读，不再开一张重复卡。不要在上一阶段交付尚未核验时启动下一角色。

新版资产在有宿主唤醒权限时，把派发回执和 `Q` 等待一次落盘。成功路径要求原子卡 `done`、对应 direct Run `completed`，并可读到符合契约的报告，前两个信号顺序不限；direct Run 明确失败，或已经结束却没有有效报告时，也会唤醒原会话。唤醒不等于交付验收。用 `dispatch_call_id` 读取已认证的报告候选，再传原回执和准确的 `report_comment_id` 验收。仅在 `retryable_failure` 时，使用 `retry_dispatch_call_id` 记录原子卡、Run 和故障事实，再用空参数启动下一次。保留所有历史，不处理尚未确认的远端写入；每角色每修订轮最多五次（含第一次）。

已有托管资产可用 `evolis install --profile <专用测试 Profile> --upgrade-asset math-paper` 更新；已创建 Run 保留其原有冻结定义。原生注入被拒后才考虑本地 CLI 兜底，默认关闭；操作方可给 Evolis 宿主进程设置 `EVOLIS_ALLOW_LOCAL_CLI_WAKE=1`。兜底只允许当前 Profile 中已验证的本地会话，成功与否以原续行令牌的消费记录为准。

原生唤醒的拒绝退避默认按宿主进程隔离，同类型的不同进程不会互相阻塞。需要跨进程重启保留退避的长期宿主，可在自己的启动环境设置 `EVOLIS_WAKE_HOST_ID`（1–128 个 ASCII 字母、数字、下划线、点或连字符）。它必须对每个逻辑宿主唯一，同一宿主重启保留原值，不要在多个并行宿主之间共享；没有稳定 ID 的新进程不会继承旧进程的拒绝期限。

PDF 附件回读后父卡进入 `in_review`。人工决定须绑定同一 PR、完整 `head` 与当前附件；同提交重编生成的新附件也须重新审阅。合并权限不交给角色 Agent。证明问题回 Lean，依次重新交接给 Writer 和 Builder；表述、排版及 TeX 编译错误回 Writer，再让 Builder 重编。旧 PDF、旧批准或任一 Agent 的状态都不能替代当前人工审阅。

审阅节点先回读待审 `identity`。指定成员直接回复当前 PDF 评论，以 JSON 对象给出原 `identity` 与 `verdict`（`approve` 或 `revise`）；打回加 `category`（`proof`、`writing`、`layout` 或 `latex`）及不超过 4000 字符的 `reason`。只接受这位成员最新且顺序明确的直接回复，提交 Checkout 时再次回读；如需补充说明，请用新的完整裁决回复，不沿用旧批准。该节点不关闭工单或合并 PR。Lean 构建和 PDF 编译指标来自原角色 Run 的已验证评论；GitHub 提交及 Multica 附件元数据独立回读，不把元数据核验当作重跑编译或核验 PDF 字节。

## 实机验收资料

需指定专用 Multica 空间中的验收父卡、获准的论文仓库和三名 Agent 的绑定。验收需留存三个子卡及 Run、原 PR、首版及新版 PDF、打回理由和最终人工批准，并核验审批之前 PR 仍未合并。
