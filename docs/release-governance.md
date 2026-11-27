# Evolis 分支与版本发布规范

本规范面向仓库维护者。`main` 是稳定线，`develop` 是日常集成线，`release-*` 是单 PR 热测线。常规晋级：`develop → <work-branch> → release-yyyymmddhhmmss-<sha@3> → develop → main`。治理首次落地使用独立 PR，不作为热测、预览或正式发布。

## 分支与放行

- 普通开发者及默认 Agent 从最新 `origin/develop` 切工作分支（例如 `work-loop-<任务名>`）。不直推、强推或删除 `main`、`develop`、`release-*`；提交只能经批准的 PR 晋级。新 `release-*` 分支由获准的发布者从明确记录的 `develop` SHA 创建，不直接推工作成果进去。
- 仓库 owner 默认负责每次晋级和渠道放行。若要让 Multica Agent 执行，owner 必须在原工单或 PR 留下可回读的授权：Agent 名称和 ID、仓库、目标分支/渠道、允许的动作、候选完整 SHA、有效期。不默认授予任何 Agent 稳定版权限；授权不代替 GitHub 审批或 CI，候选或范围变化后重新确认。
- 每次晋级都在最新目标分支上验证**实际合并结果**：检查 PR 的 `Release CI / release-integration`，记录测试合并提交、两个输入 SHA 和树。更新 base/head 或解决冲突前的绿灯不能沿用；更新工作分支后重跑，合并紧前核对实时 base/head 与已验证输入一致。冲突不能留给发布者现场修改；通过独立工作分支解冲突并评审，之后复测。合并后回读实际提交和树；树与已测结果不同，不推进 tag，先验证并重新放行。

## Commit、PR 与三级日志

统一类型：`feat`（功能）、`bugfix`（修复）、`refactor`（重构）、`perf`（性能）、`docs`（文档）、`test`（测试）、`chore`（配置/杂项）。`EVOLIS-<PR id>` 使用本仓库 GitHub PR 编号，不是 Multica 工单号，也不用内部数据库 ID。

### 一级：`work-branch → release-*`（热测）

1. 发布者锁定创建时的 `develop` 完整 SHA。取命名前的工作提交 SHA（若后续要补包版本，取补前的 SHA）前三位；以 UTC 生成 14 位时间戳。分支格式 `release-yyyymmddhhmmss-<sha@3>`。PR 和日志同时记录完整锚点 SHA、实际 PR head 和最终 squash SHA；三位后缀不是提交身份。分支已存在且不是这次 PR 的原分支时停止，不覆盖或复用。补包版本的提交也放入同一个工作 PR。
2. 一个 `release-*` 只接收**一个合入 PR**，相对记录的 `develop` 起点只保留**一个新 commit**。打开工作分支到该 `release-*` 的 PR，取得编号后在 PR 中填写以下 squash 标题及正文，按 GitHub Squash and merge 合入；不使用 merge commit 或 rebase merge，也不接收补丁 PR。修订未合并的候选时更新同一个工作 PR 并重测；若已合并，另起新快照。

   ```text
   <类型key> EVOLIS-<PR id> <正文标题>

   <正文说明>
   ```

   示例标题：`bugfix EVOLIS-42 修复 Profile 查找`。不要依赖 GitHub 自动生成的标题或正文，合入前人工确认实际填写内容，合入后对照基线核对 `git rev-list --count <基线SHA>..<热测SHA>` 为 `1`，且热测提交唯一父提交是基线 SHA。
3. **热测日志**归档在对应 PR：来源工单、改动和影响范围、基线/锚点/候选/实测树/落地完整 SHA、复测结果、批准人、固定快照 tag 和安装实测。

### 二级：`release-* → develop`（批次）

开晋级 PR，标题概括本批主要内容，例如 `新功能快速发布` 或 `代码修复快速发布`。优先用 merge commit 保留热测提交祖先关系，便于后续周期对账。若 `develop` 已前移且有冲突，不回写已完成的 `release-*`：从该热测 SHA 建独立工作分支，合入最新 `develop` 后解决冲突，按相同门禁复验并用该工作分支承载晋级 PR，在正文登记原热测分支和 SHA；不要留下两条可合并的重复晋级 PR。

每次晋级在对应 PR 归档一份**单次发布日志**：关联热测 PR/快照和完整 SHA、改动与已知限制、测试与冲突处理、实际 `develop` 合并 SHA。涉及 preview 发布时，把批次包版本变化放入该晋级的独立工作分支，保留原热测 SHA 的祖先关系；用该工作分支为 PR head，正文注明来源，热测分支和 tag 不动。发布者从实际 `develop` 落地提交发布固定批次及 `preview`，回填安装证据。

### 三级：`develop → main`（稳定版）

晋级 PR 标题及最终 merge commit 标题均为 `deploy vx.x`（如 `deploy v0.2`）。在 `develop` 上先按同一晋级门禁准备稳定版包版本，再开去 `main` 的晋级 PR。将上一个稳定 tag 到本次候选间**实际进入 `develop`** 的所有单次发布日志去重汇总，正文附 PR 列表、兼容性/迁移及已知限制；不能只抄最后一次热测。合并保持 `develop` 祖先关系，复核并发布 GitHub Release（标题 `v0.2`、tag `0.2`），使用总日志作为发布说明。记录实际 `main` 合并 SHA、固定 tag、`latest` 与安装实测；失败先保留旧 `latest`。

## Git ref、Python 包版本与 `uv`

