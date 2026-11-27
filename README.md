# Hermes Evolis

Evolis 是独立的 Python 项目，不修改 Hermes 源码。它可安装、诊断和卸载专用 Profile 的 Evolis 组件；`evolis start` 打开 Hermes TUI，`evolis dashboard` 独立运行本机 Run 状态页。不切换全局默认 Profile。

## 安装短命令（推荐）

已有可运行的 `hermes` 时，用 `uv tool install` 安装独立 CLI，在任何目录都能运行 `evolis`。初次使用 `uv` 且其命令目录不在 PATH 时，执行一次 `uv tool update-shell`，然后重新打开终端。

```text
uv tool install git+https://github.com/HuAzurestar/hermes-evolis.git
evolis install
evolis doctor
evolis start
evolis dashboard
```

已有 Evolis Profile 时，安装 CLI 不需要重跑 `evolis install`。CLI 在自己的工具环境中，不引用源码 checkout；Workflow、Task 卡和 Run 数据仍保存在 Hermes Profile 中。Dashboard 默认地址是 `http://127.0.0.1:8765`，仅本机可访问；端口冲突时用 `evolis dashboard --port 0` 并打开打印的地址。用 Ctrl+C 关闭 Dashboard，不影响 Hermes 或 Run。

## 从源码安装 Profile（Windows / macOS / Linux）

准备 Git、Python 3.10+，以及已经能启动 TUI 的 Hermes 安装。实机目标为 Hermes `647db4dd`。不要预先创建同名 Profile。

```sh
git clone https://github.com/HuAzurestar/hermes-evolis.git
cd hermes-evolis
```

确保同一终端能运行 `hermes --version`。默认使用 `PATH` 中的 Hermes，不用创建 `.env` 或查找 Hermes 的 Python。用 Python 直接运行仓库脚本：

```sh
python evolis.py install
python evolis.py doctor
# 首次启动前，为专用 Profile 单独选择模型和提供商
hermes --profile evolis model
python evolis.py start --profile evolis
```

若系统的命令名是 `python3` 或 `py`，替换上面的 `python` 即可。`install` 创建并标记专用 Profile，`doctor` 检查安装，`start` 才打开 Hermes TUI。

当前 Python 缺少 Evolis 依赖时，源码入口会优先复用可用的本地环境，否则自动在仓库创建 `.evolis-venv` 并用 pip 安装。首次补齐依赖可能需要联网；无需手动创建或激活 `.venv`，也不修改全局 Python。已有依赖时直接使用当前 Python，`--help` 和 `dashboard` 不触发自动安装。

## 安装、修复与卸载

- `install`、`doctor`、`uninstall`、`start` 和 `dashboard` 都接受 `--profile <名称>`。显式指定后只使用该目标，不因目标缺失或不受管理而回退到 `evolis`。不带参数时统一使用 `evolis`，不从环境变量或 `.env` 选择 Profile。
- `install --profile <名称>` 在 Hermes 自身解析的数据根下创建 `profiles/<名称>`，或修复同名的受管 Profile。普通 Hermes Profile 不会被接管；按名称的 `start` 也检查 Evolis 的归属标记。Hermes 的 `default` 不能由 Evolis 安装器管理，但可以在 Dashboard 浏览。插件 ID 始终是 `evolis`，与 Profile 名称无关。
- 新 Profile 不克隆凭据：支持 `--no-credentials` 的 Hermes 使用原生选项；旧宿主在空的临时 Hermes 根目录创建后再移入专用位置，避免旧版从默认 Profile 复制模型及提供商设置。如需对话，按 Hermes 正常流程为选定 Profile 配置模型和认证。
- Evolis 管理 `plugins/evolis` 下的插件入口及其 Run 控制模块、`plugins.enabled` 中的 `evolis`、`plugins.entries.evolis.allow_gateway_injection`，并确保 `workflow/`、`evolis/runs/`、`evolis/evidence/` 存在。普通 Profile 不安装此插件。
- `doctor` 不修改配置，逐项报告 `OK`、`MISSING` 或 `CONFLICT`；有缺项或冲突时退出 `1`。重跑 `install` 补齐缺项并升级未修改的 PR02 插件入口，不覆盖已有数据；遇到被改写的入口文件或显式拒绝的配置时停止并报告，不覆盖用户选择。
- 退出目标 Profile 的 Evolis TUI/服务后运行 `evolis uninstall --profile <名称>`。它移除该 Profile 内 Evolis 的注册、权限和受管插件文件，保留 Profile、归属标记、其他插件配置、Workflow、Run 和 Evidence。卸载后 `doctor` 报插件缺项属于预期；仍可用 Dashboard 看历史数据，或再次 `install` 恢复组件。

测试与日常环境分开时，每条命令都写明目标（首次启动前先为测试 Profile 配模型）：

