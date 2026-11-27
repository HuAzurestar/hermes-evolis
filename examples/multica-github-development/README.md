# Multica → GitHub 开发交付

**Workflow ID：`multica-github-development`**。这是独立于四步 `multica-github-upload` 和原七步 smoke 的交付入口，不改已有 Run 或卡片。

```text
intake → prepare → develop → publish → review → cleanup → close
                                        ↳ 要求修改 → 修复、自测、更新同一 PR → 新 head 重审
```

| Task | 产出与 Checkout 门禁 |
| --- | --- |
| `intake` | 用完整 Multica 工单链接绑定工作区、项目和 UUID，读需求。只分配到配置里的负责人，按所配状态更新并留下开工评论。负责人冲突、工单已完成或授权不匹配则不抢单。 |
| `prepare` | 精确核对 GitHub 仓库和目标分支。`fetch` 已核对的基线 SHA 后在 `$WORKSPACE_ROOT/<run_id>/<repo-name>/` 创建 `work-evolis-<issue-key>-yyyymmddhhmmss`（Run 的 UTC 创建时间），不合并到共享检出。该 Run 目录就是 `<run-workspace>`。 |
| `develop` | 实现、自测、在本分支提交。标准 `self-test.json` 绑定完整 head。没有通过原生 Checkout 就不能发布。 |
| `publish` | 仅创建本 Run 远端工作分支，开同仓库的普通 PR，不直推目标分支。保存并核对关联工单、Run、PR、目标与 head。 |
| `review` | 在 Multica 原单设为评审中，提及配置的 reviewer。评审拒绝时保留原 PR 和原工作树，修复后普通快进，按新 head 再发起评审。只有 GitHub 实际合并、并独立回读到目标分支才通过。 |
| `cleanup` | 只删除本 Run 自己的远端工作分支、本地分支和无额外文件的工作树。分支移动、别的工作树占用、存在未保存或 ignored 文件时停止，保留证据与仓库。 |
| `close` | 除了成功清理的回执，还重查 GitHub 实际合并。将 PR 和 merge SHA 写到原工单后，流转到配置的完成状态并回读。 |

## 首次启用

1. 使用含本候选代码和 `development_delivery.py` 的 Evolis 插件。将本目录 `workflow/*.yaml` 与 `task/*.yaml` 安装到明确指定的测试 Profile 中的同名目录；勿修改原试验卡片或在途 Run。
2. 在该 Profile 的 `.env` 中只设置自己的 `TEST_REPO_DIR`（Git 已检出、配置了准确的 HTTPS `origin`，后续 Run 从这里创建 Git worktree）和 `WORKSPACE_ROOT`（对该 Profile 独占，且不在源检出内）。连接 Multica 时沿用同 Profile 的 `evolis/multica.json`，显式配 CLI Profile、服务器以及允许的工作区/项目/仓库，不复制凭据。启用宿主的 Evolis 同会话投递权限以便完成通知返回。
3. 从 [`development-delivery.example.json`](development-delivery.example.json) 生成 Profile 的 `evolis/development-delivery.json`。逐项填入获准的 `repository`、`base_branch`、`workspace_id`、`issue_id`、`assignee_id`、`reviewer_id`，状态键按工作区映射。示例默认拒绝写入；仅当 reviewer 对该仓库/目标/工单拥有独立评审和合并授权时，将 `allow_reviewer_merge` 显式设为 `true`。评审身份与处理人不得相同。配置一次只指向一个明确工单；运行期间不要改这份文件。本版不从工单正文猜仓库、批准权限或选择 reviewer。
4. 使用该 Profile 启动 Evolis，发一条：`用 multica-github-development 完成工单：<完整 Multica issue URL>`。接单/评审中的普通状态更新使用 `--no-start`；只有原单里的指定评审提及会触发评审 Agent。不要为同一工单启动并行写 Run。

## 给评审 Agent 的协议

一次交接明确原工单、PR、完整 head 与基线。开发会话只修代码并更新 PR，不代评审合并。请 reviewer 在与本次触发匹配的原线程直接回复：

- `CHANGES_REQUESTED <head>`，另起一行列出可执行的修订项。开发会话同分支追加修改和实测证据，原 PR 不变，新 head 必须重新评审。
- `BASE_CHANGED <head>`，另起一行报告观察到的新基线。开发会话独立确认基线前移后，将新基线普通合入自己的分支、复测并为新 head 重新评审。
- `BLOCKED <head>`，另起一行说明权限、审批、分支保护等实际阻塞。不要绕过。若已进入 merge queue，保持跟踪直到有真实结果；排队或 auto-merge 已启用不是合并。
- `MERGED <head> <merge_sha>`，另附 `Evidence: ...`。仅在 GitHub 正常门禁满足、精确 head 仍一致、实时 base 与评审基线一致时允许合并。此版本限定 **双父 merge commit**；仅允许 squash/rebase 或禁止 reviewer 单独合并的仓库不适用。若仓库需要独立的 GitHub 审批身份，Multica Agent ID 不替代 GitHub 审批者。

等待评审使用原请求 `call_id`，同一 head 不重复贴评审；先保存 `Q`，结果回来转 `R` 并唤醒原会话。评审回复或 PR 已合并本身都不会越过 Checkout。基线提前变化须按仓库规则核对并以新候选复验；工具不会放行未经评审的基线或分支。遇到未知远端写入时先查原分支、PR 或线程；不能核实时保持任务未完成，不猜测成功、不自动覆盖分支、不关单。

## 已验证与未验证

`tests/test_development_delivery.py` 使用实际 Evolis 注册和 Checkout、真实本地 Git 工作树/远端/合并对象，以及显式模拟的 GitHub 与 Multica 接口。它不代表真实仓库的权限、Checks、Windows 宿主或真实评审 Agent 已验收。首次实机应选单独测试工单、隔离目标分支和已准入的 reviewer，不能拿旧 TEST-4/5/6 或生产 `main` 当默认目标。