| 渠道 | 固定 Git tag（示例，无 `v` 前缀） | 可移动 Git tag | 来源 | PEP 440 包版本示例 |
| --- | --- | --- | --- | --- |
| 稳定 | `0.1`、`0.2` | `latest` | 已放行的 `main` 提交 | `0.1`、`0.2` |
| 预览 | `0.1.1`、`0.1.2` | `preview` | 已放行的 `develop` 批次 | `0.1.1`、`0.1.2` |
| 热测 | `0.1.20261127142200.a1b` | 无 | `release-20261127142200-a1b` 的 squash 提交 | `0.1.dev20261127142200+ga1b` |

- 固定 preview 批次按目标 `x.y` 从 `.1` 开始递增；热测用同一 UTC 时间戳和三位后缀组成 tag，不能把带十六进制后缀的 ref 直接填进 Python 包版本。版本放进 `pyproject.toml` 并随候选 PR 验证，热测、preview、stable 各在对应版本提交上打 tag。`0.1.0` 与 `0.1` 按 PEP 440 比较等价，不用它们区分两次构建；也不根据包版本排序推断当前 Git 渠道指向。
- 固定 tag 发布前查询完整 `refs/tags/<tag>`（例如 `git ls-remote --exit-code --refs origin "refs/tags/$tag"`）。返回 `0` 表示已存在，拒绝重名；`2` 才表示没有该 ref，其他错误停止。用明确的完整提交创建固定 tag，只正常推送这一条 ref，不使用强推或删除；并发时被拒即查重停止。回读远端 peeled commit（注解 tag 用 `refs/tags/<tag>^{}`；轻量 tag 直接取 ref SHA）并与批准提交比对。
- 只有 `latest` 和 `preview` 是可移动别名。发布者先记旧值，固定 tag 通过安装后，只推进本次渠道别名；以旧远端 tag 对象作为 compare-and-swap 条件，发现并发更新就停止。然后回读固定 tag 与别名指向同一个已验证提交，再对别名做隔离安装。已发版本有问题就发新固定 tag，不移动旧固定 tag、不把未经验证的提交推进别名，也不创建同名分支。

已发布时可运行 `uv tool install 'git+https://github.com/HuAzurestar/hermes-evolis.git@latest'` 或将 `latest` 替换为 `preview`、固定 tag。私有仓库需现有 Git HTTPS 读权限，不把 token 放进 URL。验收时使用已查到的真实 ref（尚未首发时可以用完整 SHA 验证 Git URL 构建，但不据此宣称渠道已上线）：

```sh
ref='<已核对的 tag 或完整 SHA>'
smoke_dir=$(mktemp -d)
export UV_TOOL_DIR="$smoke_dir/tools" UV_TOOL_BIN_DIR="$smoke_dir/bin" UV_CACHE_DIR="$smoke_dir/cache"
uv tool install "git+https://github.com/HuAzurestar/hermes-evolis.git@$ref" &&
  uv tool list &&
  "$UV_TOOL_BIN_DIR/evolis" --help
```

另从隔离工具环境读取发行包 `METADATA` 的 Version 和 `direct_url.json` 的 `vcs_info.commit_id`，与预期包版本及远端完整 SHA 对照。记录实际命令、退出状态和 CLI 冒烟结果；未安装不可记为通过。

## Owner 一次性配置和验收

1. 从核准的 `main` 提交创建 `develop`，回读两个分支的 SHA；只对新分支做初始化。将本目录的手册、`.github/pull_request_template.md` 和 `.github/workflows/release-ci.yml` 通过治理 Draft PR 送审；确认实际 PR 上 `release-integration` 跑的是测试合并提交，记下 GitHub 显示的检查名和来源（GitHub Actions），不配置一个从未报告过的检查。一并确认仓库允许 Squash 和 Merge commit，不用全仓库只开 Squash 代替分支策略。
2. 在 **Settings → Rules → Rulesets** 创建并激活两条 Branch ruleset：一条 Include `main`、`develop`，PR 合并方式仅允许 Merge；另一条 Include `release-*`，PR 合并方式仅允许 Squash。两条均要求 PR、至少一票有效的非作者审批、撤销过期审批、会话解决、严格的必需检查（Require branches to be up to date：`release-integration`，来源 GitHub Actions）；阻止 force push 与删除。无默认 Agent 或管理员绕过。若 owner 是作者，由另一名有资格的维护者审批，owner 放行仍需留痕；把 PR 审批与发布授权分开记录。GitHub 的合并方式限制不自动校验 squash 标题或「一个热测分支只接收一次」，发布者仍须按一级日志核对这两项。
3. 可在额外的独立 ruleset 限制 `release-*` 的创建、保护固定 tag 不被更新或删除（排除 `latest`/`preview`）；发布身份仅持有需要的创建权限，不给更新固定 tag 的绕过。GitHub 套餐不支持私有仓库保护时保持仓库私有，申请具备该能力的套餐；不能把 PR 约定、CI 或模板写成已开启的服务端保护。
4. 回读 active ruleset 及其匹配模式、合并方式和必需检查；核 `main`、`develop` 的实际规则，并以获准的热测分支检验 `release-*` 的规则匹配。通过正常 PR 演练门禁（未获批准或未跑完检查时不能合并）；只在授权发布后验证固定 tag 与别名。保存规则链接、PR/CI 链接、候选/落地 SHA 和安装记录。不使用正式 refs 做强推或删除试验。