```sh
evolis install --profile evolis-test
evolis doctor --profile evolis-test
hermes --profile evolis-test model
evolis start --profile evolis-test
evolis dashboard --port 0  # 左上角选择 evolis-test
evolis uninstall --profile evolis-test
```

## 配置与排错

- 只从当前工作目录读 `.env`，不向上查找。启动器从中读取 `HERMES_PYTHON`、`HERMES_TUI_DIR`；实际 Hermes 凭据仍由其 Profile 管理。不要提交真实 `.env`。
- 如果 Hermes Python 环境与已构建的 TUI 分开，设置 `HERMES_TUI_DIR="/实际/Hermes/checkout/ui-tui"`（目录内必须有 `dist/entry.js`）。请使用与所选 Hermes 安装对应的构建。未设置时沿用 Hermes 自身的 TUI 查找流程。
- `doctor` 检查 Profile 安装，不检查模型或 TUI。`start` 检查所选 Profile 是否已配置模型；缺少时先运行 `hermes --profile evolis model`（其他 Profile 替换名称）。配置检查不代表推理地址或认证可用，也不需要复制默认 Profile 的凭据。
- 运行时路径的环境变量优先于 `.env`。`start` 不带 `--profile` 时仍显式向 Hermes 传入 `evolis`，不会使用当前激活的 Profile。指定的 Profile 不存在时，启动失败并提示如何创建。
- `HERMES_PYTHON` 仅用于自定义安装覆盖。它应指向能在 `-I` 模式下导入 `hermes_cli.main` 的 Hermes Python，不是 Evolis 虚拟环境。相对路径以当前工作目录为准。旧配置如指向已失效的安装代次，删除这项即可恢复自动发现。

## Dummy Dashboard（无需启动 Hermes）

运行 `evolis dashboard --hooks-only`（源码入口：`python evolis.py dashboard --hooks-only`）。服务在前台运行，打印 `http://127.0.0.1:8765/`。端口被占用时用 `--port 0` 自动选取空闲端口，并以实印 URL 为准。此模式不读取 `.env`、不调用 Hermes，也不需要 Workflow 或 Profile。

另开终端，替换下方端口为实际端口。以下命令也适用于 Windows PowerShell（保留 `curl.exe`，避免调用别名）：

```powershell
curl.exe -H 'Content-Type: text/plain' --data-binary 'manual <demo> & text' 'http://127.0.0.1:8765/events?source=text'
'{"hook": "manual", "step": 2}' | curl.exe -H 'Content-Type: application/json' --data-binary '@-' 'http://127.0.0.1:8765/events?source=json'
```

macOS/Linux 上将 `curl.exe` 换成 `curl`（第二条也可用 `printf '%s' '{"hook": "manual", "step": 2}'` 作管道输入）。两次 POST 均应返回 `201 Created` 和 `Event recorded.`。在浏览器打开打印的 URL，按顺序查看两条记录的方法、路径、未经 URL 解码的查询串和原始正文。JSON 不重新格式化，正文只作为文本渲染；刷新页面不会增加事件。

只监听 `127.0.0.1`，使用打印的地址访问。每条接受带 `Content-Length` 的 UTF-8 正文（最多 64 KiB，不含 NUL），最近 100 条存在内存中，`Ctrl+C` 停止即清空。手工 POST 仅使用演示数据；服务不会擦除正文里的秘密。

## 用真实 Hermes Hook 验证

1. 更新 Evolis 并重跑 `install` 和 `doctor`。在同一台机器开一个终端运行 `evolis dashboard --hooks-only --port 0`，记下打印的端口。
2. 运行 `hermes --profile evolis config set plugins.entries.evolis.settings.dashboard_port <实际端口>`，再运行 `evolis start --profile evolis`。端口由执行 Hook 的 Hermes 进程从专用 Profile 读取。若 TUI 复用已加载插件的 Gateway，需在该 Gateway 上重新加载插件或重启后再验证。未设置或非有效整数端口时不发送事件。
3. 在 TUI 请 Agent 用 `read_file` 只读一次无敏感信息的文本文件，并核对回复。刷新页面，应依次看到 `pre_llm_call`、`pre_tool_call`、`post_tool_call`、`post_llm_call`。按 `session_id` 与 `turn_id` 查找该轮；工具前后用相同的 `tool_call_id` 关联。宿主没给的字段显示 `unknown`，不使用 `task_id` 代填。
4. 停止 Dashboard（不是仅关闭浏览器），在同一个 TUI 重做同一操作。Agent 应仍能读到文件并回复。测试结束后退出 TUI，将 `plugins.entries.evolis.settings.dashboard_port` 设为 `0` 并重新加载插件（禁用发送）。

插件只向本机 `/events` 发送原生 Hook 名、宿主 ID、工具名及宿主提供的结果状态和耗时。不发送提示词、工具参数、工具结果正文、错误消息或凭据。`201` 仅表示记录被接收；`post_tool_call.status` 是宿主状态，不是任务验收。发送由有界后台队列尽力交付，不重试；面板断开、队列满或进程退出时可能丢失记录，但回调不等待网络，也不修改 Hermes 的执行。

