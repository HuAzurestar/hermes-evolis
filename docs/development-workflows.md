# 内置开发 Workflow

两条 Workflow 随 wheel 分发，按需选装。先用临时 Profile 验证，勿改生产 Profile。

```sh
evolis install --profile qa-workflows --preview-asset generic-pr-development
evolis install --profile qa-workflows --add-asset generic-pr-development
evolis install --profile qa-workflows --add-asset evolis-development
```

- `generic-pr-development`：普通 GitHub 仓库的 `main → work-* → PR → 指定 reviewer → main`。
- `evolis-development`：从已同步的 `develop` 开发、自测、独立定向实测，经过指定 reviewer 后，由获准发布者 Squash 到为本次分配的热测 `release-*`。后续固定 tag 与晋级仍按[发布规范](release-governance.md)，不由本 Workflow 执行。

两者复用 `verify-change`。开发 Checkout 先冻结完整 `head_sha`，自测 JSON 记录实际 `command`、整数 `exit_code` 和同一个 `head_sha`。Workflow 创建前在对应 Profile 的 `.env` 配置 `TEST_REPO_DIR`（原 Git clone）及位于其外的 `WORKSPACE_ROOT`。在 Run 的隔离 worktree 创建分支、开发和验证，不在原工作区提交。只在已经获准时推送、创建 PR 或转 Ready；在 PR 有效、审核人通过、相应平台门禁满足后，由有权负责人合并。工具只读核验，不授予写权限。目标基线或候选变化后应重新准备与验收，不沿用旧结果。

## 评审配置

由操作者在 Profile 的 `evolis/<workflow-id>.json` 写入。通用版只需 `repository`（GitHub 的 `OWNER/REPO`）和 `reviewer`（独立 GitHub 用户名）；专用版需要额外指定 `release_branch`（`release-yyyymmddhhmmss-<sha3>`）。该目标由发布者从登记的 `develop` 基线准备。文件不存放凭据，使用现有授权的 `gh` 和 Git 登录。

评审核对同仓 PR、远端基线及 head，要求指定用户对精确提交的最近一条决定性审核为 `APPROVED`；作者自审、被撤销的审核或旧 SHA 不算通过。落地核对阶段独立取回目标提交，要求实际树等同已审树、父提交符合约定；Evolis 只认单父 Squash。此回读不代替 CI 或 owner 对发布合并的授权。

## Multica 角色约定

配置文件为 Profile 下的 `evolis/multica-roles.json`：唯一 `multica_workspace_id`，以及 `roles` 对象，每个角色含 `agent_id`（UUID），可加 `platform`（`windows`、`macos` 或 `linux`）。例如将 `qa-windows`、`qa-macos` 分别绑定到相同工作区的两个现有 Agent。平台字段是选派信息，不是节点身份或可达性证明。

任意 Workflow 的 Task 可在 `tools` 声明 `{ref: evolis_multica_issue_bind}` 和 `{ref: evolis_multica_role}`，不要求 Git。按现有 `evolis/multica.json` 的信任配置先绑定原问题，再在已认领的 Task 调用 `evolis_multica_role`（参数仅 `role`）。工具只返回已绑定的 workspace、issue、配置角色及 Agent，拒绝跨工作区；不会派发、核验在线状态或代替人工批准。后续论文流程可以复用同一约定给证明、写作、编译分别配置角色。实际协同在经授权的原工单发起，应记录对应请求及真实交付回执；无授权不触发 Agent。

## 独立环境定向实测

先选定实际改动对象和必须覆盖的场景，再在隔离 Profile 启动独立端口并从验收节点检查可达；优先 Windows。只暴露必要的测试入口，不能为了可达性改生产监听。`targeted_test` 是 Run Evidence 下的 JSON 文件：

- `head_sha`：与开发 Checkout 相同的完整提交 SHA。
- `environment`：`host`、`platform`、`profile`、`port`、`isolated_profile: true`、`independent_port: true`、`reachability_evidence`。记录实际机名或脱敏标识、确切 Profile、端口及可回读的可达性日志。
- `cases`：非空数组，每项含 `kind`（`workflow`、`ui`、`cli` 或 `other`）、`scenario`、`verdict`、`evidence`。Workflow 应指向真实 Run 与原始裁决；UI 应有交互结果；CLI 应有实际命令、退出码及输出；其他功能应有对应入口的观察。所有必测项均有通过证据才提交成功。

Checkout 校验候选和证据字段，不主动连接验收机，也不能证明报告中的环境、独立性或场景覆盖；由指定验收者提供可回读原件，负责人核验，不得自填 PASS 代替。未满足时在当前 Task 标记 blocked，保留缺项和恢复条件。
