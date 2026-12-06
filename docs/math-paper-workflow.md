# 数学论文 Workflow（POLA-92，开发中）

`math-paper` 处理论文或演练父卡及其 Git 仓库，不是 Evolis 功能开发工单 POLA-92。资产使用 `evolis install --profile <专用测试 Profile> --add-asset math-paper` 选装。真实演练可用 `examples/math-paper-smoke` 的示例，无需真实论文。

## 参数与权限

- 在 `evolis/repositories.json` 注册论文仓库，并为该仓库设置 `default_workflow: math-paper`；通过操作方显式提供的论文父卡链接进入。入单时确认冻结的空间和父卡 ID。仅以工作流名启动不会冻结 Multica 连接和角色。
- 在 Multica 集成中按连接和工作区配置 `lean`、`writer`、`pdf-builder` 三名不同的 Agent。派发使用 Run 冻结的绑定，不从工单正文猜测仓库或角色。旧 Run 无冻结范围时可兼容既有 `multica.json` 与 `multica-roles.json`；不将旧配置重新设为新 Run 的必要条件。Windows 是运行平台偏好，验收时仍要记录实际节点。
- `evolis/math-paper.json` 包含 `repository`（`owner/repo`）、`lean_dir`（如 `.` 或 `proofs`）、`tex_entry`（如 `paper/main.tex`）和 `reviewer_id`（指定人工审阅人的 Multica 成员 UUID）。启用原生审阅前，把 `native_reviewer_id` 显式设为同一 UUID，确认只有该审阅人能代表此 Profile 提交原生交互。Hermes 会话与 Dashboard 验证的是 Profile 操作者，不会查询或推断提交者的 Multica 身份；共享操作者权限的 Profile 不应启用此映射。从实测 PR checkout 解析实际文件时，还须验证符号链接不会使路径离开 checkout。

## 交接与回流

| 阶段 | 角色 | 可推进下一阶段的证据 |
| --- | --- | --- |
| 1 | Lean（GPT／Codex，优先 Windows） | 工作分支和提交；`lake build` 退出码为零，形式化对象无 `sorry`；定理、关键引理、证明思路和假设的交接摘要 |
| 2 | Writer（Gemini） | 消费已接受的证明交接；只修改论文，维护术语／符号对应；返回原 PR 和精确 `head`，GitHub 必须证实该 `head` 包含当轮已接受的 Lean 提交 |
| 3 | PDF Builder（专用，优先 Windows） | 从 PR 精确 `base` 编译原稿、从精确 `head` 编译正文标红整稿。两件 PDF 附在父卡同一条评审评论上；拒绝源码 diff 转 PDF。回读两件附件归属、构建报告和 PR 引用。 |

`mode: "full"` 是默认模式。在创建 Run 前将 `math-paper` workflow override 的 `mode` 设为 `"paper_only"`，Plan 即跳过 Lean，从 Writer 开始交付。宿主分页校验 PR 文件清单，发现 `lean_dir` 下的 `.lean` 改动（含改名的旧路径）时拒绝通过；这类改动或证明打回需要用 `full` 新开 Run。

每个角色单独绑定 staged 子卡。先验证实时父卡、scope 和角色；派发时保存写入意图和子卡身份，遇到不确定结果按原请求回读，不再开一张重复卡。不要在上一阶段交付尚未核验时启动下一角色。

### 跨机器 checkout、提交身份与 GH007

新派发只依赖 `multica repo checkout https://github.com/OWNER/REPO.git` 与普通 Git，不要求角色机器安装 Evolis 或接收发件机的 Git 身份。角色须核对派发范围与实际 checkout 的 origin。Lean 发布工作分支并报告分支及完整提交；Writer 核对已接受的 Lean 提交，发布 PR 源分支并报告 PR 和完整 head。PDF Builder 从同仓库 checkout 已接受的 Writer head，只编译，不改 Git 配置、提交、改写或推送。