## Workflow v1 定义加载（PR06）

在 Profile 中用 `workflow/<id>.yaml` 定义编排，入口声明 `schema: evolis.workflow/v1`，`id` 与文件名一致。每个节点必须声明唯一的 `id`、引用 `task/<uses>.yaml` 的 `uses` 和前驱节点列表 `rely`。首节点显式写 `rely: []`；后续节点各有一个前驱，书写顺序不影响加载顺序。分叉、汇合和断链均不支持。

Task 卡必填 `title`、`guide`、`tools: [{ref: 工具名}]` 和 `acceptance: [{method: 验收器名}]`，两个列表可显式留空。工具清单就是允许列表；节点可选的 `prompt` 和 `hint` 只进入该节点的 `build_model_context()`，不会改写任务卡或改变允许列表。验收器名不进入模型上下文；未支持的字段会报错。

```python
from evolis.workflow import CapabilityRegistry, load_workflow

# tools 和 acceptance 是调用方分别提供的「已注册名称 → 可调用对象」映射。
definition = load_workflow(profile_root, 'change-review', CapabilityRegistry(tools, acceptance))
node = definition.tasks[0]
context = node.build_model_context()
```

成功时返回按依赖顺序排列的只读定义，保留能力引用名供后续内核使用；失败抛出 `WorkflowLoadError`，并指出错误字段和来源。此接口不扫描或执行 `providers/`，不调用能力，也不创建 Run 或接入 TUI。

## Run 定义快照与离线查询（PR07）

```python
from evolis.run_store import RunStore

store = RunStore(profile_root)
created = store.create('change-review', registry)  # 同 PR06 的 CapabilityRegistry
snapshot = store.read(created['run_id'])
```

创建时保存解析后的定义（依赖、Guide、节点 prompt/hint、工具与验收器的引用名），不保存或执行 provider 代码。根 Task 初始为 `P`，后继为 `C`。现有 Run 的读取和更新只使用创建时的快照，不再读取原模板。

内部接口 `store.commit(run_id, expected_revision=..., task_states=..., decision=...)` 将本次受影响的 Task 状态及一条裁决 JSON 对象一起提交。例如已认领的 A 验收成功时，同一调用传入 `{'A': 'S', 'B': 'P'}`，不能先只提交 `A=S`。同一 Run 的写入跨进程序列化；修订冲突应重读并重新裁决，不能盲重试。此接口不实现认领、授权或 Checkout 规则，也不注册 Hermes 工具。

```text
evolis run show <run_id> --profile-root <Profile 路径>
```

命令仅输出已提交的 JSON，不启动 Hermes 或写入 Profile。唯一权威文件为 `<Profile>/evolis/runs/<run_id>/run.json`；同目录临时文件先刷盘，再原子替换。进程中断留下的临时文件不会被读取。本协议面向同机本地文件系统上的写入失败和进程中断，不承诺断电或网络文件系统上的持久性。

## 主 Session 绑定 Run（PR08）

在专用 `evolis` Profile 的 Hermes 会话中，`evolis_list(instance="workflow")` 列出模板；`evolis_run(workflow_name="…")` 创建并绑定 Run，返回 Run ID 及当前 Task 的状态、Guide 和下一步。`evolis_list(instance="workflow_run")` 只显示当前主 Session 控制的 Run。每个主 Session 同时最多控制一个 Run。

授权依据是宿主分发的 Session ID 与本轮宿主身份一致，而不是 `session_key`。后者只取自宿主本轮的路由上下文，用于后续定向投递；三项工具都不接受模型提供的身份或路由字段。子 Agent 不具备 Run 管理权限。工具入口权限不是操作系统沙箱，不能隔离已获本机 Profile 写权限的程序。

`evolis_run(run_id="…")` 只供同一主控重连仍绑定的 Run；换主控、解绑后接回和压缩后的 Session 迁移留待后续。`evolis_logout()` 拒绝直接解绑仍有 `R` 任务的 Run；正常解绑在同一修订中撤销绑定、执行许可和认领，保留任务进度。授权给子 Agent 和定向投递留待后续。

## Task Checkout（PR09）

专用 Profile 注册 `evolis_checkout(task_name, action, metadata, evidence)`；后两参是可省略的对象，`task_name` 对应当前 Run 的节点 ID。工具不接受 `status`、`run_id`、Session 或认领标识作为参数。主控必须先 `claim`（`P → R`），后续动作只接受该绑定下的有效认领。子 Agent 即使能够访问工具入口也不能提交。

Task 卡可选 `checkout`，分 `attempt`、`success`、`fail` 声明规则。例如：

```yaml
title: Verify report
guide: Submit count and report; if the test fails, submit its JSON report as failure_report.
tools: []
acceptance: []
checkout:
  success:
    metadata: {count: integer}
    evidence: {report: file, link: url}
  fail:
    evidence: {failure_report: file}
    methods: [{method: evolis.nonzero_exit}]
```

