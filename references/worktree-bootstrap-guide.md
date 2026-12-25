# 独立工作树、证据与合入

在主工作树检出集成分支，完成初始提交。主仓库任务状态只由 CLI 或 MCP 维护。下文 `$pool` 是技能安装目录内 `scripts/task_pool.py` 的绝对路径。

## 领取和执行

```powershell
python $pool claim DEV-001 --actor Cursor
```

在主库执行返回的 `worktree_command`。命令末尾的提交就是本次基线。第一次领取默认创建仓库内 `.worktrees/DEV-001` 和 `feat/DEV-001`。重新领取时按返回的 `.r2` 等后缀创建新工作树，后续操作附上本次 `--lease-id`。如果同名分支已经存在，先核对现有工作和基线，保留未合入的修改。不要强制重置。

在新工作树内按项目类型准备依赖。Python 项目不要默认执行 pnpm。依据预设完成开发、测试。缺少目录时再创建 `.lan-collab/evidence/`。检查忽略规则，确保需要的证据跟踪入库。`__pycache__` 和 `.pytest_cache` 应被忽略。只暂存本任务相关内容。

```powershell
Set-Location .worktrees/DEV-001
git status --short
git add -- src/order.py tests/test_order.py .lan-collab/evidence/DEV-001.json
git commit -m "DEV-001 返回订单编号并记录验证结果"
python $pool submit DEV-001 --actor Cursor --evidence .lan-collab/evidence/DEV-001.json
```

从主库提交时可加 `--worktree .worktrees/DEV-001`。引擎不会借用主库中的同名证据。测试命令不要重写已提交的证据。

## 审查和归档

独立复核人在主库核对 `submitted_commit` 与实际分支、证据及验证结果。合入需要复核人权限和用户授权。在获得合并授权后执行以下步骤，替换尖括号占位符。任何一步失败都应停止。工具不会自动执行合并、推送或清理。合入失败时保留 `in_review`，向用户报告冲突文件，不改写已审提交。

```powershell
git show <submitted_commit>
git merge --no-ff <submitted_commit>
python $pool done DEV-001 --actor Codex --notes "核对订单接口、测试与合入版本，通过"
```

使用保留原提交的合并方式。Squash、rebase 改写提交后无法通过祖先检查。确认工作树无新修改且分支已合并后，可用 `git worktree remove .worktrees/DEV-001` 和 `git branch -d feat/DEV-001` 清理。
