# Workflow 定义与 Run 运行机制

本页说明 Evolis 的内部数据与执行边界。使用说明见 [README](../README.md)。

## 定义与冻结快照

- Profile 中的 `workflow/<id>.yaml` 使用 `schema: evolis.workflow/v1`，`id` 与文件名一致。节点用 `uses` 引用 `task/<uses>.yaml`，用 `rely` 声明前驱。v1 只支持线性依赖：首节点为 `rely: []`，其余各有一个前驱。
- 任务卡声明 `title`、`guide`、`tools` 和 `acceptance`。节点自己的 `prompt` 和 `hint` 不改写任务卡或工具白名单。执行入口解析并核对已注册能力；离线查看定义只核对 YAML 结构与依赖。
- 创建 Run 后以 `<Profile>/evolis/runs/<run_id>/run.json` 中已提交的冻结定义为准，模板的后续改动不影响既有 Run。状态变化与裁决在同一次修订提交；写入用同目录文件原子替换。出现修订冲突时重新读状态和裁决，不盲重试。
- `workspace: git` 使用 `TEST_REPO_DIR` 和 `WORKSPACE_ROOT`：优先写进 Profile 的 `.env`，两项要成对。`TEST_REPO_DIR` 指向有提交的本地 Git 工作树根，`WORKSPACE_ROOT` 位于其外。新 Run 固定完整基线 SHA，并在 `WORKSPACE_ROOT/<run_id>` 创建独立 worktree；worktree 不是操作系统沙箱。示例见 [只读双任务](../examples/read-only-continuation/README.md) 和 [只读入单](../examples/multica-intake/README.md)。

## 认领、裁决与恢复

- 绑定和控制依据 Hermes 提供的主 Session 身份，不接受模型自报身份。主会话先认领 Task，受控工具才根据 Run 的执行许可、有效认领与任务白名单放行。该边界不限制单独调用的 Hermes 原生工具。
- Checkout 用冻结的任务规则核验 Metadata 和 Evidence。只有成功裁决的提交能将当前任务置为成功并解锁后继；解锁不是代为认领。普通文件证据位于 `<Profile>/evolis/evidence/<run_id>/`，URL 引用默认只核格式，不由服务端取回。单独记录证据不等于裁决提交。
- `B`（阻塞）和 `Q`（等待操作回执）分别由匹配的原生恢复流程和原操作结果解除。表单展示、取消或普通聊天不等于提交有效的必答结果；未知回执先对照原 `call_id` / `operation_id` 与已提交修订，不另起操作重试。暂停执行许可不会清除历史裁决，也不保证已经启动的宿主动作已中止。
- 插件的续行与上下文压缩恢复从已提交 Run 重读当前指导。恢复提示、宿主接收、目标 Turn 消费以及实际 Checkout 是独立事件；任何一个都不能代替另一个。
- Hermes 在回合结束时检查当前任务的无阶段推进预算。10 次终端错误、120 条相关裁决、3 次修订或 30 分钟活跃窗口触发软提醒；达到任一阈值的两倍则暂停自动续行，Dashboard 显示等待人工恢复。等待输入或外部操作的时间不计入活跃窗口；停止后显式恢复会重置预算。预算暂停不会代替任务裁决或授予任何写权限。

## 取消 Run

本地操作员可用 `evolis run cancel <run-id> --profile <名称>` 废弃未完成的 Run，可用 `--reason` 留下原因。取消会释放会话绑定、禁止后续执行，并保留任务状态与审计记录；不会取消已派发的外部任务。默认保留 worktree。仅显式传入 `--prune-worktree` 时才尝试回收该 Profile 内属于该 Run 的干净 Git worktree；有改动时保留目录。配置[受信任的反代](operator-setup.md#网页审批与-https-反代)后，也可在 Run 详情页确认取消。

## 查询与诊断

```text
evolis workflow list
evolis run show <run_id> --json
evolis task show <run_id> <task_name>
evolis events <run_id> --task <task_name>
```

这些查询不启动 TUI；可用 `--profile-root <目录>` 读取备份。Dashboard 与离线查询从已提交数据读取，不修改任务。没有事件记录表示没有可供查看的事实，不能据此断言宿主没有执行。

默认 Dashboard 的 `/requests` 是服务级 Hook 查看器；独立诊断可以运行 `evolis dashboard --hooks-only --port 0`。如需查看真实 Hermes Hook，用所测 Profile 的 `plugins.entries.evolis.settings.dashboard_port` 指向打印的端口，并让对应宿主加载该配置。测试结束把该值设为 `0` 并重新加载。Hook 投递是尽力而为的观察，不是验收，也不应把提示词、工具参数、结果正文或凭据当作诊断样本发送。