- `metadata` 约束必填字段及类型（`string`、`integer`、`boolean`、`object`、`array`）。`evidence` 是具名引用，如 `{"report": {"kind": "file", "ref": "report.txt"}}`。文件须先落盘到 `<Profile>/evolis/evidence/<run_id>/`，用相对路径引用；Checkout 不负责上传。普通 URL 校验格式并保存 HTTP(S) 引用，不发网络请求；若要核查内容，须使用 Task 验收方法。
- `attempt` 通常保留 `R`；待外部信息时，在 `metadata.external_question` 中登记具体问题，满足 Task 的尝试规则后进入 `B`。缺项保留 `R`，不等同于等待或失败。`success` 通过时同一修订持久化当前任务 `S`、已满足依赖的后继 `P`、认领变化及裁决，并返回后继 Guide（不替后继认领）。
- `fail` 必须有 Task 明确指定的失败验收方法；仅有模型声明或一个任意可读文件不够。内置 `evolis.nonzero_exit` 核对 `failure_report` 是包含正整数 `exit_code` 的 JSON 文件。`success` 也调用已有 `acceptance` 列表。方法接收 Metadata 和已验证的 URL／本机 `Path`，返回缺项列表（空列表表示通过）；只读且不应产生副作用。方法运行错误记为 `E`，提交写入失败则不得报已确认。`B/E` 恢复不在本次范围。规则引用及字段约束来自创建 Run 时的冻结定义。

回执超时或不明时，**先读裁决，不自动重送**：调用 `evolis_list(instance="workflow_run", task_name="A")` 读最新已提交回执；已知原调用 ID 时加 `call_id` 精确查找，并用回执中的 `turn_id` 和修订区分调用。也可离线用 `evolis run show` 核对 `decisions`。`R → R` 的 `attempt` 也有独立修订；状态仍是 `R` 或暂未读到回执都不是自动重送的依据。

## Git Run 与受控任务工具（PR10）

在需要仓库的 `workflow/<id>.yaml` 顶层加 `workspace: git`；其他 Workflow 不需要仓库配置。使用支持 `rev-parse --path-format=absolute` 的 Git（2.31+），在 Evolis Profile 的 `.env` 写入以下两项（Windows 建议使用 `/`）：

```dotenv
TEST_REPO_DIR="C:/dev/experiment-repo"
WORKSPACE_ROOT="C:/dev/evolis-worktrees"
```

相对路径以所在 `.env` 的目录为准。若 Profile 的 `.env` 未设置这两项，且宿主由 `evolis start` 启动并继承其环境，则可放在启动目录的 `.env`；连接到已有 TUI 宿主时请用 Profile 配置。两项须在同一个文件内。`TEST_REPO_DIR` 必须是已有提交的可信本地 Git 工作树根目录，`WORKSPACE_ROOT` 必须在该目录之外。

Run 创建时固定仓库路径和当前 `HEAD` 的完整 `base_sha`，并在 `WORKSPACE_ROOT/<run_id>` 创建 detached Git worktree。创建、查看或重连返回该 Run 固定的 `workspace`；修改 `.env` 或移动源仓库的 `HEAD` 只影响新 Run。Worktree 的工作文件和索引独立，但 Git 对象与仓库级配置是共享的，不是 OS 沙箱。

可在 Task 卡 `tools` 中声明 `- {ref: evolis_git_status}`。有效认领后调用 `evolis_task_tool(task_name="a", tool_name="evolis_git_status", tool_args={})` 读取该 worktree 的状态。可选 `tool_args.cwd` 仅用于核对，必须指向绑定的 worktree 根，不能覆盖执行目录。每次调用根据当前已提交的 Run 检查主控、执行许可、认领和工具白名单；不转发 Hermes 原生工具。该权限边界只适用于 Evolis 入口，不会约束独立调用的 Hermes 原生工具。完整 Checkout 认领入口属 PR09；写文件、commit、远端推送及双 Task 实验不由 PR10 提供。

### Multica × GitHub 交付示例

见 [multica-github-delivery](examples/multica-github-delivery/README.md)：按同一个 Run 从 Multica 工单和指定 GitHub 基线工作，经 Draft PR 与同 SHA 的独立评审，到人工合并后的远端核验和安全清理。另有 [只读入单示例](examples/multica-intake/README.md)，不执行开发或外部写入。

### 委派与等待（PR19）

