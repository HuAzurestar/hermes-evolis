# 测试环境隔离与晋级诊断

## 编写测试

- 在已 mock 程序查找与子进程的 CLI 夹具中用 `patch.dict(os.environ, fixture_env, clear=True)`，明确注入测试需要的变量；退出后恢复调用方环境。真实子进程测试显式构造环境，按平台保留必要的 `PATH` 等系统设置，并使用临时 `HOME` / `HERMES_HOME`；不要复制实际凭据、生产 Profile 或代理令牌。
- `EVOLIS_SECRET_ALLOW_KEYFILE=1` 会让 `doctor` 正常给出存储安全警告。测试版本漂移时只断言对应的 `WARNING: Evolis CLI`，另用显式开关测试安全警告。`HERMES_TUI_DIR` 应由测试明确提供；无效目录只用于测试拒绝路径。
- 自建回环 Dashboard 的测试不能继承宿主反代设置。`EVOLIS_DASHBOARD_ACTION_ORIGIN` 与 `EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN` 要么成对使用合成值，要么都不设置；一并留意 `EVOLIS_DASHBOARD_OPERATOR_BASE_PATH`。
- 默认环境和有干扰的环境都要覆盖。只改变一个合成变量复现差异，不通过删除生产告警、跳过本应在该环境运行的测试或修改共享 Profile 把结果变绿。

## Hermes 原生传输测试

`test_plugin_hermes_transports.py` 使用 Hermes 的真实请求注册表。晋级的 `uv run --no-project --with .` 只安装 Evolis 的依赖；即使 `PYTHONPATH` 让它找到 Hermes 源码，也不代表装了 Hermes 的依赖。新版 Hermes 在首次发送 TUI 请求时才载入依赖 Pydantic 的 RPC 契约。缺少该依赖时，此集成用例明确标记为未覆盖；不要把测试线程提前退出误判为请求超时或密钥取消失败。

验证 TUI 密钥取消时，使用已安装 Hermes 的 Python（包含 Hermes 依赖），在临时 `HOME` / `HERMES_HOME` 下，将 Hermes 源码和待验证的 Evolis wheel 安装目录加入 `PYTHONPATH`，运行 `python -m unittest discover -s tests -p test_plugin_hermes_transports.py -v`。确认 TUI 用例实际运行且通过，而不是跳过；正式晋级验证仍需独立通过。

不要把一个 Python 版本的 Hermes `site-packages` 加到另一个版本的 uv Python：纯 Python 的 `pydantic` 可能可见，但 `pydantic_core` 的二进制扩展无法加载。测试对这类缺失或不兼容依赖给出同样明确的未覆盖说明，其他契约导入错误仍照常失败。

## 排查晋级验证退出 1

1. 记录正式 Run 的调用 ID、候选完整 SHA 和已加载的验证器版本。先用同一 SHA、临时 Profile 和已知解释器做对照，再逐一注入合成选项。隔离对照不替代正式 Verify 回执。
2. `debug: true` 只用于验证，不与发布参数一起传。查看 `checkout`、`run_unittest`、`unittest_finished`；`run_unittest` 表示发起 uv 命令，不保证 unittest 已启动。记录退出码、耗时和实际失败 ID；最后一条进度不一定是失败用例。
3. 日志只保留有限的用例标识、固定错误类别和选项存在性，不输出原始 stderr、环境值、路径覆盖值或凭据。退出非零仍然阻断晋级。

POLA-145 对照：同一旧候选清理环境后 717 项运行（709 通过、8 跳过）；单独注入 keyfile 开关可复现两条版本漂移测试失败，注入无效 TUI 目录也可使命名 Profile 和漂移测试失败。
