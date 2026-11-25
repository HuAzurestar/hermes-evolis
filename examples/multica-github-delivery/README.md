# Multica × GitHub：从工单到可核验交付

`multica-github-delivery` 用同一个 Evolis Run 串起 `intake → prepare → develop → publish → review → merge → cleanup`。仓库及分支由操作员配置，不从工单正文猜测。首版只支持一个候选 head；如果 head 或基线漂移，停下重新评估，不强推或沿用旧评审。

## 安装到隔离 Profile

1. 使用包含 `github_delivery.py` 的 Evolis 插件。把本示例的 `workflow/` 和 `task/` 卡放入**专用测试 Profile**，不要覆盖在途 Run 的冻结卡。`evolis workflow show multica-github-delivery --profile <name>` 可检查定义。此示例不是 `evolis-multica-intake`，后者仍然只读。
2. 使用拥有该仓库权限的本机 `git` 和 `gh`，以及已登录的 Multica CLI。不复制令牌、浏览器 cookie、SSH 私钥或 Hermes 凭据。先在隔离 Profile 使用的 OS 用户和进程上下文验证 Git fetch、Git push（dry run）和 `gh` 读 PR；它们的登录不一定相同。
3. 在该 Profile 的 `.env` 配置 `TEST_REPO_DIR`（已经有提交的、可信的本地 GitHub checkout，唯一的字面、实际 fetch 和实际 push `origin` 均为 `https://github.com/<owner>/<repo>.git`）及 `WORKSPACE_ROOT`（该 checkout 之外的专用目录）。Run 创建时以该 checkout 的当前 HEAD 建隔离 worktree，`prepare` 才从下面指定的远端分支 fetch 并确定真实开发起点。不使用 GitHub 的默认分支推断交付目标。
4. 由操作员设置 `<Profile>/evolis/github-delivery.json`：

   ```json
   {"repository":"owner/repo","base_branch":"approved-test-base","reviewer_id":"c3333333-3333-3333-3333-333333333333"}
   ```

   `reviewer_id` 是目标工作区内已获授权的独立 Multica Agent，需用真实名册核对。`base_branch` 必须是明确批准的目标分支，示例值不能照抄。
5. 由操作员设置 `<Profile>/evolis/multica.json`，例如：

   ```json
   {
     "server_url":"https://multica.example.invalid/multica",
     "cli_profile":"native-multica-profile",
     "scopes":[{"workspace_id":"a1111111-1111-1111-1111-111111111111","workspace_slug":"test","project_id":null,"repository":"owner/repo"}]
   }
   ```

   配真实域名、已有原生 CLI 登录名及授权范围，必要时加绝对 `cli_path`。`null` 只匹配明确授权的无项目工单。`issue_url` 中服务器与 slug 都必须匹配已配置范围，不尝试其它工作区；普通 CLI 能读某张单，不代表 Evolis Profile 已获准用它交付。不要为绕过政策补一个任意 workspace ID。

## 操作步骤和验收边界

- 在测试 Profile 显式启动 `multica-github-delivery`，把完整工单链接交给 `intake`，并给定本次允许的动作（只读、实现、发布或提测）。正文可由 Task 工具读取，不存入 Evolis Run 回执；正常 Hermes 会话仍会保留模型工具结果。正文是输入，不可用于修改账号、仓库、凭据或审批。
- `prepare` 返回本 Run 的 worktree、固定 base SHA。`configuration_required` 或其他工具错误时留在当前认领、不提交带 `external_question` 的 Checkout；修复配置后重试同一工具。`develop` 只在该 worktree 改动、提交，提交后自测并保存匹配 SHA 的测试材料。成功 Checkout 只证明证据与候选绑定，不代替可信 CI 或独立验收。
- 仅在获准外部发布后，`publish` 推送 `evolis/runs/<run_id>`，按内容和 head 回读唯一 Draft PR。远端写入前先保存意图；结果丢失时用同一 Run 回读现有分支、PR 或评论，不盲重发。`review` 在原 Multica 工单发一次提测，回读原请求、指定 Agent 的直接回复、完成的对应 Run 和完整 `PASS <head_sha>`。只有与触发评论、评审 Agent 和工单匹配的 Multica Run 才能确认派发；只有评论不算已派发。确认实际评审 Run 后，将 request 回执的 `call_id` 交给顶层 `evolis_multica_review_await`，原 Task 进入 `Q` 并释放本轮。Profile 的 Hermes 执行宿主负责只读查询原评审 Run（正常轮询间隔 15 秒）；核实终态后恢复同一认领为 `R`，唤醒原会话读取结果。必须为该专用 Profile 授予 `plugins.entries.evolis.allow_gateway_injection: true`，否则工具拒绝进入 `Q`。重载或重启继续从保存的操作回执对账，不重发评审；停止或换绑后的旧结果不能自动恢复。已冻结的旧任务卡不会自动迁移。
- 负责人明确批准、检查通过后，**由人**在 GitHub 转 Ready 并合并；不要让运行该 Workflow 的 Agent 用 shell 代替。先核对实际目标 ref 与 `prepare.base_sha` 一致、head 与评审完全相同，再用普通双父 merge commit；如果要在终端操作，可由负责人使用 `gh pr merge <PR> --repo <owner/repo> --merge --match-head-commit <approved_sha>`，不加 `--auto`、`--admin` 或 `--delete-branch`。本工作流不调用合并写 API，不支持 squash、rebase 或已漂移 base 的集成。`merge` 用 GitHub PR 记录和新的 Git 对象库独立核实落地提交、双父与树。查看到 `MERGED` 或收到通知都不能直接放行。
- `cleanup` 再次回读同一落地提交，且仅在 Run 仍有完全相同的干净 worktree 时用 Git 移除该目录；有未跟踪、忽略文件、其它本地提交、身份/权限异常时保留目录。不删除源 checkout、远端分支、报告或证据，不关工单。

项目测试 `tests/test_github_delivery.py` 走已注册的 Hermes 工具处理器和实际 Git fetch/push/merge/worktree，网络端由隔离测试替身提供；真实 GitHub/Multica 写入与宿主端到端需单独验收。这里检查的是 Evolis 的工具入口，不是对 Hermes 原生 shell 或 OS 用户的沙箱。
### 独立的一条提示词冒烟

普通交付仍由人工批准与合并。仅在指定测试 Profile 的 GitHub 策略中写入 `smoke_merge`（`workspace_id`, `issue_id`, `base_sha`, `empty_file`），才允许单一新工单在专用 `test/evolis-smoke-YYYYMMDD-HHMMSS` 基分支自动转 Ready 和普通 merge commit。候选只能在固定 seed 上新增一个指定的根目录零字节文件；匹配原评审 PASS 后才会调用 GitHub 的精确 head 合并接口，并独立取回实际落地和清理。不得借此开启普通交付自动合并。
