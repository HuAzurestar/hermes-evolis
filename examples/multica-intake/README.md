# Evolis × Multica：按 Run 绑定工单（只读）

Profile 承载 Evolis 与 Multica 的连接；Workflow / Task 是静态模板。先启动 `workflow_run`，只有用到 Multica 的步骤才验证并绑定原单。这个示例只读，不接单、不发评论、不创建 PR，也不修改远端状态。

1. 使用已登录的 `multica` CLI。由操作者在 Profile 内创建 `evolis/multica.json`，只配置连接和访问范围，不配置任何 `issue_id`：

   ```json
   {
     "scopes": [
       {
         "workspace_id": "a1111111-1111-1111-1111-111111111111",
         "project_id": "b2222222-2222-2222-2222-222222222222",
         "repository": "owner/repository"
       }
     ]
   }
   ```

   把示例值换成已核验的范围；可有多条 scope。`project_id: null` 只允许明确核准的无项目工单，不是通配符。`repository` 对非 Git Run 可省略；Git Run 必须匹配该 scope 的仓库，且 Git 配置原值与实际 fetch origin 都应唯一、匹配。可另外由操作者设置 `cli_path`（已安装 CLI 的绝对可执行文件路径）和 `cli_profile`（原生 CLI 配置名）；例如 Windows 可用桌面安装目录里的 `multica.exe` 加已有的 `--profile`，不用修改系统 PATH 或复制凭据。不要让工单正文或模型提供这些设置。配置只限制本工具，不替代宿主本身的隔离和平台权限。
2. 将 `task/` 和 `workflow/` 模板放到隔离测试 Profile 的对应目录。模板可复用；只读示例本身不需要 Git 工作区。核对 `evolis workflow show evolis-multica-intake --profile <test-profile>`。
3. `evolis_run(workflow_name="evolis-multica-intake")` 先启动，不传 Multica 参数；认领 `intake` 后调用 `evolis_task_tool(task_name="intake", tool_name="evolis_multica_issue_bind", tool_args={"issue_id":"TEST-4"})`（也接受完整 UUID，写入 Run 与 Checkout 的 `issue_id` 始终为 UUID）。Profile 只配置一个工作区时自动选定，同一工作区下有多个项目也可以省略 `workspace_id`；配置多个工作区且 Run 尚未绑定时须显式传 `workspace_id`，不会用 CLI 默认工作区，也不会逐个试。工作区、项目和 Git 仓库校验仍生效。校验成功后，绑定和真实工具回执由同一个 Run 修订提交。相同 UUID 可直接重试；用工单编号重试会在原工作区回读并核对仍指向原 UUID，不覆盖已有绑定。不同工单必须开另一个 Run。
4. 断线后恢复原 Run。`evolis_multica_issue_read` 用空 `tool_args` 回读已绑定工单和最新状态，拒绝目标覆盖。Checkout 按同 Run、同有效认领的实际成功 `call_id` 和 `issue_id` 核对，不把绑定成功本身当成步骤成功。`evolis run show <Run ID> --profile <test-profile> --json` 可查看持久绑定 `multica_issue`；不保存工单正文、CLI stderr 或凭据。

如果多个工作区可能使用同一个工单编号或 UUID，工具在尚未绑定且没有显式 `workspace_id` 时列出已配置的工作区 ID，并要求先确认目标工作区或提供完整工单链接。该列表不是查单结果：提示时未请求 Multica、未绑定。确认后在原 Run 中重试；绑定以 `workspace_id` 和 `issue_id` 共同标识，不能静默换工作区。

工单链接末段可以是 UUID 或 `TEST-4` 这样的工单编号。收到完整链接时，不要提取末段后丢掉工作区 slug。操作员配置 `server_url`（例如 `https://multica.example.invalid/multica`）和各授权 scope 的 `workspace_slug` 后，可调用 `evolis_multica_issue_bind`，`tool_args` 只传 `issue_url`。链接的服务器、路径和唯一授权 slug 必须匹配；不匹配时不调用 CLI。未配置 URL 策略时，用经确认的 `workspace_id` 和 `issue_id`，不能以默认工作区代替链接指向的工作区。

如果运维已验证可直连 Multica，而 Hermes Gateway 的代理无法到达该服务器，可在 `evolis/multica.json` 同时配置 `server_url` 和 `"intake_no_proxy": true`。它只为入单 `issue get` 子进程把已配置的服务器主机名加入 `NO_PROXY`；缺省关闭。不改变 TLS 校验、凭据、工作区权限、Gateway 代理或发布／评审工具。

旧 `evolis/multica-intake.json` 不再读取。旧 Run 的冻结定义和历史不改写；未完成的旧试点建议保留原记录，再用新版模板另开测试 Run。此改动只解决 Run 级 Multica 绑定，完整开发、研究、远程写入和异步评审不在此示例范围内。
