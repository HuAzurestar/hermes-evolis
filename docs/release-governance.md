# Evolis 分支与版本发布规范

| PR 目标 | 允许的来源 | 唯一合并方式 | PR 中写入的新包版本 |
| --- | --- | --- | --- |
| `release-yyyymmddhhmmss-<sha3>` | 其他分支，包括工作分支 | Squash and merge | `x.y.N.post<UTC 时间戳>+g<sha3>`；`x.y.N` 取自目标分支的 `develop` 基线，后缀与目标分支名一致 |
| `develop` | 仅本仓库 `release-*` | Create a merge commit | `x.y.N`，同系列批次加一，新系列从 `.1` 开始 |
| `main` | 仅本仓库 `release-*` | Create a merge commit | `x.y`，必须比 `main` 当前稳定版更新 |

普通工作从 `develop` 切出；工作分支、`develop` 本身和 fork 的同名分支都不能直接晋级到 `main` / `develop`。不直推、强推、删除受保护分支，不用 rebase merge。GitHub 仍允许发起不符规则的 PR；`release-integration` 将拒绝不符规则的来源和版本，设置为必需检查后才能在平台上禁止合并。

**每个合入这三个目标的 PR 都是一个可安装版本。** 在送测前修改该 PR 的 `pyproject.toml`，不能合完再补版本。CI 读取实际测试合并提交，校验其父提交、目标分支、来源、包版本和已安装 wheel 的版本。版本不变不得通过；`0.1.0` 改成 `0.1` 也不算稳定版升级。合并后必须把固定 tag 落到该 PR 的实际合并提交，再从 GitHub 按 tag 验证 `uv` 安装；开 PR 或 CI 绿灯都不算发布。

**热测沿用分支起点的完整版本，不另开系列。** 从 `0.2.1` 切出就用 `0.2.1.post…`，从 `0.2.2` 切出就用 `0.2.2.post…`，以目标的实际基线提交为准。两段基线 `x.y` 按等价的 `x.y.0` 编号。按 PEP 440，`0.2.2 < 0.2.2.post… < 0.2.3`。若 `develop` 之后晋级到 `0.2.3`，旧 `0.2.2.post…` 不再通过更新入口的实时热测筛选；不改已固定的基线或 tag。

PR 标题和合并提交文案只用于帮助审阅和整理日志，以下格式是撰写提示，不是 CI 或发版门禁。允许使用 GitHub 默认的 Merge / Squash 文案；提交正文为空也不影响发版。

仓库 owner 默认放行晋级和发布。Agent 仅可在 owner 明确指定仓库、分支/渠道、动作、候选完整 SHA 及有效期时操作。审批不能代替 CI；源/目标 SHA 变化或冲突修复后，重跑最新合并结果。合并前核对实时 base/head 和门禁，合并后核对落地 tree 与已测 tree 一致，才运行发布命令。

## 三级晋级与日志

1. **工作分支 → 热测 `release-*`。** 发布者从登记的 `develop` 基线创建 `release-yyyymmddhhmmss-<sha3>`；时间为 UTC，三位取补版本前的工作提交 SHA，完整 SHA 写入 PR。每个热测分支只能合入一次，基线之上只有一条 squash commit。建议用 `类型 EVOLIS-<本 PR 编号> 正文标题`，类型可用 `feat`、`bugfix`、`refactor`、`perf`、`docs`、`test`、`chore`，例如 `bugfix EVOLIS-42 修复 Profile 查找`。热测日志写原工单、改动、基线/锚点/head/测试树/落地 SHA、审批、固定 tag 和安装复测。
2. **`release-*` → `develop`。** 发布者从已验证的热测提交准备一个本仓库 `release-*` 晋级源分支（例如 `release-promote-develop-<时间戳>-<sha3>`），在该候选准备下一预览批次和冲突修复；不回写已经发布的热测分支和 tag。晋级源只作为 PR 的来源，不接收 PR。本次标题概括改动，如 `新功能快速发布`。单次发布日志关联热测 PR/快照、实测与限制、实际 `develop` 合并 SHA、固定批次及 `preview` 复测。
3. **`release-*` → `main`。** 发布者从已审 `develop` 候选准备一个本仓库 `release-*` 晋级源分支（例如 `release-promote-main-<时间戳>-<sha3>`），在该候选写入稳定包版本，**不从 `develop` 直接向 `main` 开 PR**。PR 标题可用 `deploy vx.x`，合并时可保留 GitHub 默认标题。汇总上个稳定 tag 后实际进入 `develop` 的单次日志，去重并写清兼容性、迁移和限制；从实际 `main` 合并提交发固定 tag 和 `latest`，再用该固定 tag 创建题为 `vx.x` 的 GitHub Release。

**晋级冲突不是新开发。** 已验热测遇到目标分支前进或合并冲突时，在 `release-promote-develop-*` / `release-promote-main-*` 上合并实时目标、解决冲突、写入下一合法未占用版本、重跑实际合并树测试，再开 Merge PR。不得仅因冲突或基线落后重开七阶段开发 Run 或重发 `.post` 热测；超出原热测的新功能才另走开发流程。

发布者创建晋级源分支时一次性提供带版本的完整候选，不直接更新已建立的受保护分支。若候选在开 PR 后需改动且源受保护，重新准备新的 `release-*` 晋级源并送审；仅保留一条有效的晋级 PR。热测分支允许更新的是 PR 的源，不是已建立的热测目标。

在 `evolis-release-promote` 中，若晋级 PR 被要求修改且尚未发起合并、也未在平台上合并，可在有效的 `land-promote` claim 中提交带原因的 `revise`，回到同一 Run 的 `verify-promote`。原热测来源与目标不变。提交修正后重测，针对新的完整候选 SHA 取得发布授权，再创建新的 `release-promote-<目标>-<UTC 时间戳>-<sha3>` 源分支和 Draft PR。旧候选不再是 Run 的有效候选；不复用旧测试回执或审批，不改写旧晋级分支、原热测分支或固定 tag。

