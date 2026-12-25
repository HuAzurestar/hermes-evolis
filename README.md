# Hermes Evolis

Evolis 为 [Hermes Agent](https://hermes-agent.nousresearch.com/docs/) 提供独立的工作流 Profile，在 Dashboard 中查看 Run、任务进度和证据。它不修改 Hermes 源码，也不切换全局默认 Profile。

## 快速开始

准备 Git、[uv](https://docs.astral.sh/uv/getting-started/installation/)、Python 3.10 或更新版本，以及已安装的 Hermes Agent。在同一终端确认 `hermes --version` 和 `uv --version` 可用。

```sh
uv tool install "git+https://github.com/HuAzurestar/hermes-evolis.git@latest"
evolis install
evolis doctor
hermes --profile evolis model
evolis start
```

首次配置模型时按 Hermes 提示完成认证。`evolis install` 创建专用 Profile，无需手动创建；`doctor` 检查组件与配置，不测试模型连通性；`start` 打开该 Profile 的 Hermes 终端界面。

在另一个终端运行 `evolis dashboard`，打开命令打印的本机 URL（默认 `http://127.0.0.1:8765`）。首次使用时运行列表可能为空，Dashboard 不依赖终端界面保持打开。远程网页审批须配置[受信任的 HTTPS 反代](docs/operator-setup.md#网页审批与-https-反代)。

在 macOS 或 Linux 上，可以先运行 `evolis up` 做本机诊断，无需设置环境变量。它报告 Hermes、Claude Code 和 Pi 的探测结果，只初始化或修复 Evolis 管理的 Profile，并启动诊断 Daemon 与单 Profile 本机 Dashboard。未安装 Hermes 时，默认在 `~/.evolis/profiles/` 下创建诊断 Profile。要停止这两个服务，使用 `evolis daemon stop --profile-root <命令打印的 Profile 路径>`。`up` 不安装宿主适配器、配置凭据或启动 Run；要运行 Hermes 工作流，仍按上面的安装步骤操作。

## 选装工作流

`evolis install` 不默认选装工作流。以下命令列出内置资产、安装 `verify-only`，以及在升级 CLI 后更新已选装资产：

```sh
evolis install --list-assets
evolis install --add-asset verify-only
evolis install --upgrade-asset verify-only
```

| v0.3 内置工作流 | 适用场景 |
| --- | --- |
| `evolis-development` | Evolis 自身开发和热测交付 |
| `generic-pr-development` | 其他 Git 仓库的 PR 开发与评审 |
| `evolis-release-promote` | 将已验证的构建晋级到指定发布目标 |
| `math-paper` | 数学论文写作、Lean 证明、PDF 构建与评审 |
| `verify-only` | 在 Git 工作区自测，不发布 |
| `local-git-workspace` | 使用独立 worktree 完成本地 Git 工作 |

## 升级与卸载

`@latest` 跟踪稳定渠道，`@preview` 跟踪预览渠道，`@0.3` 固定于 0.3 版（tag 不加 `v`）。

默认 React Dashboard 的顶栏会提示有更新的稳定版或预览版可用。提醒只读，不安装更新或重启进程；`evolis up` 打印的单 Profile 旧版页面不显示这条提醒。

```sh
evolis update --check  # 只检查稳定版
evolis update          # 更新 CLI；更新后重新运行 evolis install 刷新 Profile 组件
```

切换渠道、固定版本和 Windows 更新等细节见[安装与运维](docs/operator-setup.md)。卸载前退出目标 Profile 的终端界面：

```sh
evolis uninstall
uv tool uninstall hermes-evolis
```

`evolis uninstall` 保留 Profile、工作流和 Task 定义、运行历史与证据，不卸载 Hermes；还要查询这些记录时，可保留 CLI。若用 `--profile` 选择了其他 Profile，操作时始终使用同一名称。

## 文档

v0.3 提供统一交互内核与网页审批、Workflow Config、项目上下文、双轨 Trajectory 与 Dashboard 时间线，以及 Run 取消与离线唤醒。

| 想了解 | 文档 |
| --- | --- |
| 安装排错、升级、网页审批 | [安装与运维](docs/operator-setup.md) |
| 工作流执行、Run 取消和恢复 | [运行机制](docs/workflow-runtime.md) |
| 开发、评审和论文流程 | [开发工作流](docs/development-workflows.md) · [数学论文工作流](docs/math-paper-workflow.md) |
| 配置与项目规则 | [Workflow Config](docs/workflow-config.md) · [项目上下文](docs/project-context.md) · [环境变量与凭据](docs/env-secrets.md) |
| 表单、证据与时间线 | [交互内核](docs/interaction-kernel.md) · [Trajectory](docs/trajectory.md) |
| Claude Code 适配器预览 | [Hook 配置与集成边界](docs/claude-code.md) |
| 版本与仓库结构 | [发布治理](docs/release-governance.md) · [代码导航](AGENTS.md) |

## 许可

Evolis 采用 [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)（SPDX 标识符：`LicenseRef-MITNC-1.0`）。除第 2 节定义的排除主体外，任何个人或实体均可依照许可条款自由使用、复制、修改、合并、发布、分发、再许可及销售本软件。

排除主体包括 Anthropic, PBC 及其关联实体、代表它们行事的人员，以及这些实体自行运营或由他人代为运营的自动化系统和模型等。再分发、再许可和衍生作品仍须遵守第 2 节。完整的许可范围与条件以 [LICENSE](LICENSE) 为准。本许可不改变 Hermes Agent 或第三方组件各自的许可。