Task 卡须显式声明 `- {ref: evolis_await_tool}`。主 Session 认领后，调用
`evolis_await_tool(task_name="a", operation_id="review-1", goal="检查给定材料并返回摘要")`。
在同一个 Run 中为每次新委派使用不同的 `operation_id`；超时或结果未知时，用原 ID、不带 `goal` 查询，**不要更换 ID 重派**。
操作先持久化并占用该任务的等待位 `Q`，再调 Hermes 的生命周期 API；能立即核对到结果时会在同一次工具调用中返回。
重启后宿主无法识别已保存的 handle 时返回 `unknown` 并保留 `Q`。宿主 handle 不进入模型回执。
只有当前操作的匹配终态才会恢复 `R`，包括子任务失败的终态；子 Agent 结束不解除后继依赖，主控仍须提交证据并完成 Checkout。
调用方不能指定子 Agent 的工具、工作目录或模型；本工具只向宿主请求 `evolis` 工具集，
Evolis 的工具入口不授权子 Agent 操作 Run 或 Checkout。这不替代宿主对其原生工具及委派配置的限制。

## System Guide 与 Task Guide（PR12）

Evolis 插件把固定协议注册为 Hermes System Guide。`pre_llm_call` 只给已绑定且有执行许可的主会话注入指导，每个新 Turn 读取已提交 Run，不重新读取模板。指导带 Run 修订、当前任务、`guide_version` 与 `task_tools`；任务卡 Guide 和节点 `prompt` 构成稳定内容，节点 `hint` 则单独显示，只适用于当前可认领或已有效认领的任务。`guide_version` 标识任务指导内容，不随普通裁决修订变化。

Checkout 成功后的 `current` 直接携带已解锁接续任务的 Guide 和 `next_call`。例如 A 的成功回执指示 `evolis_checkout(task_name="B", action="claim")`，无需新用户输入；成功不会替 B 认领。旧任务指令可能仍在历史消息中，但不能授权新的旧任务调用；受控工具入口仍核对当前 Run 的执行许可、认领及白名单。

### 压缩后恢复（PR13 / POLA-23）

`post_compaction` 标记受影响的已绑定主会话。下一次相关 Turn 的 `llm_request` 从已提交 Run 重读当前 Guide，在提供商请求的 system 字段补齐固定协议与当前 Task 指导，并在中间件 trace 记录 `guide_version`（不记录请求正文）。恢复只改出站副本；后续请求仍重新检查，避免同一 Turn 的重试或工具后续请求再次丢失指导。

恢复待定、读取失败或请求格式不支持时，Evolis 暂停 Run 创建／重连、Checkout 和受控任务工具，保留只读查询及既有的安全 Logout；不会阻止 Hermes 继续发送请求或调用其原生工具。主机若在压缩时更换 Session ID，不自动迁移 Evolis 主控权限。该恢复状态属于当前插件进程，不是跨进程恢复协议。

A02 实机验收：在 Windows Ink TUI、Hermes `647db4dd` 上，用无凭据的测试工作流完成 A 并在 B 的 Turn 中实际触发原生压缩。比对紧随压缩之后、同一 Turn 的第一个主模型请求：固定 System Guide 全文及 B 的 `guide` / `guide_version` 应与代码和已提交 Run 一致；旧 A 工具应被拒，而 B 可继续核验 A 的已提交结果。只保留关联标识、脱敏的固定／测试指导片段及其比对结果，不保存认证头或无关对话。中间件 trace、Hook 日志和单元测试不能单独证明提供商收到指导。

## 正常收尾后的跨 Turn 续行（PR14）

`post_llm_call` 根据已提交的任务状态和事实发起续行，不用模型的最终回复推断完成情况。正常结束一轮时，当前 Task 仍为 `R`，即使没有 Hint 或可补交的验收材料，也会在原 Session、原认领下提示继续。不能继续时调用 `evolis_checkout(task_name, action="blocked", metadata={"reason": "具体阻塞原因"})`。只有 Checkout 提交成功才是 `R → B`；投递、消费或暂停都不能代替 Checkout。相同缺项没有已确认的新进展时只自动提醒一次。真实 Await 的 `Q` 只在原操作的匹配结果到达后回到 `R`，再由原操作唤醒，不走普通提醒。终态、未绑定及撤权时不续行。

需要先保留 Evidence 的 Task，可调用 `evolis_record_evidence(task_name, metadata, evidence)`。它验证并保存当前认领下的候选成功材料，但不执行验收器、不改变任务状态。已通过并保留 `R` 的 Checkout `attempt`，若提交的 Evidence 与元数据满足 `success` 的字段要求，也可用于补交，不需要另设下一步提示。文件 Evidence 在提交时记录内容摘要：原路径更新内容、且新证据已提交后，才算新进展；不会探测未提交的文件变化或访问 URL。`evolis_checkout` 仍会重新核查材料并执行验收。宿主接收投递、目标 Turn 消费和 Checkout 裁决分开留痕。补交 A 后只解锁 B（`P`）；本次补交 Turn 不自动接着认领 B。续行提示不是新的执行许可。复测步骤见 [只读双 Task 示例](examples/read-only-continuation/README.md)。

## Run 停止与恢复许可（PR17）

```text
evolis run stop <run_id> --profile evolis --json
evolis run resume <run_id> --profile evolis --json
evolis run unblock <run_id> <task_name> --profile evolis --expected-revision <revision> --json
```

