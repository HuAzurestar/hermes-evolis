# 两条内置开发 Workflow（POLA-87）

| Workflow | 何时进入 | 起点与交付目标 |
|---|---|---|
| `evolis-development` | 明确要求修改 Evolis，或 Multica 工单的授权仓库是 `HuAzurestar/hermes-evolis` | `develop` → Run 工作分支 → Draft PR → `release-*`（Squash） |
| `generic-pr-development` | 普通 GitHub 仓库上的直接开发要求或 Multica 工单 | `main` → Run 工作分支 → PR → `main` |

两者走 **入单 → 准备 → 开发与自测 → 评审 → 需求者验收 → 合并与回读 → 报告**。不是所有工作都需要 Multica、预建 uv 环境或额外发布。现有 Run 冻结定义，升级不会迁移它们；请用新会话试新版。

## 安装、配置与开始

```sh
evolis install --profile <profile> --add-asset generic-pr-development
evolis install --profile <profile> --add-asset evolis-development
evolis workflow list --profile <profile> --json
```

已安装的旧资产用 `--upgrade-asset`。Profile 模型使用正常的 Hermes 配置；本流程不复制凭据。重新打开该 Profile 的 Ink；在有效工具目录里应可发现 `evolis_run`、`evolis_checkout`，有渐进式披露时从 `tool_search` 查找。

### 登记本地 Git 仓库

在 `<profile>/evolis/repositories.json` 登记一个或多个受信任 checkout。路径可相对 Profile；`workspace_root` 应在仓库外，登记的 slug 必须匹配 checkout 的唯一 HTTPS GitHub origin。

```json
{
  "repositories": [
    {"repository":"owner/repo-a","repo_dir":"/path/to/repo-a","workspace_root":"worktrees","default_workflow":"generic-pr-development","allow_merge":false},
    {"repository":"owner/repo-b","repo_dir":"/path/to/repo-b","workspace_root":"worktrees"}
  ]
}
```

在本机 Dashboard 的目标 Profile「Multica 集成」可登记、编辑和移除仓库，并显式开启对应仓库的 `allow_merge`（默认关闭）。所有 `workspace: git` 的 Workflow 都优先读注册表；只有注册表不存在时才读旧 `.env` 的 `TEST_REPO_DIR` 和 `WORKSPACE_ROOT`。仓库选择与工作树在 Run 建立时固定。更换仓库需新建 Run，不编辑现有 Run。

### 可选 Multica 集成

打开本机 Dashboard、选择目标 Profile，再进「Multica 集成」。配置连接 URL、认证方式、默认连接和可选的绝对 `cli_path`（支持 Windows 的 `multica.exe`，不支持 `.cmd` 或 `.bat`）。CLI 按连接的 `cli_path`、环境变量 `MULTICA_CLI_PATH`、`PATH` 的顺序解析。CLI Profile 名称留空可使用原生默认登录态。专用凭据只登记环境变量名，不填写令牌值；页面显示凭据是否可用，不显示值，也不能替代 Hermes 进程的连通测试。通过已认证连接查询工作区和 Agent，按工作区登记默认仓库和可选项目，绑定 `reviewer` 等角色。不关联工单的 Run 走 Hermes 独立评审。两种评审都须对应完整 head 和证据。

可在自然语言中发送完整任务卡 URL、工单短号或 UUID。只有宿主确认的原始主会话输入或原生确认表单可选工单；工具输出和工单正文不授权换目标。只给标题时，`evolis_issue_search` 可只读查找候选，确认准确工单后才启动。未指定仓库时自动采用工作区默认项；有多个注册仓库且无默认项时，回复确切仓库名称或从原生表单选取，随后继续同一已核实工单，无须复输链接或键入 `repository=...`。默认工作区策略 `all` 仅涵盖该连接账号有权访问的空间；需要限制时改用 `allowlist`。连接使用的工作区、工单和角色绑定会冻结在对应 Run；更换或停用连接后原 Run 不自动改走其他连接。

旧单连接 `evolis/multica.json` / `evolis/multica-roles.json` 保持兼容入口。迁移时在 Dashboard 为每个连接重填 URL 和认证引用，再按 workspace 重新绑定角色；先用新 Run 验证，保留旧文件供需要旧配置的已存在 Run 回读。无需迁移或复制任何 Token。

## 工作和授权边界

