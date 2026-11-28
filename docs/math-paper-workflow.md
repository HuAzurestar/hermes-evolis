# 数学论文 Workflow（POLA-92，开发中）

`math-paper` 处理的是实际论文工单及其 Git 仓库，不是 Evolis 功能开发工单 POLA-92。当前代码包含配置预检、PDF 验收身份匹配和打回路由规则，以及只读的 Multica 人工决定回读适配器。适配器尚未接入 Run；Multica 子卡、候选附件核验和可安装资产仍待实现。以下是实现及验收约定，不是已交付能力。

## 参数与权限

- 沿用 `evolis/multica.json`：以获准的 Multica 服务、空间／项目和 GitHub 仓库绑定实际论文父卡。不要从工单正文猜测仓库、工作区或 Agent。
- 沿用 `evolis/multica-roles.json` 的 `multica_workspace_id` 与 `roles.<role>.agent_id`，角色名为 `lean`、`writer`、`pdf-builder`。三者必须是不同的 Agent；Windows 用 `platform: "windows"` 表示期望，验收时仍要记录实际运行节点。
- 论文策略包含 `repository`（`owner/repo`）、`lean_dir`（如 `.` 或 `proofs`）、`tex_entry`（如 `paper/main.tex`）。从实测 PR checkout 解析实际文件时，还须验证符号链接不会使路径离开 checkout。

## 交接与回流

| 阶段 | 角色 | 可推进下一阶段的证据 |
| --- | --- | --- |
| 1 | Lean（GPT／Codex，优先 Windows） | 工作分支和提交；`lake build` 退出码为零，形式化对象无 `sorry`；定理、关键引理、证明思路和假设的交接摘要 |
| 2 | Writer（Gemini） | 消费已接受的证明交接；只修改论文，维护术语／符号对应；返回原 PR 和精确 `head` |
| 3 | PDF Builder（专用，优先 Windows） | 在该 `head` 编译，不改源；回读退出码、缺失引用、严重告警、页数及审批线程的 PDF 附件 |

每个角色单独绑定 staged 子卡。先验证实时父卡、scope 和角色；派发时保存写入意图和子卡身份，遇到不确定结果按原请求回读，不再开一张重复卡。不要在上一阶段交付尚未核验时启动下一角色。

PDF 附件回读后父卡进入 `in_review`。人工决定须绑定同一 PR、完整 `head` 与当前附件；同提交重编生成的新附件也须重新审阅。合并权限不交给角色 Agent。证明问题回 Lean，依次重新交接给 Writer 和 Builder；表述、排版及 TeX 编译错误回 Writer，再让 Builder 重编。旧 PDF、旧批准或任一 Agent 的状态都不能替代当前人工审阅。

## 实机验收资料

需指定专用 Multica 空间中的验收父卡、获准的论文仓库和三名 Agent 的绑定。验收需留存三个子卡及 Run、原 PR、首版及新版 PDF、打回理由和最终人工批准，并核验审批之前 PR 仍未合并。