`unblock` 保留为本地故障维护入口，只解除指定修订上的 reason-only Blocked Checkout，不回答 Clarify、不解除 Await，也不启动新一轮。日常恢复在原会话完成，不需要用户运行这条命令。

`stop` 先原子撤销执行许可并记录决定，不修改 Task 状态、认领或已确认的 Evidence。重启和同一主 Session 重连不恢复许可；已排队的旧续行不会因 `resume` 重新有效。停止时已通过准入的工具可能仍在结束，迟到回执按原调用留档，不能作为新的验收依据。

`resume` 仅恢复原绑定的执行许可，不启动 Turn、不解锁 `Q/B/E`，也不接管其他 Session。CLI 无法确认主 Session 是否在线（`session_connection: unverified`）；若已离线，需回到原主 Session 重连。离线 CLI 不发送 `session.interrupt`，`host_interrupt: unknown` 与撤权成功分开记录；需要立即中断宿主活动时，在原 TUI 使用宿主中断。可用 `evolis events <run_id> --profile-root <Profile> --json` 或 Dashboard 查看停止、恢复与宿主结果。

## POLA-30：主 Session 重连与显式接管

- 原主 Session 在同一 Profile 调用 `evolis_run(run_id="…")` 重连，读取最后已提交的 Guide、Task 和已有认领。不重新认领，不重跑操作；已停止的 Run 不提供执行 Guide。
- 换主 Session 时，在本地操作员终端先用 `evolis run show <run_id> --profile-root <Profile> --json` 核对当前主控与 `revision`，再显式指定新主 Session ID：

  ```text
  evolis run takeover <run_id> --profile-root <Profile> --session-id <new_main_session_id> --expected-revision <revision> --json
  ```

  新主 Session 须在同一 Profile 调用 `evolis_run(run_id="…")`，由 Hermes 核验当前 Session 并提供真实投递路由。接管 CLI 只授权指定 Session，不验证在线、不停止旧 Hermes 进程、不触发续行。原绑定、旧认领及委派授权在同一修订中撤销，运行中 Task 换发认领，Task 状态和已提交的记录保留。已停止的 Run、过期修订、已绑定另一 Run 的目标均拒绝；`Q/B/E` 不会因接管解锁。接管不暴露为模型工具。本机 Profile 的文件权限和操作员终端是信任边界。
- 已获准执行的操作可能在失联或接管后才结束。以 `evolis_list(instance="workflow_run", operation_id="…")` 按原操作 ID 对账（Task 工具使用原 `call_id`）。已落盘的回执仍可读取，不会修改 Task；只有 handle、缺少结果或找不到操作时返回 `unknown`，不能当成失败或自动重试。Await 委派的 handle 不随接管转移，任务保持 `Q`；新主控可用原 operation ID 只读对账，未知时不会重派。宿主 transport 重连不属于 Evolis 的接管功能。

## POLA-20：从真实主会话运行 GitHub A → B 实验

1. 用 HTTPS 克隆已存在的 `https://github.com/HuAzurestar/test-repo.git` 到专用本地目录，检出远端 `HEAD`，配置已有 GitHub 登录及 Git 提交身份。实验只创建 `evolis/pola-20/<run_id>`，不更新任何现有分支，不写 Evolis 主干。请勿把私有工作提交作为实验起点。
2. 安装此版本并在专用测试 Profile 中配置 `TEST_REPO_DIR` 与 `WORKSPACE_ROOT`（见上节）。将 `examples/github-experiment/` 内的 `workflow/` 和 `task/` 复制进该 Profile，保留两个子目录；不要覆盖同名自定义文件。启动该 Profile 的 Hermes TUI。
3. 第一轮请主 Agent 调用 `evolis_run(workflow_name="github-experiment")`，按 Guide 显式认领 A、调用 `evolis_experiment_publish`、提交 A 的 Checkout，并在 B 为 `P` 时停下。A 只写一个带 Run ID 的固定文本文件；推送失败、无法核对远端或 SHA 不符时，不能提交成功。工具回执不明时先查看远端和落盘裁决，不盲目重试。
4. 同一个主会话中，下一轮显式认领 B，再调用 `evolis_experiment_read` 并提交 B 的 Checkout。B 从新的临时 Git 对象库读取远端分支、完整 SHA 和精确文件内容，不读 A 工作树或相信 A 的摘要；没有当前认领的成功工具回执，不能用手填结果通过。
5. 记录实验分支、SHA、工作树和两次成功回执的 `run_id`/`revision`/`call_id`。用 `evolis_list(instance="workflow_run", task_name="A")` 或对应的 B 读取持久化回执；也可用 `evolis run show <run_id>` 独立回读。A 的裁决应同时显示 `A=S, B=P`，然后才有显式 B 认领 `P → R` 与 B 的成功 `R → S`。

## 离线查询（PR15）

