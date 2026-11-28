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

已安装的旧资产用 `--upgrade-asset`。在目标 Profile 的 `.env` 配置 `TEST_REPO_DIR`（授权仓库的 Git checkout，唯一 HTTPS GitHub origin）和 `WORKSPACE_ROOT`（在源仓库之外）。Profile 模型使用正常的 Hermes 配置；本流程不复制凭据。重新打开该 Profile 的 Ink；在有效工具目录里应可发现 `evolis_run`、`evolis_checkout`，有渐进式披露时从 `tool_search` 查找。

直接下达开发命令或粘贴完整 Multica 工单链接。系统 Guide 在无 Run 时提供入口；链接识别后由 `evolis_run(issue_url=...)` 调已认证的原生 Multica CLI，按授权 scope 和 checkout 的同一 GitHub 仓库选流。裸链接与“完成 <链接>”采用同一入口。已有 Run 不自动替换；只读查看不是开发命令。不按工单标题里的关键词或工单正文给定的远端 URL 重新定向。若工作区映射、资产或仓库缺失，修正对应 Profile 配置，不绕去浏览器或默认目录完成。

`<profile>/evolis/multica.json` 只需要当前授权 scope，例如（分类和 UUID 以实际工单为准，项目无归属时为 `null`）：

```json
{
  "server_url": "https://multica.example.org/multica",
  "cli_profile": "existing-native-profile",
  "scopes": [{"workspace_slug":"team","workspace_id":"<uuid>","project_id":null,"repository":"owner/repo"}]
}
```

如果 `multica` 不在 PATH，用 `cli_path` 指向安装好的绝对可执行路径，例如 Windows Multica 桌面内置 `multica.exe`；不需要 browser cookies。该 Profile 独立仓库只接受匹配的 scope。绑定工单时用 `<profile>/evolis/multica-roles.json` 的 `multica_workspace_id` 和 `roles.reviewer.agent_id`，可指定可选的 `platform`；要配置同工作区获准且独立的 Agent，不把自审当评审。无工单时不要求配置 Multica，使用 Hermes 的独立子代理评审回执。两类回执都需绑定完整 head 和实际证据。

## 工作和授权边界

1. **入单。** 原工单先声明并持久化目标，再原生绑定、读详情，Checkout 必须有当前认领的详情回执；直接需求只需记录工作内容。不会因题目过短另建 Multica 工单。
2. **准备 / 开发。** 创建独立 Git 工作树，从核验的实时起点建分支；只有实际 commit 和同 SHA 自测证据才能完成 develop。需要时准备 uv 环境或 PR 信息；通过自测后再推送和开/更新 Draft。Evolis 从同步的 `develop` 开工；发布者按热测工作锚点准备基线一致的 `release-*`，在开 PR 和评审前写入 `evolis/evolis-development.json` 的 `release_branch`。
3. **评审。** 先回读开放 PR 的仓库、分支、head 和基线。Multica 在原单派审，按触发评论、Agent、Run、直接回复和 SHA 核验；仍在执行时可订阅原请求。无工单用 Hermes Await，并要求独立评审对象和依据。修改意见用 `revise` 回到 develop，保留同一 Run/工作树/PR；旧候选证据不放行新候选。
4. **需求者验收。** 给出 PR、完整 head、功能和方法、隔离 uv 环境或复现方法；Evolis 另需针对改动的实机测试证据（隔离 Profile、独立端口、可达性）。合并授权要求对 PR、head、目标、base 绑定的原生确认，不能从聊天摘要、CI 或评审推断。当前支持以 Hermes 原生澄清表单确认；邮件或普通聊天文本不会产生此回执。
5. **合并。** 默认由已获准的发布者合入，然后独立取回目标分支验证父级和文件树。可选由开发 Run 提交精确 SHA 的 GitHub 合并请求：操作者须在 `evolis/<workflow-id>.json` 明确录入 `repository` 和 `allow_merge: true`，PR 必须已不是 Draft、平台检查正常、基线未变。两种方式都不会自动转 Ready 或放宽规则。GitHub 的服务器 guard 锁定 head；仍需目标分支保护防止同时更新。
6. **报告。** 在已绑定原单发布/回读交付摘要；直接需求在 Run 和会话报告。不自动关单，不把已写汇报代替真实合入。

## 普通阻塞如何恢复

在受支持的 Hermes 主会话中直接回复文字或图片即可；无需再点确认。只有宿主确认是新的交互式提交、且消息通过宿主策略检查后，任务才会沿用原认领恢复。后台通知、单次非交互任务和工具输出不解锁。

如果旧宿主或当前通道无法确认回复来源，先用 `evolis run show <run-id> --profile <name> --json` 核对阻塞原因和最新 `revision`。确已排除普通阻塞时，本地操作者可用 `evolis run unblock <run-id> <task-name> --profile <name> --expected-revision <revision>` 恢复原认领。该命令也支持等待补充信息的 Checkout，但不接受审批等待或原生澄清表单；批准合并仍须使用绑定到准确 PR 版本的原生表单。

## Evolis 可选发布路径

- **热测结束**：`work-* → release-*`；验已 Squash 的远端树、固定 tag 和安装结果。
- **快速晋级**：`work-* → release-* → develop`；从验证的热测结果准备符合门禁的晋级 PR，再验证 preview 固定版本。
- **整合发布**：`develop → main → develop`；从已审 `develop` 准备稳定晋级源 PR，再从实际稳定提交走回流 PR，验固定 tag 与回流祖先关系。

这些是独立发布操作，按 [发布治理](release-governance.md) 由获准发布者执行和记录；内置开发 Run 只自动识别和核验本次热测 PR，不自动晋级、打 tag、移动别名或改分支保护。