Lean 与 Writer 使用接收端已有的工作区或用户 Git 身份，写入前用 `git var GIT_AUTHOR_IDENT` 与 `git var GIT_COMMITTER_IDENT` 检查实际生效的身份。身份不可用时停止提交和推送，由操作方另行授权精确目标 worktree 的覆写；不要改全局或共享配置，不要关闭邮箱隐私。若推送遭 `GH007` 拒绝，不自动重试或改写历史。先报告仓库、目标 ref、完整 HEAD 与受影响提交（不贴保护地址或完整远端错误），再取得对这些精确提交和目标 ref 的改写及发布授权。配置授权不等于改写或推送授权。

Plan 可从 `evolis/repositories.json` 对应条目冻结 `git_author_name` 与 `git_author_email`（GitHub 的 `ID+LOGIN@users.noreply.github.com`），不读取派发机的全局身份，也不把这对值写入新子卡。宿主先验证报告归属，再从绑定仓库核验实时分支、精确提交及 Git author／committer 元数据；若 Plan 配置了这对值，两项身份都必须匹配。未配置时不要求与某一固定身份匹配。Writer 还须通过原 PR、精确 head 和 Lean 提交的祖先检查。

已保留写入意图的旧子卡（包括含 `Git Identity Handoff v1 (JSON)` 的卡）仍按冻结 Plan 和旧版原文精确回读；不编辑、重启或重复建卡。旧辅助命令 `python -m evolis.math_git_identity` 保留兼容，新派发不依赖它。

新版资产在有宿主唤醒权限时，把派发回执和 `Q` 等待一次落盘。成功路径要求原子卡 `done`、对应 direct Run `completed`，并可读到符合契约的报告，前两个信号顺序不限；direct Run 明确失败，或已经结束却没有有效报告时，也会唤醒原会话。唤醒不等于交付验收。用 `dispatch_call_id` 读取已认证的报告候选，再传原回执和准确的 `report_comment_id` 验收。仅在 `retryable_failure` 时，使用 `retry_dispatch_call_id` 记录原子卡、Run 和故障事实，再用空参数启动下一次。保留所有历史，不处理尚未确认的远端写入；每角色每修订轮最多五次（含第一次）。

已有托管资产可用 `evolis install --profile <专用测试 Profile> --upgrade-asset math-paper` 更新；已创建 Run 保留其原有冻结定义。原生注入被拒后才考虑本地 CLI 兜底，默认关闭；操作方可在当前 Profile 的 `evolis.yaml` 中设置 `allow_local_cli_wake: true`。旧环境变量 `EVOLIS_ALLOW_LOCAL_CLI_WAKE` 仍可覆盖该设置，但已弃用。兜底只允许当前 Profile 中已验证的本地会话，成功与否以原续行令牌的消费记录为准。

子卡进入 `blocked`、已认证的角色 Agent 发出结构化求助或授权请求、原执行异常终止，或可验证的进展超过阈值未更新时，宿主唤醒原会话并带上简短摘要。`EVOLIS_ROLE_HEARTBEAT_SECONDS` 默认 `900`，设为 `0` 禁用心跳提醒。请求和告警只唤醒，不会代批授权、不改变已验收阶段，也不会创建新子卡。

原生唤醒的拒绝退避默认按宿主进程隔离，同类型的不同进程不会互相阻塞。需要跨进程重启保留退避的长期宿主，可在自己的启动环境设置 `_EVOLIS_INTERNAL_WAKE_HOST_ID`（兼容旧名 `EVOLIS_WAKE_HOST_ID`）（1–128 个 ASCII 字母、数字、下划线、点或连字符）。它必须对每个逻辑宿主唯一，同一宿主重启保留原值，不要在多个并行宿主之间共享；没有稳定 ID 的新进程不会继承旧进程的拒绝期限。

双 PDF 验证完成后父卡才进入 `in_review`。评审评论、原生表单与主会话交接均展示原稿 PDF、正文标红整稿 PDF、GitHub PR 三个直达 URL；原生表单还显示有效合并模式。人工决定绑定同一 PR、完整 `base`/`head` 与两件当前附件；同提交重编生成的新附件也须重新审阅。合并权限不交给角色 Agent。证明问题回 Lean，依次重新交接给 Writer 和 Builder；表述、排版及 TeX 编译错误回 Writer，再让 Builder 重编。旧 PDF、旧批准或任一 Agent 的状态都不能替代当前人工审阅。

