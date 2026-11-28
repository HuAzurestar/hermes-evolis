# 数学论文 Workflow（POLA-92，开发中）

`math-paper` 处理论文或演练父卡及其 Git 仓库，不是 Evolis 功能开发工单 POLA-92。资产使用 `evolis install --profile <专用测试 Profile> --add-asset math-paper` 选装。以工作流名 `math-paper` 启动；在入单步骤用操作方确认的空间和父卡 ID 完成绑定，不走会自动选择开发流的 `issue_url` 入口。真实演练可用 `examples/math-paper-smoke` 的示例，无需真实论文。

## 参数与权限

- 沿用 `evolis/multica.json`：以获准的 Multica 服务、空间／项目和 GitHub 仓库绑定实际论文父卡。不要从工单正文猜测仓库、工作区或 Agent。
- 沿用 `evolis/multica-roles.json` 的 `multica_workspace_id` 与 `roles.<role>.agent_id`，角色名为 `lean`、`writer`、`pdf-builder`。三者必须是不同的 Agent；Windows 用 `platform: "windows"` 表示期望，验收时仍要记录实际运行节点。
- `evolis/math-paper.json` 包含 `repository`（`owner/repo`）、`lean_dir`（如 `.` 或 `proofs`）、`tex_entry`（如 `paper/main.tex`）和 `reviewer_id`（指定 Multica 人工审阅成员的 UUID）。从实测 PR checkout 解析实际文件时，还须验证符号链接不会使路径离开 checkout。

## 交接与回流

| 阶段 | 角色 | 可推进下一阶段的证据 |
| --- | --- | --- |
| 1 | Lean（GPT／Codex，优先 Windows） | 工作分支和提交；`lake build` 退出码为零，形式化对象无 `sorry`；定理、关键引理、证明思路和假设的交接摘要 |
| 2 | Writer（Gemini） | 消费已接受的证明交接；只修改论文，维护术语／符号对应；返回原 PR 和精确 `head` |
| 3 | PDF Builder（专用，优先 Windows） | 在该 `head` 编译，不改源；回读退出码、缺失引用、严重告警、页数及审批线程的 PDF 附件 |

每个角色单独绑定 staged 子卡。先验证实时父卡、scope 和角色；派发时保存写入意图和子卡身份，遇到不确定结果按原请求回读，不再开一张重复卡。不要在上一阶段交付尚未核验时启动下一角色。

PDF 附件回读后父卡进入 `in_review`。人工决定须绑定同一 PR、完整 `head` 与当前附件；同提交重编生成的新附件也须重新审阅。合并权限不交给角色 Agent。证明问题回 Lean，依次重新交接给 Writer 和 Builder；表述、排版及 TeX 编译错误回 Writer，再让 Builder 重编。旧 PDF、旧批准或任一 Agent 的状态都不能替代当前人工审阅。

审阅节点先回读待审 `identity`。指定成员直接回复当前 PDF 评论，以 JSON 对象给出原 `identity` 与 `verdict`（`approve` 或 `revise`）；打回加 `category`（`proof`、`writing`、`layout` 或 `latex`）及 `reason`。该节点不关闭工单或合并 PR。Lean 构建和 PDF 编译指标来自原角色 Run 的已验证评论；GitHub 提交及 Multica 附件元数据独立回读，不把元数据核验当作重跑编译或核验 PDF 字节。

## 实机验收资料

需指定专用 Multica 空间中的验收父卡、获准的论文仓库和三名 Agent 的绑定。验收需留存三个子卡及 Run、原 PR、首版及新版 PDF、打回理由和最终人工批准，并核验审批之前 PR 仍未合并。
