# 测试环境隔离与晋级诊断

## 编写测试

- 在已 mock 程序查找与子进程的 CLI 夹具中用 `patch.dict(os.environ, fixture_env, clear=True)`，明确注入测试需要的变量；退出后恢复调用方环境。真实子进程测试显式构造环境，按平台保留必要的 `PATH` 等系统设置，并使用临时 `HOME` / `HERMES_HOME`；不要复制实际凭据、生产 Profile 或代理令牌。
- `EVOLIS_SECRET_ALLOW_KEYFILE=1` 会让 `doctor` 正常给出存储安全警告。测试版本漂移时只断言对应的 `WARNING: Evolis CLI`，另用显式开关测试安全警告。`HERMES_TUI_DIR` 应由测试明确提供；无效目录只用于测试拒绝路径。
- 自建回环 Dashboard 的测试不能继承宿主反代设置。`EVOLIS_DASHBOARD_ACTION_ORIGIN` 与 `EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN` 要么成对使用合成值，要么都不设置；一并留意 `EVOLIS_DASHBOARD_OPERATOR_BASE_PATH`。
- 默认环境和有干扰的环境都要覆盖。只改变一个合成变量复现差异，不通过删除生产告警、跳过测试或修改共享 Profile 把结果变绿。

## 排查晋级验证退出 1

1. 记录正式 Run 的调用 ID、候选完整 SHA 和已加载的验证器版本。先用同一 SHA、临时 Profile 和已知解释器做对照，再逐一注入合成选项。隔离对照不替代正式 Verify 回执。
2. `debug: true` 只用于验证，不与发布参数一起传。查看 `checkout`、`run_unittest`、`unittest_finished`；`run_unittest` 表示发起 uv 命令，不保证 unittest 已启动。记录退出码、耗时和实际失败 ID；最后一条进度不一定是失败用例。
3. 日志只保留有限的用例标识、固定错误类别和选项存在性，不输出原始 stderr、环境值、路径覆盖值或凭据。退出非零仍然阻断晋级。

POLA-145 对照：同一旧候选清理环境后 717 项运行（709 通过、8 跳过）；单独注入 keyfile 开关可复现两条版本漂移测试失败，注入无效 TUI 目录也可使命名 Profile 和漂移测试失败。
