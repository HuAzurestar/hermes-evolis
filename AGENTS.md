# Evolis 代码导航

源码位于 `src/evolis/` 的五层目录。下表用模块文件名索引对应测试；根目录同名 `.py` 文件只为兼容旧导入，不应在其中添加实现。

| 层 | 实现目录 |
| --- | --- |
| L1 内核 | `core/`（含 `trajectory/`、`config/`、`secrets/`、`assets/`；预留 `cost/`） |
| L2 连接器 | `connectors/git/`、`connectors/github/`、`connectors/multica/` |
| L3 工作流 | `workflows/development/`、`workflows/release_promote/`、`workflows/math_paper/`；预留 `merge_train/` |
| L4 适配器 | `adapters/hermes/`，Hermes 原有安装入口 `_plugin/` 保持原位；预留 `claude_code/`、`pi/`、`mcp_generic/` |
| L5 用户入口 | `surfaces/cli/`、`surfaces/dashboard/`、`surfaces/daemon/`；预留 `dashboard_api/` |

`ports/`、`contracts/`、`storage/` 是 L1 支撑模块；`_plugin/` 属于 L4。各层只能依赖同层或下层。根目录兼容入口只保留转发，不作为新依赖的入口；随包 `assets/` 只放资源，不放业务实现。

| 代码位置 | 职责 | 对应测试 |
| --- | --- | --- |
| 根目录 `evolis.py`、`pyproject.toml`；`surfaces/cli/` | 源码入口、包命令入口、依赖引导；`cli.py` 保留参数与分发，`run_commands.py`、`dashboard_commands.py`、`trajectory_commands.py` 处理各领域命令 | `test_cli.py`、`test_cli_domain_dispatch.py`、`test_cli_profile_defaults.py`、`test_runtime_setup.py` |
| `lifecycle.py`、`profile.py`、`hermes_runtime.py` | 安装、诊断与卸载；Profile 归属和 Hermes 运行时定位 | `test_lifecycle.py`、`test_named_profiles.py`、`test_runtime_setup.py` |
| `lifecycle_payload.py`、`lifecycle_legacy.py` | 插件载荷发现、安装回执；无回执旧版的只读哈希表（常规发布不更新）。插件运行时依赖用静态包内相对导入声明，无需修改清单。 | `test_lifecycle_payload.py`、`test_lifecycle.py` |
| `workflow.py`、`run_store.py`、`workspace.py` | Workflow／Task 定义加载、Run 快照与修订、Git worktree | `test_workflow.py`、`test_run_store.py`、`test_workspace.py` |
| `core/session_binding.py`、`core/session_entry.py`、`core/checkout.py`、`core/task_tools.py` | 主会话绑定与入单计划、任务认领与裁决、受控工具分发；注册接口见 `core/workflow_registry.py`、`core/task_tool_registry.py` | `test_session_binding.py`、`test_session_entry.py`、`test_checkout.py`、`test_workflow_registry.py`、`test_task_tool_registry.py` |
| `_plugin/`、`continuation.py`、`clarify.py`、`await_tool.py`、`external_await.py`、`tui_control.py` | Hermes 插件与 Hook、续行、原生澄清、操作等待、TUI 控制 | `test_hooks.py`、`test_guides.py`、`test_await_tool.py`、`test_tui_control.py` |
| `storage/` | SQLite/WAL、编号迁移、Run 快照、blob 与统一审计；扩展约定见 `docs/sqlite-storage.md` | `test_storage.py`、`test_storage_legacy.py` |
| `query.py`、`run_events.py` | 只读查询与 Run 事件记录 | `test_query.py`、`test_read_views_regression.py` |
| `dashboard.py`、`dashboard_runs.py`、`dashboard_preview.py` | 本机 HTTP 与 Hook 查看器、Run 页面、工作流与任务卡界面 | `test_dashboard.py`、`test_dashboard_runs.py`、`test_dashboard_preview.py` |
| `dashboard_multica.py`、`multica_integration.py` | Dashboard 的 Profile 级 Multica 设置；连接、认证引用、工作区与角色 | `test_dashboard_multica.py`、`test_multica_integration.py` |
| `git_experiment.py`、`github_delivery.py`、`development_delivery.py`、`multica_intake.py` | Git 实验、GitHub 交付工具、Multica 入单 | `test_git_experiment.py`、`test_github_delivery.py`、`test_development_delivery.py`、`test_multica_intake.py`、`test_multica_pr_smoke_recovery.py` |
| 根目录 `examples/` | Workflow／Task 示例与测试场景，不是正式随包资产 | 对应功能测试；示例入口在各子目录 |
| `assets/` | 随包分发的 Workflow／Task 资源，保留原打包路径，与 `examples/` 分开 | `test_builtin_assets.py` |
| `ports/`、`contracts/`；根目录 `docs/contracts/` | v0.4 跨模块接口、守护进程 RPC、Dashboard OpenAPI、配置与密钥契约、SQLite 迁移规划 | `test_v04_*.py` |
| `surfaces/daemon/` | 独立守护进程核心与本机 Unix RPC；不替换现有 CLI 或 Hermes 入口 | `test_daemon_*.py` |
| 根目录 `docs/`、`tests/` | 内部设计说明、`unittest` 测试入口 | `test_*.py` |

## 本地测试

在仓库根目录、已激活的开发虚拟环境中运行：

```sh
python -m pip install -e ".[quality]"
pre-commit install
pre-commit run --all-files
python -m pytest -n auto --dist worksteal tests
python -m pytest tests/test_workflow.py -v
```

全量测试由 pytest-xdist 自动分配并行进程。要像 CI 一样列出最慢的 15 项，在命令中加上 `--durations=15`。定向测试时，将 `test_workflow.py` 换成上表对应的测试文件名。

## 代码守卫

- 新模块通过 `__all__` 声明模块公开接口；跨模块不要导入 `_` 开头的私有成员。Python 新文件不超过 500 行；已有大文件不得增行。
- Ruff 复杂度上限 10；库内不使用 `print`，避免 `yaml.load`、`shell=True`、拼接 SQL；读取进程环境统一走配置层。`core/` 和 `ports/` 按 Pyright strict 检查，其余源码按 basic 检查。
- 已有问题按身份冻结，不是可复用的额度。修复时同步删除对应基线记录，不为新问题扩大基线。详见 [架构与代码质量门禁](docs/architecture-quality.md)。