## 稳定发布后回流 `main` → `develop`

稳定版或紧急修复在 `main` 上的固定 tag 验证通过后，检查该 tag 对应的实际落地提交是否已在 `develop` 的历史中。工作和后续热测分支都从 `develop` 起步；如果不回流，`main` 独有的修复会留在稳定线。**在从 `develop` 切下一轮热测分支前完成回流**；若目标提交已是 `develop` 的祖先，则不重复开 PR。

- 从实际落地的 `main` 提交切本仓库 `release-sync-develop-*`，以该临时分支向 `develop` 开 PR。仍只用 **Merge commit**；不直接开 `main` → `develop` PR，也不直推或用 Squash，以保留稳定提交的祖先关系。
- 以实时 `develop` 预演合并；若两边都已前进，在临时源分支上解决冲突，保留开发线未发布改动与稳定线修复。`pyproject.toml` 按 `develop` 的版本规则选号，不把 `main` 的稳定版本号原样带回。例如 `main` 发布 `0.2`、`develop` 仍为 `0.1.1` 时，可用 `0.2.1` 开始新的预览系列。
- 确认实际合并结果 CI 通过；合并后回读该稳定提交确为 `develop` 的祖先，并验证本次回流 PR 的独立预览固定 tag 和 `uv` 安装。回流不重发稳定版，不改已有 tag 或渠道别名；下一轮从已同步的 `develop` 切分支。

## 从已合并 PR 发布

| 渠道 | 固定 Git tag（无 `v`） | 可移动别名 |
| --- | --- | --- |
| 热测 | `0.2.2.20261128013248.4b1`，对应包版本 `0.2.2.post20261128013248+g4b1` | 无 |
| 预览 | `0.1.1`、`0.1.2` | `preview` |
| 稳定 | `0.1`、`0.2` | `latest` |

旧热测的两段前缀 tag（`x.y.<时间戳>.<sha3>`）仍按其原有的 `x.y.dev…` 包版本识别，不改名、不改指；新热测 PR 必须使用三段基线和 `.post` 后缀。

**固定 tag 自动发布。** 当已包含 `.github/workflows/release-cd.yml` 的目标分支收到正常更新时，`Release CD` 用目标 ref 和实际落地 SHA 查找匹配的已合并 PR，再按发布门禁校验来源、合并结构和包版本。仅创建固定 tag，随后在独立只读作业中从 tag 安装并核对 commit、包版本和 CLI；分支新建、删除、强推、普通直推和工作分支不会生成发布。写权限只用于打 tag，不用于运行安装。`preview`、`latest` 和 GitHub Release 仍按渠道放行，不由此工作流自动更新。

**失败恢复。** 从 Actions 查看具体作业，可在确认仍是同一提交后重跑；同一固定 tag 已指向该提交时只复用并重新验证，不覆盖同名 tag。`Release CD` 不补发工作流落地前已经完成的合并。若需人工补发，或获准推进渠道别名，owner 在完整克隆中用 Python 3.11+（Python 3.10 需 `tomli`）、已登录的 `gh`、有仓库权限的 Git 和 `uv` 执行：

```sh
python scripts/publish_release.py --pr 42          # 只读：核对已合并的 SHA、提交方式、包版本及拟用 tag
python scripts/publish_release.py --pr 42 --apply  # 获准发布后执行；不是开 PR 时运行
```

脚本复核实际合并提交和分支历史，固定 tag 不覆写、不删除；已指向同一提交时只复核并继续，不会重打。先从隔离 `uv` 环境安装固定 tag，回读 `direct_url.json` 的提交和包元数据，跑 `evolis --help`；仅在固定 tag 已验证且落地提交仍是该渠道分支 tip 时，按旧值条件更新并复测 `preview` 或 `latest`，不回退到旧版。固定 tag 冲突停止；已发版本有问题就发新的版本，不移动旧 tag。失败或并发时保留可回读事实并由原发布者恢复，不能把只更新分支标为发布完成。在合并 PR 回填固定 tag、完整 SHA、版本与安装结果。

安装示例（私有仓库需要现有 Git HTTPS 读权限，不把凭据放进 URL）：

```sh
uv tool install 'git+https://github.com/HuAzurestar/hermes-evolis.git@latest'
# 用户可改为 @preview 或已验证的固定 tag，按完整提交安装只用于候选测试。
```

## GitHub 一次性配置

- 在 **Settings → Rules → Rulesets** 导入 `.github/rulesets/main-develop.json`（仅 Merge）和 `.github/rulesets/release.json`（仅 Squash）。两者都要求 PR、非作者审批、会话解决、撤销旧审批、目标基线最新及必需检查 `release-integration`（来源选 GitHub Actions），禁止强推和删除，无默认 bypass。仓库层必须允许 Merge 和 Squash；不能以全局只开一种方式替代这两个 ruleset。审核 workflow、检查脚本和 ruleset 配置的变更，不接受候选放宽自身门禁。
- 可额外限制发布者之外的身份创建 `release-*`，并保护固定 tag 不被更新或删除（排除 `latest` / `preview`）。同仓库 `release-*` 的来源要求由 CI 验证；需在 GitHub 将检查设为必需才能阻止合并。
- 回读所有 active ruleset、匹配分支、允许的合并方式及必需检查。私有仓库套餐不支持时保持私有，不能把规则 JSON 和 CI 绿灯写成服务端已强制。确认允许的 PR 通过，非 `release-*` 来源、错版本与不合规方式不能合并；只在合并和发布均授权后打 tag。
