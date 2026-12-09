# Evolis 安装与运维

初次安装见 [README](../README.md)。本页补充渠道切换、常见故障和 Dashboard 部署。

## CLI 更新与诊断

- `evolis update --channel preview` 切换到最新发布的预览版；`evolis update --channel test --check` 只检查热测版，去掉 `--check` 才执行更新。热测只接受包版本严格高于远端 `develop` 的已发布固定 tag。切换稳定与预览渠道可能安装较旧版本；需要固定版本时，用 `uv tool install --reinstall` 加上包含固定 tag 的 Git 地址。版本规则见[发布治理](release-governance.md)。
- `update` 更新的是由 `uv tool` 管理的 CLI；运行中的进程重开后才会加载新版本。Windows 在当前进程退出后替换 CLI，「已排队」不是成功，结果以命令给出的日志为准。若还有进程占用安装，先退出再更新。Dashboard 的「版本更新」仅在显式勾选时查询热测版，不降级或更改 Hermes Profile；更新后重开 Dashboard。
- Profile 组件单独管理：再次运行 `evolis install` 可补齐缺项，不覆盖冲突文件；先按 `doctor` 的提示核查冲突。`evolis install --inherit-default-model` 只给未选模型的目标填入默认 Profile 的模型和提供商，不复制凭据。Profile 或资产安装后刷新 Dashboard 即可，无需重启服务。
- 找不到 CLI：先用 `uv tool list` 确认安装，再运行 `uv tool update-shell` 并重开终端；私有仓库须先确认 Git 的读取授权。若使用非标准 Hermes 或自建 TUI，可分别用 `HERMES_PYTHON` 与 `HERMES_TUI_DIR` 指明解释器和包含 `dist/entry.js` 的目录。运行时环境变量优先于当前目录的 `.env`；凭据仍由 Hermes Profile 管理。
- Dashboard 端口占用时用 `evolis dashboard --port 0`；查看离线备份可用 `evolis dashboard --profile-root "<备份目录>"`。

`evolis doctor --profile <名称>` 在受管 Profile 上额外检查密钥库加密索引、未撤销且仍有使用额度的 Grant、弃用设置及 `.env` 中已知的明文凭据字段。Grant 检查会与已提交的 Run 快照核对；快照缺失或不可读时会单独提示，不能据此认定授权已残留。诊断只给出修复建议，不显示凭据、Grant ID 或密钥指纹，也不会迁移配置、续发密钥或撤销授权。新增提示不改变安装组件诊断的退出码。

## 网页审批与 HTTPS 反代

从旧轨迹索引升级到 `user_version=3` 时，先停止该 Profile 的服务及其他轨迹写入进程，备份轨迹目录，再安装候选版本。由 `evolis up` 管理的本机服务可从同一版本的源码目录执行 `sh scripts/start-after-trajectory-upgrade.sh --quiesced-and-backed-up "$PROFILE"`。脚本先运行 `evolis trajectory compact --profile "$PROFILE"`，成功才启动服务；它不负责停止服务或备份。自定义服务管理器也必须在重启服务和恢复 Dashboard 流量前完成相同的 `compact` 命令。失败则保持维护窗口并检查日志，不要让 Dashboard 请求承担迁移。见[轨迹维护](trajectory.md)。

待确认的 Run 会显示「待确认」或「待审批」。开通网页操作时，应由可信的 HTTPS 反代先认证拥有审批权限的操作员，删除所有客户端提供的 `X-Evolis-Operator-Proxy` 请求头，并仅在认证后注入服务端令牌。反代保留浏览器的 `Origin` 和 `Sec-Fetch-*`，将上游 `Host` 设置为 Dashboard 的回环地址。

Dashboard 服务接收 `EVOLIS_DASHBOARD_ACTION_ORIGIN`（仅 HTTPS 源，不含路径）和 `EVOLIS_DASHBOARD_OPERATOR_PROXY_TOKEN`（独立随机令牌）；未配置时不开放网页审批。若以 `/evolis` 挂载，在服务端设置 `EVOLIS_DASHBOARD_OPERATOR_BASE_PATH=/evolis`，由反代在转发前剥离前缀；Dashboard 会为已认证的页面生成带前缀的导航。

不要向浏览器、Agent 进程或日志暴露令牌。能读取 Dashboard 服务凭据或直接写 Run 存储的同权限进程不属于该 HTTP 信任边界。表单和审批约束见[交互内核](interaction-kernel.md)。
