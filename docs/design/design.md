# LanCollabTaskPool 设计与数据契约 · v5（存储格式 v4）

## 1. 运行边界

同一台机器、同一个普通 Git 仓库的主工作树和关联工作树共享一个文件锁。CLI 与本地 stdio MCP 调用同一 `TaskPoolEngine`，状态直接写入主工作树。远程克隆各自拥有一份文件，不能靠本地文件锁实现跨机器调度。项目小到不需要分工时可以只使用设计池。开发和 QA 需要 Git、可用的项目测试命令及独立复核人。

| 模块 | 职责 |
|---|---|
| [技能协议](../../SKILL.md) | 引导询问、选择预设、调度技能及交接 |
| [CLI](../../scripts/task_pool.py) 和 [MCP](../../scripts/mcp_server.py) | 解析参数，通过 23 个 MCP 工具共享任务引擎，返回结构化结果 |
| [任务引擎](../../scripts/task_pool_core.py) | 公开入口、授权、状态转移、交审快照与归档 |
| [项目初始化](../../scripts/task_setup.py) | 用户选项、成员与预设、项目骨架 |
| [分片](../../scripts/task_partitions.py) | 分配阶段内文件、生成任务说明、校验全局索引 |
| [查询](../../scripts/task_queries.py) | 摘要、分页、单项详情和父子任务树 |
| [存储](../../scripts/task_storage.py) | 账号识别、主库定位、互斥锁、事务写入与恢复 |
| [任务规划](../../scripts/task_planning.py) | 任务拆分、依赖验证、写入范围和领取资格 |
| [状态查询](../../scripts/task_status.py) | 全局进度、推荐、回归与关闭判定 |
| [检查模块](../../scripts/task_checks.py) | 证据、文件摘要、Git 工作树和外部验证进程 |
| [模板](../../templates/tasks.json) | 角色、池、默认命令与预设的唯一完整配置样例 |

## 2. 初始化与配置

CLI 和 MCP 首次调用 `init_from_settings`，显式名单优先，否则使用用户目录下 `.config/lan-collab-task-pool/participants.json`。未指定时，终端提示多选，非交互 CLI 输出 `needs_participants` 并退出 2，MCP 返回同名状态。此时尚未写入项目。Python `init_project` 也遵循首次选择。示例工具名只作快捷入口，允许自定义 IDE 名称，`reviewer` 可指定参与者中的复核人。

`participants` 只含工具名，去重并统一大小写。PM 自动保留。各角色从模板筛选已选工具，缺少执行者时由其他已选成员兼任。单工具项目由 PM 复核设计和开发，开发自检须随 DEV 一同核验，独立 QA 需要增加成员。多工具由 Codex 或名单首位复核，两工具时增加仅可批准 QA 的 PM 角色。默认审批依赖调用者如实填写身份，协议禁止工具冒用 PM。项目保存名单、角色和派单顺序。`status` 显示参与名单，角色用 `team`。只读的 `team`（MCP `task_team`）返回分工 JSON：各角色成员与池、各池成员与审批人、派单偏好、合入负责人和里程碑退出命令，全部从当前配置推导，不写死任何工具名。只有已使用此模式的池才允许用 `--force --participants` 重选，活跃任务需先处理完毕。

探测已有任务池和项目类型，确认模式、参与人员和项目自己的验证命令。`init --config` 接收 [配置差异](../../templates/init.example.json)，MCP 同名字段直接传入。`roles` 只替换指定角色的名字数组，`verify_commands` 只替换指定预设的命令数组，`skill_fallbacks` 给出完整替代映射。未知角色、未知预设和空命令列表报错。初始化写入实际项目名和主库配置，追加一次 AGENTS 片段，保留既有架构文档。新项目账本在 `.lan-collab/`，待做说明在 `docs/queue/`。

| 模式 | 种子 | 启动要求 |
|---|---|---|
| greenfield | DES-001 / system_design | 完成 `docs/architecture/overview.md` 并创建 M1 设计任务，参见 [DES-002 示例](../../templates/design-task.example.json) |
| docs_only | DES-AUDIT-001 / docs_audit | 核对现有文档和缺口，不扫描代码依赖图 |
| brownfield / code_brownfield | DES-AUDIT-001 / brownfield_audit | 完成存量边界、风险和兼容策略。审计交审后可领取研发，合入仍要求审计冻结 |

