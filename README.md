# Hermes Evolis

Evolis 是独立的 Python 项目，不修改 Hermes 源码。它可安装、诊断和卸载专用 Profile 的 Evolis 组件，并启动真实 Hermes TUI。不切换全局默认 Profile，也不创建 PR11 的业务验收仓库。

## 从干净检出启动（Windows PowerShell）

准备 Git、Python 3.10+，以及已经能启动 TUI 的 Hermes 安装。实机验证目标为 Hermes `647db4dd`。不要预先手工创建同名 Profile；安装器会创建并标记自己管理的 `evolis`。

```powershell
git clone https://github.com/HuAzurestar/hermes-evolis.git
cd hermes-evolis
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\evolis.exe --help
Copy-Item .env.example .env
```

编辑当前目录的 `.env`。将 `HERMES_PYTHON` 指向 **Hermes 安装环境的 Python**（能导入 `hermes_cli.main`），不是新建的 Evolis `.venv`，也不是 `hermes.exe`。下面是路径格式示例，不是固定安装位置；Windows 建议用 `/`：

```dotenv
HERMES_PYTHON="C:/path/to/Hermes environment/Scripts/python.exe"
EVOLIS_PROFILE=evolis
```

```powershell
.\.venv\Scripts\evolis.exe install
.\.venv\Scripts\evolis.exe doctor
.\.venv\Scripts\evolis.exe start --profile evolis
# 或显式指定一个已存在的测试 Profile：
.\.venv\Scripts\evolis.exe start --profile evolis-test
```

macOS/Linux 上，使用 `python3 -m venv .venv`、`.venv/bin/python -m pip install .`、`cp .env.example .env` 和 `.venv/bin/evolis`。如果激活了 venv，可以直接运行 `evolis`。

## 安装、修复与卸载

- `install`、`doctor`、`uninstall` 只操作 Hermes 自身解析的数据根下的 `profiles/evolis`。它们不接受 `--profile`，也不读 `EVOLIS_PROFILE` 来决定修改目标。发现同名但未标记为 Evolis 管理的 Profile 时会拒绝修改，不自动接管。新 Profile 不克隆凭据；如需对话，按 Hermes 正常流程为 `evolis` 配置模型和认证。
- Evolis 管理 `plugins/evolis` 下的两个插件入口文件、`plugins.enabled` 中的 `evolis`、`plugins.entries.evolis.allow_gateway_injection`，并确保 `workflow/`、`evolis/runs/`、`evolis/evidence/` 存在。当前插件入口不注册 Hook 或工作流工具，也不发送消息。
- `doctor` 不修改配置，逐项报告 `OK`、`MISSING` 或 `CONFLICT`；有缺项或冲突时退出 `1`。重跑 `install` 补齐缺项，不覆盖已有数据；遇到被改写的入口文件或显式拒绝的配置时停止并报告，不覆盖用户选择。
- 退出正在运行的 Evolis TUI/服务后运行 `evolis uninstall`。它移除 Evolis 的注册和权限，保留专用 Profile、归属标记、其他插件配置、Workflow、Run 和 Evidence。卸载后 `doctor` 报插件缺项属于预期；再次 `install` 可恢复组件。

## 配置与排错

- 只从当前工作目录读 `.env`，不向上查找。启动器仅从中读取 `HERMES_PYTHON` 和 `EVOLIS_PROFILE`；实际 Hermes 凭据仍由其 Profile 管理。不要提交真实 `.env`。
- 已设置的环境变量优先于 `.env`；`--profile` 优先于 `EVOLIS_PROFILE`。未配置 Profile 时，仍显式向 Hermes 传入 `evolis`，不会使用当前激活的 Profile。指定不存在的 Profile 时由 Hermes 报错。
- `HERMES_PYTHON` 推荐使用绝对路径；相对路径以当前工作目录为准，不搜索 `PATH`。路径不正确时会明确指出 `HERMES_PYTHON`；若 Python 提示找不到 `hermes_cli.main`，检查是否误用了 Evolis venv 或系统 Python。

## 自测

安装后运行 `python -m unittest discover -s tests -v`（在 Evolis venv 内）。这些测试覆盖启动参数、配置优先级及错误路径；实际 TUI 启动需在终端中按上面的步骤验证。