审阅工具以空参数核验当前 PDF 并返回 `evolis_ask` 参数。指定审阅人在 Hermes 原生表单或 Dashboard 批准 PDF，或打回并选择 `proof`、`writing`、`layout`、`latex` 之一，填写不超过 4000 字符的理由。内核把首个有效答复绑定到完整 PDF 身份和当前任务认领；提交后再次以空参数读取裁决，再提交 Checkout。Checkout 重新核验候选，旧附件、旧 PR head 或旧认领的裁决不可复用。Multica 评论及聊天不再作为审阅裁决，未完成的旧评论审阅须改用原生表单。此节点不关闭工单或合并 PR。Lean 构建和 PDF 编译指标来自原角色 Run 的已验证评论；GitHub 提交及 Multica 附件元数据独立回读，不把元数据核验当作重跑编译或核验 PDF 字节。

## POLA-97：审阅与合并是两项授权

新 Run 从 Profile 的 `evolis/workflow-configs/math-paper.json`（`schema: evolis.workflow-config/v1`）解析统一配置并冻结入单；未覆写的论文路径和人工审阅身份仍可从同仓库的 `evolis/math-paper.json` 继承。更改 Profile 配置不会改变已经冻结的 Run。三名角色 Agent 不能代替指定的人工审阅成员。

新版 `math-paper` 模板默认在 PDF Review 后进入独立的 `paper-landing` 节点，按新 Run 创建时冻结的 `landing_mode` 选择路由。只审不合时在 Workflow override 设置 `"enable_paper_landing": false`。已创建的 Run 不会随模板或设置更新而增减节点。PDF Review 的批准不替代本轮 PR 的独立合并授权。

`evolis_math_paper_land` 的空参数调用只读。收到明确的落地指令后，用 `request_approval: true` 获取原生表单：它锁定 PR、源和目标分支及 SHA、审阅树、Lean 提交、PDF 附件、人审决定和落地策略。PDF 批准、聊天中的同意和自动唤醒均不是落地授权。表单 24 小时有效；提交批准后授权有效期为 30 分钟，绑定当前认领和会话。`land: true` 才会执行已批准的动作；每次写入前重新验证候选与授权。若目标不在已审阅 head 的历史中，先整合并重新审阅。只允许保留 Lean 历史和已审阅树的 merge commit。

落地预检校验已完成 Review 的原生交互记录及当前 Profile 的原生审阅授权，并重新读取当前 PDF。历史 Multica 评论批准仍保留为记录，但不能用于此落地节点；须在支持原生 Review 的 Run 中对当前候选重新完成审阅，再单独取得落地授权。

- `direct`：需要当前 Profile 的仓库合并权限；可按冻结设置将 Draft 标记 Ready，待 GitHub 检查允许合并后再用精确 head 提交合并。
- `manual`：宿主从不合并；仅在启用自动 Ready 时可转换 Draft。授权操作员在有效期内完成合并。
- `multica`：只向绑定工作区的 Maintainer 发送一次带候选及截止时间的交接，不在本地写 GitHub。交接不是落地证明。

GitHub 的合并 API 以 head 为条件，不能同时原子锁定目标 SHA；Ready API 也不能以 head 为条件。宿主在写入前回读并拒绝已发现的漂移，写入后以原 PR、实时目标可达性、精确的两个父提交及树验证结果。若写入不确定，空参数回读，不重试写入。落地不会关闭工单、打 tag 或发布 release。

未启用此节点的 Run 如需另行落地，仍须使用适用的受保护渠道，并独立核对候选、授权和 GitHub 保护规则。

## 实机验收资料

需指定专用 Multica 空间中的验收父卡、获准的论文仓库和三名 Agent 的绑定。验收需留存三个子卡及 Run、原 PR、首版及新版 PDF、打回理由和最终人工批准，并核验审批之前 PR 仍未合并。
