## 执行任务

- 使用 v4 分片任务池。先用 `status --summary` 查看总量，再用 `list --milestone M1 --limit 20` 分页，按 `next_offset` 继续。用 `show <ID>` 查看单项和 `task_doc`，用 `tree <ID>` 核对子任务。无需逐个打开分片。独立说明可补充实施细节，冻结交付物与当前依赖按引擎要求核验。
- 先查看 `docs/tasks/RULES.md`。用 `status --next --actor <本人> --limit 5` 区分可领取与待复核任务，推荐不自动领取。禁止冒用其他成员。测试人和复核人均不得是相关上游研发作者。
- 记录 `claim` 返回的 `lease_id`。本人执行 `submit`、`block`、`release`、`split` 时传 `--lease-id` 或 MCP 的 `lease_id`。重新领取后须使用新租约和新工作树，保留旧工作成果。
- 本人持有的设计或研发任务需要拆分时，参照[拆分示例](../templates/split.example.json)创建至少两个同池子任务。子任务可继续拆分。父任务等待子任务完成后再领取，预留集成改动并按原标准交审。
- `claim` 返回租约、验收条件、技能顺序、冲突和工作树命令。检查冲突后再动工。只使用登记的本人身份。
- 设计任务直接在主库编辑分配的 Markdown，使用 [里程碑模板](../templates/milestones/M1-milestone.template.md) 和 [设计证据](../templates/evidence.design.example.json)。不要手工标为冻结。研发任务须显式依赖对应设计，粒度 S 至多 2 个源码文件，M 至多 5 个。
- DEV、QA 按 [工作树指南](worktree-bootstrap-guide.md) 隔离。根据项目需求准备本地依赖。验证后把代码、证据和附件提交到任务分支，确保工作树干净。发现设计缺陷用 `block` 登记，交架构师和复核人处理。设计版本变化后按 `unblock` 返回的新状态决定是否重新领取。
- 按 `required_skills` 的 plan、analyze、implement、verify 顺序执行，每项在 `skill_runs` 中写入 stage、skill、proof。规划时按需核对 SDK，分析时检查调用链，开发遵循 TDD，UI 检查交互及布局，QA 记录端到端结果、控制台和截图。技能不可用时只采用已配置的同名 fallback，并记录 reason；没有批准的替代办法就阻塞任务。未建立 CodeGraph 索引时不得自行建索引。
- `criteria_checks` 逐条抄录实际验收条件并提供可核查的证明。`skill_artifacts` 满足当前预设所需字段。参考 [研发证据示例](../templates/evidence.template.json)。文件路径相对设计主库或任务工作树。遇到验证失败先修复，禁止跳过。
- 复核人与提交人必须不同。按 `reviewer_skills` 独立核查影响面、技能记录、附件和实际改动。开发和 QA 先合入核验过的提交，再运行 `done`，留下具体复核结论。未获合入授权时保留 `in_review`。对已归档任务执行 `reject` 会重开，设计文档会退回草稿。

## 协作与整体回归

1. 工作前及交接时核查相关负责人与依赖。冲突由引擎全局检查，必要时通过本地脚本筛选 `status` 的 `coordination`，只回传有关条目。把影响上下游的接口或数据变更写进共同设计和验收标准，显式关联 `depends_on`。
2. DEV、QA 在 `files_likely_touched` 声明项目相对文件或目录，包含测试代码。范围重叠或未声明范围时先协调顺序，通过 `triage --files` 修正待领取任务。范围变化时保留改动并释放、重新规划和领取。不得改动其他任务的分支、证据或设计。
3. 合入后在集成分支执行 `status --verify-project`。核对提交、失败命令和影响范围。集成失败需登记修复任务或重开问题任务，注明影响和负责人，修复后重跑。禁止跳过失败项、替换为无关命令或把任务归档数当作项目通过。没有配置回归命令时先与用户确认实际检查项。