默认由 `hermes --profile evolis config path` 定位专用 Profile，无需启动 TUI、Gateway 或 Dashboard。用 `--profile <名称>` 指定其他 Hermes Profile；查看备份或没有 Hermes 命令时，用 `--profile-root <目录>` 直接指定数据目录。后一种方式不调用 Hermes，也兼容通过源码入口 `python evolis.py` 查询。`run stop`、`run resume` 和 `run takeover` 会改 Run 状态，必须明确传入 `--profile` 或 `--profile-root`。

```text
evolis workflow list
evolis workflow show <workflow_id>
evolis run list
evolis run show <run_id> --json
evolis task show <run_id> <task_name>
evolis events <run_id> --task <task_name>
```

- `--json` 输出一个带 `schema`（`evolis.query.*/v1`）的 JSON 对象。CLI 和 Web 可复用 `evolis.query.Queries(profile_root)` 的同名查询方法。旧版不带 `--json` 的 `run show` 保留原始快照输出，其余命令默认缩进显示。
- 查到已裁决失败的 Run／Task（`F`）仍返回 `0`；查询目标不存在返回 `3`，读取失败或数据损坏返回 `1`，参数解析错误返回 `2`。旧版 `run show` 不带 `--json` 时缺失仍返回 `1`。列表为空返回 `0`；未有裁决或提交时相应字段为 `null`。
- `workflow show` 检查当前 YAML 的结构及任务依赖，但不加载或核验已注册工具/验收器；执行入口仍严格检查注册情况。Run/Task 则使用冻结定义与已提交修订；不重读模板，不打开或重新验证 Evidence 指向的文件／URL。Task 的 Metadata 和 Evidence 对应 `submission_revision`，此前提交可从 `decisions` 查到。
- Task 摘要显示当前状态和最近一次被接受的 Checkout；独立追加的 Evidence 在 `recorded_evidence` 中另报修订和引用，不代替提交或裁决。`events` 单列已经提交的受控工具开始与结束：`source: evolis`，带原 Call ID、工具名和已知结果状态，不带参数、结果正文或错误正文。它既不是宿主 Hook，也不是任务验收。
- `events` 按 Run 汇总绑定、Checkout 等业务事实及确认绑定的主 Session 原生 Hook。Hook 不依赖 Dashboard，本地原子写入，和业务裁决分开；不保存提示词、工具参数或结果正文。可用 `--task` 精确筛选；无法确认所属 Task 的事件只在 Run 时间线显示。旧 Run 不会补造历史绑定或 Hook；没有历史时间戳的裁决 `observed_at` 为 `null`。在线查询时事件仅包含读取时可见、且不晚于所选修订的已发布观察；没有记录不表示宿主没有执行过。查询不会写快照、绑定、认领或唤醒。

## 查看离线 Dashboard（PR16）

```text
evolis dashboard
```

打开打印的本机 URL。一个 Dashboard 可以浏览同一 Hermes 数据根下的全部 Profile。用左上角下拉切换，包括未被 Evolis 管理的 Profile；没配置 Evolis 的 Profile 显示空状态。选择保留在详情 URL 中，不改变 Hermes 的活跃 Profile。旧 `dashboard --profile` 仅兼容解析并打印提示，不更改范围或预选。要离线读取备份或手工准备的数据目录，用 `--profile-root <目录>`（只读，不要求归属标记）。点入 Run 后可查看各 Task 的状态、Git 基线 SHA、Checkout 和事件时间线；Task 详情显示提交的 Metadata、Evidence 和裁决。文件引用仅提供已登记的 UTF-8 文本预览；URL 引用由浏览器打开，服务端不代取。查询和刷新不绑定、认领或续行。投递接受、消费、Checkout 分开显示，无记录即未知，不从 Hook 或另一个阶段推断。`/requests` 保留原有 Hook 请求查看器；不打开 Profile 的诊断模式改用 `evolis dashboard --hooks-only`。

Runs 按快照中记录的创建时间（UTC）从新到旧排列。旧记录若没有创建时间，会标记为未知、排在最后，不回写数据；可用 Workflow 名称、完整 Run ID 和状态筛选。Run／Task 时间线默认每页 25 条，保留原事件顺序，可按来源、事件类型或在 Run 页按 Task 筛选，跳到最新一页，再展开查看原始字段。带 Profile 的 `/requests` 提供返回 Runs 的链接；独立 Dummy 模式不显示该入口。

每次 Run 或 Task 详情响应从同一已提交修订生成；更新发生时可刷新查看新修订。文件预览在 64 KiB 内显示完整的 UTF-8 字符并标注截断，不会显示跨出上限的字符。

投递观察与 Hook 使用同一 Run 事件目录。宿主需独立落盘 `delivery_accepted` 或 `delivery_consumed`（`source: hermes`、`revision`、`observed_at`、`binding_id`、`delivery_id`，消费另需实际 `turn_id`；可含 `task_name`）。CLI 和 Web 只显示这些已落盘事实。收尾续行的正式记录生产方属 PR14；本 PR 不新增发送或唤醒动作。

