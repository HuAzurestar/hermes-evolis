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
    {"repository":"owner/repo-a","repo_dir":"/path/to/repo-a","workspace_root":"worktrees","default_workflow":"generic-pr-development"},
    {"repository":"owner/repo-b","repo_dir":"/path/to/repo-b","workspace_root":"worktrees"}
  ]
}
```

所有 `workspace: git` 的 Workflow（包括 `verify-only` 和自定义流）都优先读注册表；只有无注册表时才读旧 `.env` 的 `TEST_REPO_DIR` 和 `WORKSPACE_ROOT`。多仓库时用 `repository="owner/name"` 选择；选择与工作树在 Run 建立时固定。仓库改变应新建 Run，不编辑现有 Run。

### 可选 Multica 集成

打开本机 Dashboard、选择目标 Profile，再进「Multica 集成」。配置连接 URL、认证方式和默认连接。选 CLI 认证时，Profile 名称留空可使用原生默认登录态；若 `multica` 不在 `PATH`，在启动 Dashboard/Hermes 的环境中设置 `MULTICA_CLI_PATH` 为本机可执行文件的绝对路径（不支持 `.cmd` 或 `.bat`），不要在网页指定可执行文件。选专用凭据时只登记环境变量名，不填入令牌值；页面显示当前 Dashboard 进程是否检测到凭据引用，不显示值，也不能替代 Hermes 进程的连通测试。通过已认证连接查询 Workspace 和 Agent，按工作区绑定 `reviewer` 等角色名（小写字母开头，只用小写字母、数字和连字符，最多 64 字符）。不关联工单的 Run 不要求 Multica，走 Hermes 独立评审。两种评审都须对应完整 head 和证据。

直接发送完整任务卡 URL，或在可唯一解析的默认连接内发送工单短号。只有本轮原始主会话输入可选工单；引用、工具输出和工单正文不授权换目标。可发送 `<任务卡> repository=owner/name`，显式选择已登记仓库并覆盖该工作区的快捷默认值。默认工作区策略 `all` 仅涵盖该连接账号有权访问的空间；需要限制时改用 `allowlist`。连接使用的工作区、工单和角色绑定会冻结在对应 Run；更换或停用连接后，原 Run 不会自动改走其他连接。

旧单连接 `evolis/multica.json` / `evolis/multica-roles.json` 保持兼容入口。迁移时在 Dashboard 为每个连接重填 URL 和认证引用，再按 workspace 重新绑定角色；先用新 Run 验证，保留旧文件供需要旧配置的已存在 Run 回读。无需迁移或复制任何 Token。

## 工作和授权边界

1. **入单。** 原工单先声明并持久化目标，再原生绑定、读详情，Checkout 必须有当前认领的详情回执；直接需求只需记录工作内容。不会因题目过短另建 Multica 工单。
2. **准备 / 开发。** 创建独立 Git 工作树，从核验的实时起点建分支。Evolis 从同步的 `develop` 开工，准备阶段不依赖尚未产出的热测分支。先产出工作锚点，再按发布治理确定热测分支名和包版本；只有实际 commit 和同 SHA 自测证据才能完成 develop。
3. **评审。** Evolis 在开 Draft PR 前用 `evolis_development_collaborate` 单独传 `release_branch`，核对目标从本 Run 的 `develop` 起点创建并冻结一次；这次回执只确认目标，不是评审通过。已在创建时明确绑定的目标不能替换，不为并行 Run 改全局配置。随后回读开放 PR 的仓库、分支、head 和基线。Multica 在原单派审，按触发评论、Agent、Run、直接回复和 SHA 核验；仍在执行时可订阅原请求。无工单用 Hermes Await，并要求独立评审对象和依据。修改意见用 `revise` 回到 develop，保留同一 Run/工作树/PR；旧候选证据不放行新候选。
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
