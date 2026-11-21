# Hermes Evolis

Evolis 是独立的 Python 项目，不修改 Hermes 源码。当前版本只提供 `evolis start`：用已有 Hermes 安装打开指定 Profile 的 TUI。它不创建或切换全局默认 Profile，不安装插件，也不创建 PR11 的业务验收仓库。

## 从干净检出启动（Windows PowerShell）

准备 Git、Python 3.10+，以及已经能启动 TUI 的 Hermes 安装。实机验证目标为 Hermes `647db4dd`。另准备已有的专用 Profile（默认名 `evolis`）；本版不负责创建 Profile。可用 `hermes profile list` 查看已有名称，或按需先手动运行 `hermes profile create evolis --no-alias`，并完成必要的 Hermes 配置。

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
.\.venv\Scripts\evolis.exe start
# 或显式指定一个已存在的测试 Profile：
.\.venv\Scripts\evolis.exe start --profile evolis-test
```

macOS/Linux 上，使用 `python3 -m venv .venv`、`.venv/bin/python -m pip install .`、`cp .env.example .env` 和 `.venv/bin/evolis`。如果激活了 venv，可以直接运行 `evolis`。

## 配置与排错

- 只从当前工作目录读 `.env`，不向上查找。启动器仅从中读取 `HERMES_PYTHON` 和 `EVOLIS_PROFILE`；实际 Hermes 凭据仍由其 Profile 管理。不要提交真实 `.env`。
- 已设置的环境变量优先于 `.env`；`--profile` 优先于 `EVOLIS_PROFILE`。未配置 Profile 时，仍显式向 Hermes 传入 `evolis`，不会使用当前激活的 Profile。指定不存在的 Profile 时由 Hermes 报错。
- `HERMES_PYTHON` 推荐使用绝对路径；相对路径以当前工作目录为准，不搜索 `PATH`。路径不正确时会明确指出 `HERMES_PYTHON`；若 Python 提示找不到 `hermes_cli.main`，检查是否误用了 Evolis venv 或系统 Python。

## 自测

安装后运行 `python -m unittest discover -s tests -v`（在 Evolis venv 内）。这些测试覆盖启动参数、配置优先级及错误路径；实际 TUI 启动需在终端中按上面的步骤验证。
