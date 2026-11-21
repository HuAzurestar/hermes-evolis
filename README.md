# Hermes Evolis

Evolis 是独立的 Python 项目，不修改 Hermes 源码。`evolis start` 用已有 Hermes 安装打开指定 Profile 的 TUI；`evolis dashboard` 独立运行本机调试页。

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

## Dummy Dashboard（无需启动 Hermes）

安装 Evolis 后，在已激活的 venv 中运行 `evolis dashboard`（Windows 也可直接运行 `.\.venv\Scripts\evolis.exe dashboard`）。服务在前台运行，打印 `http://127.0.0.1:8765/`。端口被占用时用 `--port 0` 自动选取空闲端口，并以实印 URL 为准。此命令不读取 `.env`、不启动 Hermes，也不需要 Workflow 或 Profile。

另开终端，替换下方端口为实际端口。以下命令也适用于 Windows PowerShell（保留 `curl.exe`，避免调用别名）：

```powershell
curl.exe -H 'Content-Type: text/plain' --data-binary 'manual <demo> & text' 'http://127.0.0.1:8765/events?source=text'
'{"hook": "manual", "step": 2}' | curl.exe -H 'Content-Type: application/json' --data-binary '@-' 'http://127.0.0.1:8765/events?source=json'
```

macOS/Linux 上将 `curl.exe` 换成 `curl`（第二条也可用 `printf '%s' '{"hook": "manual", "step": 2}'` 作管道输入）。两次 POST 均应返回 `201 Created` 和 `Event recorded.`。在浏览器打开打印的 URL，按顺序查看两条记录的方法、路径、未经 URL 解码的查询串和原始正文。JSON 不重新格式化，正文只作为文本渲染；刷新页面不会增加事件。

只监听 `127.0.0.1`，使用打印的地址访问。每条接受带 `Content-Length` 的 UTF-8 正文（最多 64 KiB，不含 NUL），最近 100 条存在内存中，`Ctrl+C` 停止即清空。**只发送手工构造的演示数据；不要把凭据或敏感工具结果放入查询串或正文。** 服务拒绝带认证或 Cookie 请求头的 POST，但不会猜测和擦除原文里的秘密。真实 Hook 的字段筛选与发送由 PR04 接入。

## 自测

安装后运行 `python -m unittest discover -s tests -v`（在 Evolis venv 内）。这些测试覆盖启动参数、配置优先级和 Dummy Dashboard 的 HTTP 行为；实际 TUI 启动需在终端中按上面的步骤验证。