1. **入单。** 原工单先声明并持久化目标，再原生绑定、读详情，Checkout 必须有当前认领的详情回执；直接需求只需记录工作内容。不会因题目过短另建 Multica 工单。
2. **准备 / 开发。** 创建独立 Git 工作树，从核验的实时起点建分支。Evolis 从同步的 `develop` 开工，准备阶段不依赖尚未产出的热测分支。先产出工作锚点，再按发布治理确定热测分支名和包版本；只有实际 commit 和同 SHA 自测证据才能完成 develop。
3. **评审。** Evolis 用 `evolis_development_collaborate(publish: true)` 发布已经自测的 head：从核实的 `develop` SHA 创建新 `release-*`（不覆盖既有分支），快进本 Run 的 `work-*`，打开并回读 Draft PR。`draft_published` 只确认发布；用返回的 `pr_number` 触发或回读独立评审。Multica 在原单按触发评论、Agent、Run、直接回复和 SHA 核验；仍在执行时可订阅原请求。无工单用 Hermes Await。收到与当前 head 匹配的修改意见后立即 `revise`，认领 `develop` 后修订、重测并更新原 PR。若须换目标，在同一个 Run 纳入最新 `develop`、重新确定热测包版本并自测，再用 `publish: true` 加完整 `base_sha` 切换；回读新 Draft 后关闭原未合并 Draft，保留旧分支及审计记录，不继承旧候选的评审或批准。若已落地热测，可按下节在晋级 PR 上整合最新 `develop`，无需重开或改写热测。
4. **需求者验收。** 给出 PR、完整 head、功能和方法、隔离 uv 环境或复现方法；Evolis 另需针对改动的实机测试证据（隔离 Profile、独立端口、可达性）。合并授权要求对 PR、head、目标、base 绑定的原生确认，不能从聊天摘要、CI 或评审推断。当前支持以 Hermes 原生澄清表单确认；邮件或普通聊天文本不会产生此回执。
5. **合并。** 可由已获准的发布者合入，或在需求者通过原生表单批准精确候选后，由开发 Run 使用 `evolis_development_confirm_landing(merge: true)` 请求合并。后者要求该仓库启用 `allow_merge: true`；只有未设置仓库注册表时才兼容旧 `evolis/<workflow-id>.json`。在 Evolis 热测流中，工具自动把已批准的 Draft 转为 Ready，等待该次 Ready 后的 Release CI，重核精确 head、实时目标、检查及平台要求，再请求带 SHA 的 Squash。GitHub 的 SHA guard 不锁定 base；由平台分支保护和独立落地回读防止并发目标更新被算成通过。通用仓库保留手工转 Ready。待确认或失败的远端写入不盲目重试。
6. **报告。** 在已绑定原单发布/回读交付摘要；直接需求在 Run 和会话报告。不自动关单，不把已写汇报代替真实合入。

同一个 Multica 评审触发评论可以有多次执行。没有执行或仅有一次活跃执行时继续等待；无活跃执行且只有一次成功时采用该次执行，即使先前绑定的是失败执行。多次并发活跃、多次成功或全部失败都应结束本地等待，给出明确结果而不是继续挂起。结束等待不等于通过评审：回复仍须与触发评论、评审 Agent、选中的执行及精确候选 SHA 匹配。

### Hermes 独立评审的材料

直接需求的主会话先以 `evolis_development_collaborate` 回读当前 PR，可用 `source_paths` 补充必须检查的关联文件（仓库相对路径，取固定 head，不接受工作树路径）。返回 `hermes_review_required` 后才以新 `operation_id` 调用 `evolis_await_tool`。Evolis 再核对本次认领的 PR、实时 head/base 与自测回执，从已固定的 Git 对象准备完整文本差异、变更文件源码、明确选定的关联源码及自测摘要。缺少对象、无法交付完整文本或超出材料上限时，不启动审核，不发送截断版本。

