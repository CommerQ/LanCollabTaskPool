# 独立工作树、证据与合入

在主工作树检出集成分支，完成初始提交。主仓库任务状态只由 CLI 或 MCP 维护。下文 `$pool` 是技能安装目录内 `scripts/task_pool.py` 的绝对路径。

## 领取和执行

```powershell
python $pool claim DEV-001 --actor Cursor
```

检查领取结果中的 `base_commit`、冲突和技能要求。在主库执行返回的 `worktree_command`，它以领取时的提交为起点，第一次领取默认创建 `../wt-DEV-001` 和 `feat/DEV-001`。重新领取时按返回的 `.r2` 等后缀创建新工作树，后续操作附上本次 `--lease-id`。如果同名分支已经存在，先核对现有工作和基线，保留未合入的修改。不要强制重置。

在新工作树内按需准备本地环境文件和依赖。环境文件不随任务提交。依据预设完成开发、测试、日志与截图，缺少目录时创建 `docs/tasks/evidence/`。检查忽略规则，确保需要的证据跟踪入库。只暂存本任务相关内容。

```powershell
Set-Location ../wt-DEV-001
git status --short
git add -- src/order.py tests/test_order.py docs/tasks/evidence/DEV-001.json docs/tasks/evidence/logs/DEV-001-pytest.log
git commit -m "DEV-001 返回订单编号并记录验证结果"
python $pool submit DEV-001 --actor Cursor --evidence docs/tasks/evidence/DEV-001.json
```

从主库提交时可加 `--worktree ../wt-DEV-001`。引擎不会借用主库中的同名证据。测试命令不要重写已提交的证据，运行时临时产物应置于忽略目录。

## 审查和归档

独立复核人在主库核对 `submitted_commit` 与实际分支、证据及验证结果。在获得合并授权后执行以下步骤，替换尖括号占位符。任何一步失败都应停止。工具不会自动执行合并、推送或清理。

```powershell
git show <submitted_commit>
git merge --no-ff <submitted_commit>
python $pool done DEV-001 --actor Codex --notes "核对订单接口、测试与合入版本，通过"
```

使用保留原提交的合并方式。Squash、rebase 改写提交后无法通过祖先检查。合并冲突若改变已审查文件，须重新测试与提交审查。QA 只在开发完成后派生，使用同样的工作树、提交证据、审查及合入流程。确认工作树无新修改且分支已合并后，可用 `git worktree remove ../wt-DEV-001` 和 `git branch -d feat/DEV-001` 清理。