## 自测

`evolis dashboard --port 0` 默认打开只读控制台。旧 `/platform-preview` 链接仍有效。主栏目是「运行」和「工作流」；「工作流 → 任务卡」也显示未被流程引用的卡片。步骤的 Prompt / Hint 单独展开，卡片详情显示 Guide、声明的工具与验收规则，但不验证宿主能力。显式 `--profile-root` 是独立离线模式；该模式可加 `--platform-preview` 预览栏目。不新增网页启动、编辑、发布或远端访问。

点左上角 Evolis 标志下方的 Profile 名称，在下拉菜单切换当前浏览的数据范围；不修改 Hermes 默认 Profile、配置或会话。没有独立的 Profiles 栏目。以命名方式启动时，预览列出同一个 `profiles/` 下的其他 Evolis 管理 Profile；用 `--profile-root` 启动时只打开指定目录，可重复添加 `--preview-profile-root <目录>` 来显式提供其他选项。各目录名称必须唯一；切换后的 URL 保留 Profile，方便刷新或打开详情。Hook 请求查看器仍是服务级诊断，不跟随切换。

安装后运行 `python -m unittest discover -s tests -v`（在 Evolis venv 内）。测试覆盖启动参数、配置优先级、Dummy Dashboard 的 HTTP 行为、Workflow v1 和 Run 存储。Run 测试使用临时 Profile，覆盖部分写入故障、原子发布边界、写进程退出及跨进程修订冲突。实际 TUI 启动需在终端中按上面的步骤验证。

### 原生 Clarify

当前 Task 已认领且需要人工输入时，主会话直接调用 Hermes 的 `clarify`。Evolis 收到原生表单的发起通知后、展示前登记本次请求和必答题，Task 才进入 `B`；宿主在表单发起前拦截调用时，不改变 Task 状态。直接发起的表单中所有题均为必答；若 Task 已通过 Checkout `attempt` 声明 `metadata.external_question`，表单必须包含且仅包含一次该原文题目，只有该题必答。

表单结束通知不会恢复任务。只有同一会话、同一调用的已提交结果包含匹配且非空的必答答案，Task 才回到 `R`，并保留原 claim；取消、超时、缺答和无关问题都保持 `B`。如需重试，应重新提交相同题目、顺序、选项和选择模式。普通对话消息不会解锁；Evolis Run 快照不保存原生表单的答复正文。

同一个原会话重新请求继续时，Task Guide 以 `next: clarify_blocker` 提供原生表单入口。恢复方法与产生 `B` 的来源配对：

| `B` 来源 | 原会话恢复 |
| --- | --- |
| 原生 `clarify` 被取消、超时或缺答 | 复用同一题目、选项、顺序和模式。新 Run 记录原表单题目和选项供原会话重开，Dashboard 不展示这些内容；旧记录只有摘要时，从原会话历史取原表单。 |
| Checkout `attempt` 的 `external_question` | 按记录的原文调用 `clarify` 并取得匹配的必答项。 |
| Checkout `blocked` 的 `reason` | 使用由当前 Run、Task、认领和阻塞记录生成的原生确认表单；只有明确选择恢复且提交成功，才记 `B → R`。拒绝、超时、普通聊天和无关表单不解除。送审 Task 的确认绑定原工单、PR 和完整 head，不授予合并或关单。 |

`B → R` 不重领 Task，不自动审批外部写操作，不消除工具的配置/权限门禁；继续执行前核对已写入的原回执。`Q` 始终只由匹配的原 Await 结果释放。

### 实验性 TUI 控制入口（POLA-33）

在运行 TUI 的同一台主机、同一登录环境中，用 Hermes 的 Python 运行已安装的 Evolis 模块（源码树可先将 `src` 加入当前 shell 的 `PYTHONPATH`）：

```text
python -m evolis.tui_control --profile-root <profile-root> --tui-session <runtime-session-id> steer <run-id> --text "下一步先核对结果"
python -m evolis.tui_control --profile-root <profile-root> --tui-session <runtime-session-id> stop <run-id>
```

参数是 Hermes 的实时 RPC 会话 ID（不是 Run ID 或数据库 Session ID）。入口只连接该 Profile 的现有宿主，不启动新宿主；在发送控制前核对会话身份与 Run 绑定，并向 Hermes 传递当前执行代，避免迟到请求影响下一轮。`stop` 先在 Evolis 持久化撤权，再尝试发中断，重复停止不会重发中断。原有 `run stop` 仍可离线撤权。

用 `evolis events --profile-root <profile-root> <run-id> --json` 查操作请求与宿主回执。`queued` 仅表示宿主接受，不能当成模型已消费；`interrupt_acknowledged` 仅表示宿主对所选执行代的回执，不能当成在途工具已结束。当前入口保留这两项未观察到的结果为 `unknown`，不得据此判定 Windows 双 TUI 实机验收通过。
