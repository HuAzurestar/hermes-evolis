# Hermes Evolis

Evolis 为 [Hermes Agent](https://hermes-agent.nousresearch.com/docs/) 提供独立的工作流 Profile。用 `evolis` 安装和启动组件，在本机 Dashboard 查看流程运行、任务状态和证据。Evolis 不修改 Hermes 源码，也不切换全局默认 Profile。

## 安装 CLI 与选择版本

准备 Git、[uv](https://docs.astral.sh/uv/getting-started/installation/) 和 Python 3.10 或更新版本。安装 Profile 组件前，先确认同一终端中的 `hermes --version` 和 `uv --version` 可用。访问私有仓库时，先确保当前终端的 Git 已通过授权账号认证。

```sh
uv tool install "git+https://github.com/HuAzurestar/hermes-evolis.git@main"
```

`@main` 跟踪主分支，固定到某次提交时可把 `main` 换成完整 SHA。已跟踪 `main` 的安装用 `uv tool upgrade hermes-evolis` 更新；若要换渠道或固定版本，用 `uv tool install --reinstall` 加上新的 Git 地址。

发布后，稳定和开发渠道分别使用 `@latest` 和 `@preview`；也可安装已发布的固定版本或热测快照 tag。`uv` 按原样查找 ref，不会自动补 `v`；如果所选 tag 尚未发布，请使用 `@main` 或一个已存在的提交 SHA。安装或升级 CLI 本身不改变 Profile；要安装或更新 Profile 内的组件，还需运行 `evolis install`。

```sh
evolis --version
evolis update --check                 # 查看最新稳定版，不安装
evolis update                        # 切换到最新稳定版（默认渠道）
evolis update --channel preview       # 切换到最新已发布预览版
evolis update --channel test --check   # 查看高于当前 develop 的已发布热测版
evolis update --channel test           # 更新到符合条件的热测版
```

`update` 按固定 tag 查找版本（稳定 `x.y`，预览 `x.y.n`，新热测 `x.y.n.yyyymmddhhmmss.sha3`）；只更新当前 `uv tool` 管理的 CLI。热测包保留分支起点的批次号，例如 `0.2.2.post20261128013248+g4b1`，需显式选择，并只接受实际包版本严格高于远端 `develop` 的固定 tag。主动在 CLI 切换稳定与预览渠道可能回到较旧的版本；运行中的程序要重新打开才会使用新 CLI 代码。

Windows 会在本次 CLI 退出后再替换程序；看到「已排队」不代表已成功，完成状态以命令打印的日志为准。若其他 Evolis 进程仍占用该安装，先关闭它们再更新 CLI；普通的 Profile 安装不需要关闭 Dashboard。

## 快速开始

在终端运行：

```sh
evolis install
evolis doctor
hermes --profile evolis model
evolis start
```

1. `install` 创建并安装专用的 `evolis` Profile；不需要先手动创建同名 Profile。再次运行可修复缺项或更新受管组件，不覆盖冲突文件。默认不继承模型；显式使用 `evolis install --inherit-default-model` 时，只为未选模型的目标填入默认 Profile 的模型和提供商，不复制凭据，也不覆盖已有模型。
2. `doctor` 只检查 Profile 的组件与配置，不检查模型是否能连通，也不启动 TUI。
3. 首次对话前，用 `hermes --profile evolis model` 为该 Profile 选择模型和提供商，并按 Hermes 的提示完成认证。`start` 随后打开这个 Profile 的 Hermes TUI。

在另一个终端启动本机 Dashboard：

```sh
evolis dashboard
```

打开命令打印的本机 URL（默认 `http://127.0.0.1:8765`）。通过左上角选择 Profile，查看工作流、运行记录或证据。没有运行记录时会显示空列表。无需先启动 TUI；按 Ctrl+C 只关闭这个 Dashboard。

侧栏和「运行列表」可按状态筛选并切换排序；打开某个 Run 时会保留当前筛选条件。

本地操作员可用 `evolis run cancel <run-id> --reason "<可选原因>" --profile <name>` 正式废弃未完成的 Run。废弃会释放会话绑定并禁止后续执行，但保留任务状态和审计记录；它不会取消已派发的外部任务。默认保留 worktree。只有显式指定 `--prune-worktree` 时，才尝试回收该 Profile 内属于此 Run 的干净 Git worktree；有改动时保留目录。启用下述受信任的 Operator Proxy 后，也可从 Run 详情页确认废弃。

待确认的 Run 会显示「待确认」或「待审批」。在受信任的 HTTPS 反代后启用网页操作时，反代必须先认证具有审批权限的操作员，删除所有客户端提供的 `X-Evolis-Operator-Proxy` 请求头，并在通过认证后才注入服务端令牌；同时保留浏览器的 `Origin` 和 `Sec-Fetch-*`，将上游 `Host` 设置为 Dashboard 的回环地址。若使用 `/evolis` 挂载，设置 `EVOLIS_DASHBOARD_OPERATOR_BASE_PATH=/evolis` 并在转发前去掉该前缀；Dashboard 会为通过认证的页面生成带此前缀的导航。Dashboard 服务接收 `EVOLIS_DASHBOARD_ACTION_ORIGIN`（仅 HTTPS 源，无路径）和 `EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN`（独立随机令牌）；未配置则不开放网页审批。不要将令牌暴露给浏览器、Agent 进程或日志。能读取 Dashboard 进程凭据或直接写入 Run 存储的同权限进程不属于该 HTTP 信任边界。

安装 Profile 或内置资产时不用重启 Dashboard：原服务继续运行，下一次刷新读取新的 Profile 和资产数据。侧栏「版本更新」可检查已发布的版本；勾选「包含热测版」才会查热测。有更高版本时点击对应的「更新」按钮；没有可更新版本时保留灰色「更新 CLI」按钮并说明原因。网页不会降级或修改 Hermes Profile。macOS/Linux 不会自动重启 Dashboard；Windows 的更新按钮会提示并关闭当前 Dashboard，让后台在进程退出后替换程序。重新运行 `evolis dashboard` 才会加载新版本。

## 内置工作流

内置资产随安装包分发。普通 `evolis install` 不会擅自选装 Workflow；可以先预览，再选择安装「只验证、不发布」：

```sh
evolis install --list-assets
evolis install --preview-asset verify-only
evolis install --add-asset verify-only
```

默认目标是 `evolis` Profile；使用其他 Profile 时，所有命令加同一个 `--profile <名称>`。选装会同时安装依赖的 Task，不安装外部工具。再次运行 `--list-assets` 可查看已装版本和冲突。更新 CLI 后，用 `--upgrade-asset verify-only` 更新资产；用 `--configure-asset verify-only --definition ./verify-only.yaml` 提交保留原 Task 依赖的自定义 Workflow；用 `--remove-asset verify-only` 移除它。升级不会覆盖本地改动，移除会保留其他 Workflow 仍在用的 Task 和 Run 历史。

「只验证、不发布」需要一个 Git 工作区，配置和运行原理见[工作流与运行机制](docs/workflow-runtime.md)。

## 常见配置与排错

| 情况 | 处理方式 |
| --- | --- |
| 找不到 `evolis` | 用 `uv tool list` 确认已安装，再运行 `uv tool update-shell` 并重开终端。 |
| 找不到 `hermes` 或无法读取 Git 仓库 | 在同一终端检查 `hermes --version` 或 `git ls-remote https://github.com/HuAzurestar/hermes-evolis.git HEAD`；分别处理 Hermes 安装或 Git 仓库权限。 |
| `doctor` 报 `MISSING` 或 `CONFLICT` | 对缺项重跑同一 Profile 的 `install`；有冲突时先核对提示中的文件或配置，不要覆盖已有的普通 Hermes Profile。 |
| 想用独立测试 Profile | 给 `install`、`doctor`、`start` 和 `uninstall` 都加 `--profile evolis-test`，配置模型时也使用同一名称；在 Dashboard 菜单中选择它。 |
| Dashboard 端口占用或想看备份 | 用 `evolis dashboard --port 0` 自动选端口；离线备份用 `evolis dashboard --profile-root "<备份目录>"`。 |
| 自定义 Hermes 或单独构建的 TUI | 通常不需配置。必要时设置 `HERMES_PYTHON` 为 Hermes 使用的 Python，`HERMES_TUI_DIR` 为含 `dist/entry.js` 的 TUI 目录。运行时环境变量优先于当前工作目录的 `.env`；凭据仍由 Hermes Profile 管理。 |

## 卸载

先退出目标 Profile 的 TUI；如果使用了自定义 Profile，卸载时仍要传入相同的 `--profile`。以下命令分别移除 Profile 内的组件和独立 CLI；如果还要查询历史，可保留 CLI：

```sh
evolis uninstall
uv tool uninstall hermes-evolis
```

`evolis uninstall` 保留 Profile、工作流、任务卡、运行历史和证据，不卸载 Hermes。

进一步阅读：[代码导航](AGENTS.md) · [工作流与运行机制](docs/workflow-runtime.md)

## 许可

Evolis 采用非商业源码许可与单独商业授权的双许可模式。[PolyForm Noncommercial License 1.0.0](LICENSE)（`PolyForm-Noncommercial-1.0.0`）允许依条款为非商业目的及许可列举的个人用途使用、修改和分发。未经单独授权，不得将软件用于该许可证不允许的商业用途（包括商业盈利）。如需商业授权，请联系[仓库维护者](https://github.com/HuAzurestar)。完整的许可范围与条件以 [LICENSE](LICENSE) 为准；此许可不改变 Hermes Agent 或第三方组件各自的许可。
