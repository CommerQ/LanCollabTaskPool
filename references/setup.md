## 初始化前先确认

1. 查看当前工作区、主工作树、已有 `.lan-collab/state/tasks.json` 或旧池 `docs/tasks/tasks.json`、项目类型和测试入口。已初始化的项目先执行 `status --human`，避免重复初始化。
2. 立项只能由用户确认：项目形态（`greenfield`、`docs_only`、`code_brownfield` 或兼容的 `brownfield`）、真实参与者、唯一复核人、真实验证命令。未指定名单时读取个人默认配置；仍未知就询问。代理不能代填这些决定。
3. 初始化会探测仓库类型。Python 项目默认 pytest 和 `cli_qa`，不默认 pnpm 或 Playwright。只有文档的存量项目用 `docs_only`，摸底任务核对应有文档和缺口，不假装扫描代码依赖图。
4. 仓库必须已有初始提交，才能进入研发。没有提交时停下来让用户先提交。初始化只创建 `.lan-collab/state/`、`.lan-collab/archive/` 和 `docs/queue/`，不预建空的日志、截图或 specs 目录。忽略规则包含 `.lan-collab/state/`、`.lan-collab/archive/`、`.lan-collab/baseline/`、`.lan-collab/migrations/`、`.worktrees/`、`__pycache__/` 和 `.pytest_cache/`。工作树默认建在仓库内 `.worktrees/`。
5. 回归命令应在初始化时确认。没配就明确显示“未配置”，不要假装可以宣布通过。缺少外部技能时，执行者直接读项目文档并留下真实证明；不要为了交差去编 fallback 套话。
6. 单工具由用户复核。多人时由用户指定复核人。返回种子任务后，用 `status --human` 向用户报告当前阶段，而不是只丢命令清单。初始化完成后，编排者即可 `add-batch`，执行者即可 `claim-next`，不必等逐项复核。