只有这次启动的子会话能调用 `evolis_read_review_materials`。第 0 页是引导页，给出清单的完整页范围、UTF-8 字节数及 SHA-256。按页号拼接完整清单并核对摘要后，再按清单读取并核对每节内容；工具不接收路径、提交或 Run ID。读取不授权执行命令；停止、换认领或解绑后不能再读取。独立审核仍须返回对应 head 的结论和实际理由；要通过，还须读齐全部页并回传正确的材料摘要。预检回执 ID 和关联文件列表的摘要都计入冻结清单；同一次认领重新预检后，旧操作不能批准新清单。只有宿主向该审核子会话的模型发送工具结果、且同一请求收到响应，才将该页计为已交付。全部读完后单独调用 `verify=true`；工具按已交付的字节重算清单与分节摘要，校验结果也必须送达。缺失请求观测、截断或内容冲突均不得通过。旧操作只可回读，不能重派或补写 PASS。修复部署后，要恢复旧 Review，应复核未变更的 PR、候选、当前认领和旧操作终态，再建立一次新的原生审核；后续验收和合并仍走原门禁。

## 普通阻塞如何恢复

在受支持的 Hermes 主会话中直接回复文字或图片即可；无需再点确认。只有宿主确认是新的交互式提交、且消息通过宿主策略检查后，任务才会沿用原认领恢复。后台通知、单次非交互任务和工具输出不解锁。

如果旧宿主或当前通道无法确认回复来源，先用 `evolis run show <run-id> --profile <name> --json` 核对阻塞原因和最新 `revision`。确已排除普通阻塞时，本地操作者可用 `evolis run unblock <run-id> <task-name> --profile <name> --expected-revision <revision>` 恢复原认领。该命令也支持等待补充信息的 Checkout，但不接受审批等待或原生澄清表单；批准合并仍须使用绑定到准确 PR 版本的原生表单。

如果任务停在 `Q` 且需要放弃旧等待，先用 `evolis run show <run-id> --profile <name> --json` 核对当前任务、`waiting_operation_id` 和 `revision`，再执行：

```sh
evolis run abort-wait <run-id> <task-name> --profile <name> \
  --operation-id <operation-id> --expected-revision <revision> \
  --reason "简述原因（勿含凭据）"
```

这会撤销该次本地等待并记入审计，把任务退回 `R`；已停止的 Run 不会因此获得执行许可。旧操作的迟到结果不能唤醒任务。命令不取消远端执行，也不生成完成、评审或审批回执；恢复后仍需通过正常回读、重审或修订流程。

## 已验证发布的轻量晋级

先安装 `evolis install --add-asset evolis-release-promote`。这是执行既有热测的晋级，不是开发新功能，不重开七阶段开发 Run。

- 调用 `evolis_run` 时必须传 `workflow_name: evolis-release-promote` 和已确认的 Multica `issue_url`。Evolis 用同一个连接、工作区、项目、工单及仓库匹配已完成的热测 Run。多个热测匹配时，在同一次启动调用中再传明确的 `source_run_id`；不会自动选最新的 Run。
- 启动时已锁定来源，`prepare-promote` 只传 `target`。晋级 `develop` 从带固定 tag 的已验热测分支切出；晋级 `main` 从带固定预览 tag 的 `develop` 切出，且须验证原热测已进入该预览。不能从热测直接跳到 `main`。
- 在晋级工作树解决冲突、更新版本并提交，由 `verify-promote` 跑完整测试。通过后可用 `publish: true` 请求原生授权开 Draft，也可用 `pr_number` 绑定已开的 Merge PR。`land-promote` 用空参数核验人工合入，或用 `merge: true` 请求授权直合。两条路径都核对实际 CI 树、合并与固定 tag；不自动移动渠道。Multica 委托执行由 POLA-97 实现，不是本流程当前的落地方式。
- 直合遇到瞬态传输错误时，先回查同一 PR。若已合并则走正常结果验证；若 PR 仍为开放、非 Draft 且可合并，且候选、目标、检查和原审批仍有效，才在同一次调用内最多重试一次。回查也失败、审批改变或调用退出后，使用空参数对账，不重新发起旧写入。

## Evolis 可选发布路径

- **热测结束**：`work-* → release-*`；验已 Squash 的远端树、固定 tag 和安装结果。
- **快速晋级**：`work-* → release-* → develop`；从验证的热测结果准备符合门禁的晋级 PR，再验证 preview 固定版本。
- **整合发布**：`develop → main → develop`；从已审 `develop` 准备稳定晋级源 PR，再从实际稳定提交走回流 PR，验固定 tag 与回流祖先关系。

这些是独立发布操作，按 [发布治理](release-governance.md) 由获准发布者执行和记录；内置开发 Run 可发布并经批准合并本次热测 PR，不自动晋级、打 tag、移动别名或改分支保护。
