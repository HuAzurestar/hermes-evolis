# Evolis × Multica：只读入单试点

这是通过 `evolis_task_tool` 执行的第一段试点，不是完整的交付流程。它不接单、不发评论、不创建 PR、不改变远端状态。不要在正式 Profile 自动启用本模板。

1. 在隔离测试 Profile 安装候选插件，按仓库 README 配置 Git 工作区：`TEST_REPO_DIR` 指向隔离仓库，`WORKSPACE_ROOT` 指向其外部目录。仓库必须只有一个 `origin` URL，配置原值和 Git 解析后的 fetch 地址都必须匹配获准的 GitHub `owner/repository`。
2. 由运维核对测试工单和仓库的绑定后，在该 Profile 下创建 `evolis/multica-intake.json`（JSON 对象，仅这四个字段）：`workspace_id`、`project_id`、`issue_id`（均为完整 UUID）及 `repository`（GitHub `owner/repository`）。这是本次试点的管理端配置，不是工作流参数；每个测试 Profile 只绑定一张工单，不支持切换或动态路由。使用已认证的 `multica` CLI，不复制凭据。不要让模型写此配置或将其放入目标仓库。Task 权限只约束 Evolis 路由，不替代宿主对终端、配置文件和凭据的隔离。
3. 将本目录的 `task/`、`workflow/` 文件装到测试 Profile 的对应目录，不覆盖已有同名文件。用 `evolis workflow show evolis-multica-intake --profile <test-profile>` 核对结构，然后在测试 Hermes 会话创建 Run、认领 `intake`，并调用 `evolis_task_tool(task_name="intake", tool_name="evolis_multica_issue_read", tool_args={"issue_id":"<配置中的原单 UUID>"})`。
4. 仅用该读操作返回的 `call_id` 和 `issue_id` 提交成功 Checkout。验收器从同 Run、同绑定、同一有效认领的已落盘回执核对标识；拒绝只提交模型文字或引用失败的调用。回执只保存仓库、工作区、项目、工单标识和状态，不保存描述、CLI 错误原文或认证信息。`evolis run show <Run ID> --profile <test-profile>` 可查看裁决；`evolis events` 单列已落盘的工具事实，不将工具 `ok` 视为 Checkout。

接单写入、Draft PR、评审断线对账、人工批准、合并与 RE-SDE 迁移均不属于此切片。