若目标文档在领取时已经存在，种子记录其摘要；领取后文档未改动则不能交审。初始化不预生成空的架构正文。`detected_skills` 仅表示本地目录或命令探测结果。宿主插件和 MCP 工具的实际可用性由执行人确认。项目配置中验证命令和里程碑退出命令在本机执行，只应使用已确认的项目配置。

### 本地锁与可选账号绑定

Windows 通过 [GetDriveTypeW](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-getdrivetypew) 和 UNC 路径判断拒绝已识别的网络锁目录。单字节文件锁只用于同机进程协调。不能用它协调跨主机写入，其他平台和第三方同步盘也不保证能识别远程挂载。

`actor_accounts` 是可选的角色成员到操作系统账号的映射。Windows 用 [GetUserNameExW](https://learn.microsoft.com/en-us/windows/win32/api/secext/nf-secext-getusernameexw) 获取域或本机限定的登录名，POSIX 使用 [有效用户 ID](https://docs.python.org/3/library/os.html#os.geteuid) 并加上 `uid:` 前缀。绑定只约束按身份执行的命令，未绑定成员仍为自报。普通只读查询无需登录。系统账号一致无法证明操作者是某个 IDE 或本人，也无法替代任务目录的访问控制。

## 3. 状态机与角色

```mermaid
stateDiagram-v2
    [*] --> pending : init / add / spawn
    pending --> deferred : triage
    deferred --> pending : triage
    pending --> in_progress : claim
    in_progress --> pending : release / reclaim / split
    in_progress --> blocked : block
    blocked --> in_progress : unblock
    blocked --> pending : unblock 设计版本变化
    in_progress --> in_review : submit
    in_review --> in_progress : reject
    in_review --> done : done
    done --> in_progress : reject 重开
```

- 角色由配置中 names、pools、commands 的交集决定。默认 reviewer 在全池复核、回收和分派，architect 维护设计并对 design/dev/qa 拥有完整入池权，developer 执行研发，qa 执行和交叉复核测试，product 可以分派、打回、调整依赖和解阻。新任务直接进入 `pending`。复核是旁路，只拦合入主线和阶段关闭，不拦继续编排或其它任务执行。复核人必须不同于 owner。用户提供的名字不提供身份认证。角色扩展示例见 [配置指南](../../references/role-extension-guide.md)。
- `status` 默认分页返回协调行，不含角色矩阵；写入范围仅在任务间重叠时出现。未加 `--watch` 的 `--actor` 或 `--pool` 走推荐页。`status --next` 默认 5 条，按优先级、编号生成领取和复核建议，先过滤权限、依赖和身份冲突，再结合忙闲与 `routing_hints` 排序。建议项只保留任务、动作和执行人。未列入偏好的合资格成员可补位。设计和研发须保留独立复核人。QA 沿依赖链查验归档中的开发者，禁止其测试、批准或打回自己的成果。`list` 默认返回最多 20 条未完成任务。`add` 回执只含编号、状态、池和说明路径，`add-batch` 只返回编号。
- `split` 由设计或研发任务的领取人执行。在同一锁内校验所有子任务，禁止重复 ID、跨池、跨里程碑、依赖环和同一设计文档。额外依赖可指向同批子任务。子任务通过 `parent_id` 关联父任务。父任务保留既有验收标准和 QA 派生规则，新增 `child_ids` 及强制依赖，释放后重新领取，子任务可递归拆分。仅在全批通过时写入。
- 每次领取产生新的 `lease_id` 和递增的 `lease_version`。首次领取兼容旧客户端，此后执行人更新必须携带当前租约。重复领取时新分支和工作树以 `.r2` 等后缀隔离。领取回执省略空字段；有 `task_doc` 时不再重复实施说明和验收标准，执行者打开该说明。`claim-next` 把同批相同的技能、隔离和租约提到顶层；工作树命令仅当同批相同时提升。`show --brief` 去掉空字段和内部账本字段。
- `claim` 获取 owner、claimed_at、lease_hours，并按 files_likely_touched 在锁内检查路径冲突。文件和上级目录互斥，阻塞和待复核继续保留路径。新入池的研发或测试任务必须声明非空范围；旧池里空范围任务仍独占。交审前后按实际 Git 差异重新检查。本人可主动释放。reviewer 可回收过期任务，`reclaim` 批量处理。租约到期只标记可回收，不会自动杀进程。被释放的旧提交不能写回。打回、恢复均刷新租约。领取时记录已完成依赖和待审依赖的版本；上游打回后再交审，下游版本失效，须释放后重领。
- `triage` 只能调整 pending 或 deferred；修改依赖时执行入池约束。允许尚未完成的普通前置任务。领取和执行时，依赖处于 `in_review` 或已完成即可；QA 仍要求上游 DEV 已合入完成。合入 `done` 要求依赖真正完成。DEV 至少引用一个真实设计任务。仅有 Markdown 标记、名称前缀或空依赖均无效。每项新任务必须带实施说明。`add-batch` 一次写入一批任务，`claim-next` 默认最多领取 5 项已就绪且范围不冲突的任务。
- 设计在主库操作。复核时校验目标 Markdown 与交审文件，写入 Status、Reviewer、Frozen_At 并记录摘要。契约文档修改会使下游检查失败；WBS、README 这类说明文档按 plan 级别处理，改计划不自动让下游失效。设计重开时撤销索引并恢复 DRAFT。`status --human` 输出当前阶段、已完成、还差什么、下一步谁做，以及最多 8 条产品文件和过程文件样本，并给出总数。`wait` 把个人等待写入 `waits.json`。`status --actor <本人> --watch` 返回 `continue`、`waiting` 或 `blocked`。有已就绪工作时即使登记了等待也返回 `continue`。编排者没有 `resume` / `reclaim` 时，`ready` 含 `add_batch`，即使还有可领取任务也先补队列；队列空着也不把 `--watch` 打成阶段关闭。阶段关闭仍由用户决定。`until=user` 的等待在用户决定后由该成员 `wait --clear` 清除。未合入的研发/QA 待审项，`--next` 与 `--watch` 给出 `merge`。上游版本失效的在制任务给出 `reclaim`，须释放后重领。恢复只认账本状态，打回后原负责人继续同一任务，不重新领取。

## 4. 验收与提交一致性

### 4.1 证据格式

按照 [设计证据](../../templates/evidence.design.example.json) 或 [开发证据](../../templates/evidence.template.json) 组织 JSON。设计路径相对主工作树，其他池相对实际任务工作树。

| 字段 | 引擎检查 |
|---|---|
| task_id、actor | 与当前 ID 和领取人逐字相等 |
| criteria_checks | 数量、顺序、criterion 原文一致，status 为 passed，proof 非空。识别为文件的证明检查实际文件，断言名和自然语言说明由复核人确认 |
| skill_runs | 可选。若提供，则按预设顺序匹配 stage、skill、proof。缺省时以验收条目和测试日志为准 |
| skill_artifacts | 满足当前 required_evidence_keys。必需的 *_path、*_log、*_report 文件存在、非空并记录摘要，设计 doc_path 必须与分配目标相同 |
| review | submit 返回 reviewer_skills，独立复核人在 done 时填写 notes |

缺少外部技能时，执行者直接阅读项目文档并在验收证明中写明实际做法。`skill_runs` 不是提交的必要条件。工具检查记录结构和文件，不证明外部技能确实执行、断言具有业务意义或截图内容正确。

### 4.2 Git 与验证命令

1. 研发默认 backend_feature，QA 默认跟随项目类型：Python 或通用项目用 cli_qa，Web 项目用 e2e_qa。未知预设拒绝。工作树预设必须配置非空验证命令。初始化探测项目类型，Python 项目默认 pytest，不默认 pnpm 或 Playwright。
2. 领取记录主工作树当前分支和 base_commit。默认工作树路径为仓库内 `.worktrees/`。提交优先使用显式工作树，其次使用调用所在关联工作树，再按默认路径定位。检查共同 Git 目录、任务分支及基线。
3. 使用领取基线到当前内容的差异校验状态文件和新增占位标记。研发任务按可独立验收的功能拆分，不再按 2 个或 5 个源码文件卡死。任务可声明文件或目录。
4. 要求工作树干净和已跟踪的证明文件。`__pycache__`、`.pytest_cache` 等测试运行产物不计入脏检查。验证命令设置 `PYTHONDONTWRITEBYTECODE=1`。Windows 上 Git、验证命令和超时回收进程以隐藏控制台方式启动。
5. 评审者独立核对该提交，在获得授权后合入主库。`done` 检查集成分支包含该提交且涉及文件与审查版本一致，检查证据摘要后归档。当前支持保留原提交的 merge 和快进。Squash 或改写 SHA 后需重新组织审查。QA 同样提交和合入证据。只有 DEV 可用 on_done_spawn 派生 QA，ID 占用时停止处理。已完成 DEV 需要重开时先把关联 QA 重开并释放。

### 4.3 并发时间线

```mermaid
sequenceDiagram
    participant A as 提交者
    participant P as 任务池
    participant B as 其他成员
    participant R as 复核人
    A->>P: 短锁检查任务、依赖与配置
    P-->>A: 解锁
    A->>A: 核对证据、Git、运行验证、复查快照
    B->>P: 可同时领取或释放任务
    A->>P: 短锁重读并比对，成功进入 in_review
    R->>R: 审查，按授权合入开发或 QA 提交
    R->>P: done 核验并归档
```

## 5. 持久化和里程碑

新项目分三层存放。产品设计在 `docs/architecture/`。待做任务说明在 `docs/queue/<ID>.md`。账本在 `.lan-collab/`。已有仅含 `docs/tasks/tasks.json` 的旧池继续按旧路径读取。

| 文件 | 内容 |
|---|---|
| `.lan-collab/state/tasks.json` | 项目配置与角色，模板版本为 4 |
| `.lan-collab/state/tasks.index.json` | 以任务 ID 为键，保存阶段、分片编号、状态、负责人、标题、优先级、父子关系及说明路径 |
| `.lan-collab/state/milestones/阶段/tasks.open.NNN.json` | 本阶段活跃任务详情、租约、依赖、审查快照与历史 |
| `docs/queue/<ID>.md` | 入池时生成的一页说明，只含依赖、可改、不做、验收和说明 |
| `.lan-collab/state/tasks.done.index.json` | 完成时间、池、阶段、归档位置、依赖、设计摘要或提交信息 |
| `.lan-collab/archive/done.<里程碑>.json` | 完整已完成任务，按里程碑读取和重开 |
| `.lan-collab/archive/queue/<ID>.md` | 完成后移出当前队列的任务说明 |
| `docs/plan.md` | 由队列生成的阶段计划 |
| `docs/architecture/` | 总体设计与阶段契约，由设计任务改写 |
| `.lan-collab/evidence/` | 提交时生成的证据，可随分支提交 |
| `.lan-collab/state/waits.json` | 各成员的个人等待：等谁、等什么、恢复条件 |
| `.lan-collab/state/tasks.lock`、`tasks.transaction.json` | 本地文件锁及待完成的写入日志，禁止提交 |

同一阶段按 `task_storage.max_tasks_per_file` 分片，默认 50 条。已有任务优先留在原分片，新任务优先填补空位。清空的分片在事务中一并移除。关闭 `auto_partition` 时每个阶段仍独立存放。开启 `auto_create_task_doc` 时，新任务自动生成一页说明，已有同名文件会阻止创建。仅在主库编辑说明，研发分支仍不得改账本中的非证据文件。

摘要、分页、任务树通过索引查询，单项详情只加载目标分片或对应阶段归档。全局状态和任务变更读取全部活跃分片并核对索引，发现缺失、重复或未登记的分片时停止操作。全池共用一把锁，依赖、冲突、角色隔离和集成验收跨阶段生效。

单文件先写临时文件、刷盘并替换。初始化状态、归档和重开等多文件变更先保存目标内容，再逐个替换。下一次持锁加载先重放未完成事务，全部落盘后移除日志。重放覆盖目标快照，不重复追加归档。若介质故障持续，修复存储后重试，勿手工删除日志。外部 Git 操作和初始化说明文件不属于该事务。

新归档和索引记录 `completion_id`，下游保存直接依赖的 `dependency_versions`。提交、复核及里程碑检查会沿依赖链校验版本、冻结摘要和归档记录。旧记录缺少版本时只能使用已有提交或完成时间，不能补证历史依赖。里程碑按全池检测跨阶段环，锁外检查后重新加锁读取配置、开放任务和索引。如有变化，返回 `snapshot_changed` 并暂停关闭，须重新查询。

`status --verify-project` 对整个任务池检查。`milestone_exit_commands` 由用户在初始化时配置并在主库运行。全项目检查和包含 DEV 或 QA 的里程碑都需要有效回归命令。核对各已完成提交属于集成分支，检查工作树干净，排除 `.lan-collab/`、`docs/queue/`、`docs/plan.md` 和旧池 `docs/tasks/` 中的任务状态与证据。命令执行后重新核对分支、提交和工作树。失败或状态变化时不得关闭。全项目检查允许在有未完成任务时提前执行回归，回归通过和项目可关闭分别报告。

`status --milestone M1` 列出设计、开发和 QA 比例、活跃依赖环、失效记录和 milestone_exit_commands 结果。至少有任务、无未结任务、冻结和依赖有效且配置的退出检查通过才给出 READY_TO_CLOSE。没有创建 QA 任务的阶段不自动要求 QA，重要路径请显式分派。

<a id="upgrade"></a>
## 6. 版本边界

v4 使用全局索引和阶段分片，不支持旧版根目录 `tasks.open.json`，不提供迁移或自动删除。请在没有旧任务池的项目中初始化。已有 v4 池使用 `init --force` 只更新显式配置，容量变化和分片调整同一事务提交。

交审快照使用带 `v2:` 前缀的任务策略摘要。锁外验证和复核阶段检查本池关键权限、账号绑定、隔离方式、实际技能与替代方案、当前预设验证命令和相关门禁。调整存储容量、推荐顺序或全项目回归命令不会单独使任务重交。

## 7. 基线、对账与受控迁移

[扫描和对账](../../scripts/task_baseline.py)用 Git HEAD 及文件内容摘要标识快照，包含未提交的普通文件，跳过链接、常见密钥文件、缓存、构建产物、锁和本技能生成的接管报告。清单不等于完整业务需求，需检查扫描范围并按[指南](../../references/takeover.md)补充遗漏条件。相同快照复用提取结果，指定 scan_id 的分页读取不重扫项目。默认只返回计数、报告路径与下一步。分页限制条目及文本长度，摘要保留条件 ID，可定位原文。

[迁移](../../scripts/task_migration.py)将来源条件与候选任务关联。一个条件可对应多个任务，多个条件可合并。已关联的任务保留原状态。默认每组最多十个条件生成一条核查任务。允许按项目实际情况提供显式任务。先校验覆盖、依赖、环路、冻结要求与目标文档冲突，预览不改任务池。审批绑定具体计划，修改方案需重新复核。确认由登记成员记录人类 PM 原话，沿用本地可信协作模型。多工具另需非作者复核，执行者还须有各目标池的 add 权限。

实际应用在全局锁内重新核对快照，复用任务构造、分片与事务日志，结果文件和待领取任务同时提交。遇到中断由引擎重放，按相同计划编号重试。任何对账结论都不写入完成索引作为完成证明。移交后运行整体验收，回归失败时处理差异。

## 8. 回归验证

运行 `python -m unittest discover -s tests -v`；协作运行时测试单独运行 `python -m unittest discover -s tests/runtime -v`（`tests/runtime` 非包目录，默认发现不递归进入，其用例从仓库根导入 `runtime` 包）。测试覆盖两条主循环、批次入池与领取、上游交审解锁研发下游、QA 仍等开发合入、预设证据键、声明写入范围、待审依赖版本失效、说明文档与契约冻结分级、测试缓存、租约续期，以及原有领取竞争、设计重开、工作树隔离和开发至 QA 交接。具体用例见 [核心测试](../../tests/test_task_pool_core.py)、[阶段模型测试](../../tests/test_phase_model.py)、[双循环测试](../../tests/test_two_loops.py) 和 [输出投影测试](../../tests/test_output_projection.py)。
