<!-- BEGIN LANCOLLABTASKPOOL RULES -->
## LanCollabTaskPool 协作规范

- 先读 `docs/tasks/RULES.md`，通过技能目录下的 `scripts/task_pool.py` 或 MCP 领取任务。禁止直接编辑任务清单、索引、归档和事务日志。
- 用 `status --summary` 看全局进度，`list --milestone M1` 分页，`show <ID>` 和 `tree <ID>` 读取详情与子任务。用 `status --next --actor <本人>` 查看建议。记录领取返回的 `lease_id`，本人提交、阻塞、释放或拆分时传入当前租约。相关开发者不得测试或复核自己的改动。
- 领取前先看全池 `coordination`，按文件或目录预留写范围并关联上下游依赖。合入后执行 `status --verify-project` 核查跨模块回归，失败要记录影响、负责人和复测结果。
- 设计在主工作树完成。研发和 QA 使用领取结果指定的独立 Git 工作树，执行要求的技能与验证命令，按实际验收条目记录证据。
- 先提交代码、证据和附件，再 `submit`。由另一名有权限的成员复核，研发和 QA 在合入被审查提交后再 `done`。遇到设计问题及时 `block`。
<!-- END LANCOLLABTASKPOOL RULES -->
