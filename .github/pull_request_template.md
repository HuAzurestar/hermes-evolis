## 范围

- 关联工单：
- 目标与改动：
- 触及模块／层（L1–L5，没有则注明）：
- 修改公开契约（API、Port、配置、存储或 RPC）？如有，链接契约文档及兼容性测试。
- 晋级类型：工作 → 热测 release（Squash） / release → develop（Merge） / release → main（Merge）
- 目标包版本（已随本 PR 写入 `pyproject.toml`）：

## 验证与放行

- [ ] `release-integration` 通过；若 base/head 变化或解过冲突，已重跑更新后的合并结果。
- 合并结果（base SHA / head SHA / tree 或测试合并 SHA / CI 链接）：
- 额外复测、结果与证据：
- Owner 放行记录（或已核对的 Multica Agent 授权；不能代替 GitHub 审批和检查）：

## 发布记录（按本次晋级填写，非发布写明不适用）

标题与提交说明仅供撰写参考，可保留 GitHub 默认文案，不影响合并检查或发版。

- **work → release**：基线 SHA、命名前的完整工作 SHA、热测日志；标题可参考 `类型 EVOLIS-PR号 正文标题`。
- **release → develop**：批次标题、来源 PR / 热测日志、单次发布日志、冲突处理与复测。
- **release → main**：标题可参考 `deploy vx.x`；附本周期单次日志清单和汇总 Release 日志。
- **安装校验**：拟用 ref、预期/实测包版本；合并后由发布者补记实际合并 SHA、tag 对应的完整 SHA 与 `uv` 复测证据。

维护手册：[Evolis 分支与版本发布规范](https://github.com/HuAzurestar/hermes-evolis/blob/main/docs/release-governance.md)
