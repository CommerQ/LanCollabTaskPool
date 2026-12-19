# LanCollabTaskPool 设计与数据契约 · v5（存储格式 v4）

## 1. 运行边界

同一台机器、同一个普通 Git 仓库的主工作树和关联工作树共享一个文件锁。CLI 与本地 stdio MCP 调用同一 `TaskPoolEngine`，状态直接写入主工作树。远程克隆各自拥有一份文件，不能靠本地文件锁实现跨机器调度。项目小到不需要分工时可以只使用设计池。开发和 QA 需要 Git、可用的项目测试命令及独立复核人。

| 模块 | 职责 |
|---|---|
| [技能协议](../../SKILL.md) | 引导询问、选择预设、调度技能及交接 |
| [CLI](../../scripts/task_pool.py) 和 [MCP](../../scripts/mcp_server.py) | 解析参数，通过 18 个 MCP 工具共享任务引擎，返回结构化结果 |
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

`participants` 只含工具名，去重并统一大小写。PM 自动保留。各角色从模板筛选已选工具，缺少执行者时由其他已选成员兼任。单工具项目由 PM 复核设计和开发，开发自检须随 DEV 一同核验，独立 QA 需要增加成员。多工具由 Codex 或名单首位复核，两工具时增加仅可批准 QA 的 PM 角色。默认审批依赖调用者如实填写身份，协议禁止工具冒用 PM。项目保存名单、角色和派单顺序，`status` 回显名单和角色，只读的 `team`（MCP `task_team`）返回完整分工 JSON：各池成员与审批人、派单偏好、合入负责人和里程碑退出命令，全部从当前配置推导，不写死任何工具名。只有已使用此模式的池才允许用 `--force --participants` 重选，活跃任务需先处理完毕。

探测已有任务池和项目类型，确认模式、参与人员和项目自己的验证命令。`init --config` 接收 [配置差异](../../templates/init.example.json)，MCP 同名字段直接传入。`roles` 只替换指定角色的名字数组，`verify_commands` 只替换指定预设的命令数组，`skill_fallbacks` 给出完整替代映射。未知角色、未知预设和空命令列表报错。初始化写入实际项目名、主库配置和规则，追加一次 AGENTS 片段，保留既有 WBS 和里程碑文档。

| 模式 | 种子 | 启动要求 |
|---|---|---|
| greenfield | DES-001 / system_design | 完成 WBS 并创建 M1 设计任务，参见 [DES-002 示例](../../templates/design-task.example.json) |
| brownfield | DES-AUDIT-001 / brownfield_audit | 完成存量图谱、风险和兼容策略，冻结后才能添加研发任务，后者还须显式依赖摸底任务和同里程碑设计 |

种子记录新复制的文档摘要，未修改的模板不能交审。`detected_skills` 仅表示本地目录或命令探测结果。宿主插件和 MCP 工具的实际可用性由执行人确认。项目配置中验证命令和里程碑退出命令在本机执行，只应使用已确认的项目配置。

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

- 角色由配置中 names、pools、commands 的交集决定。默认 reviewer 在全池复核、回收和分派，architect 维护设计，developer 执行研发，qa 执行和交叉复核测试，product 可以分派、打回、调整依赖和解阻。复核人必须不同于 owner。用户提供的名字不提供身份认证。角色扩展示例见 [配置指南](../../references/role-extension-guide.md)。
- `status --next` 按优先级、编号生成领取和复核建议，先过滤权限、依赖和身份冲突，再结合忙闲与 `routing_hints` 排序。未列入偏好的合资格成员可补位。设计和研发须保留独立复核人。QA 沿依赖链查验归档中的开发者，禁止其测试、批准或打回自己的成果。
- `split` 由设计或研发任务的领取人执行。在同一锁内校验所有子任务，禁止重复 ID、跨池、跨里程碑、依赖环和同一设计文档。额外依赖可指向同批子任务。子任务通过 `parent_id` 关联父任务。父任务保留既有验收标准和 QA 派生规则，新增 `child_ids` 及强制依赖，释放后重新领取，子任务可递归拆分。仅在全批通过时写入。
- 每次领取产生新的 `lease_id` 和递增的 `lease_version`。首次领取兼容旧客户端，此后执行人更新必须携带当前租约。重复领取时新分支和工作树以 `.r2` 等后缀隔离。
- `claim` 获取 owner、claimed_at、lease_hours，并按 files_likely_touched 在锁内检查路径冲突。文件和上级目录互斥，阻塞和待复核继续保留路径，空范围的研发或测试任务独占。交审前后按实际 Git 差异重新检查。本人可主动释放。reviewer 可回收过期任务，`reclaim` 批量处理。租约到期只标记可回收，不会自动杀进程。被释放的旧提交不能写回。打回、恢复均刷新租约。
- `triage` 只能调整 pending 或 deferred；修改依赖时执行入池约束。允许尚未入池的普通前置任务，领取前所有依赖均须存在于完成索引。DEV 至少引用一个真实设计任务。仅有 Markdown 标记、名称前缀或空依赖均无效。
- 设计在主库操作。复核时校验目标 Markdown 与交审文件，写入 Status、Reviewer、Frozen_At 并记录摘要。下游领取、交审和归档重查依赖、文档与摘要。若声明 milestone_doc，它必须对应已冻结依赖之一。修改冻结文档会使检查失败。设计重开时撤销索引并恢复 DRAFT；原下游任务需核对新版本，必要时释放重领。已归档的关联任务由复核人决定是否重开，不自动撤销 Git 历史。

## 4. 验收与提交一致性

### 4.1 证据格式

按照 [设计证据](../../templates/evidence.design.example.json) 或 [开发证据](../../templates/evidence.template.json) 组织 JSON。设计路径相对主工作树，其他池相对实际任务工作树。

| 字段 | 引擎检查 |
|---|---|
| task_id、actor | 与当前 ID 和领取人逐字相等 |
| criteria_checks | 数量、顺序、criterion 原文一致，status 为 passed，proof 非空。识别为文件的证明检查实际文件，断言名和自然语言说明由复核人确认 |
| skill_runs | 展开预设与 custom_skills 合并后的 plan、analyze、implement、verify，逐项匹配 stage、skill、proof。替代执行须有已批准的 fallback 和原因 reason |
| skill_artifacts | 满足当前 required_evidence_keys。必需的 *_path、*_log、*_report 文件存在、非空并记录摘要，设计 doc_path 必须与分配目标相同 |
| review | submit 返回 reviewer_skills，独立复核人在 done 时填写 notes |

举例，预设要求 context7 而宿主离线时，可以由项目配置 `{"skill_fallbacks":{"context7":"本地 SDK 文档"}}`，执行记录保留原 skill，另填 `"fallback":"本地 SDK 文档"` 和具体原因。没有批准的替代方式就阻塞。工具检查记录结构和文件，不证明外部技能确实执行、断言具有业务意义或截图内容正确。

### 4.2 Git 与验证命令

1. 研发默认 backend_feature，QA 默认 e2e_qa，普通设计默认 system_design。未知预设拒绝。工作树预设必须配置非空验证命令，general_task 如用于研发也要先配置。前端默认执行类型检查，Playwright 结果另行提供。配置需要的端到端复跑命令才能保证提交时自动复跑。
2. 领取记录主工作树当前分支和 base_commit，可用 workspace_policy.base_branch 固定集成分支。主库运行 `claim` 返回的命令，从该提交建立独立工作树。提交优先使用显式工作树，其次使用调用所在关联工作树，再按默认路径定位。检查共同 Git 目录、任务分支及基线。Git 命令隔离标准输入，失败即停止。
3. 使用领取基线到当前内容的差异校验状态文件、源码数量和新增占位标记。源码扩展名可由 completeness_gate.source_extensions 整体替换。S 最多 2 个、M 最多 5 个源码文件，测试源码也计数。Python 和类型存根优先比较前后语法树，忽略格式与普通注释，保留字符串和代码块结构。其他语言及无法解析的 Python 采用分语言词法过滤，比较去掉空白和常见注释后的标记。该检查只能过滤常见噪声。宏、自动分号、模板文本、指令注释、换行敏感语法或不受支持的语法仍可能误判，需结合测试与人工复核。
4. 要求干净工作树和已跟踪的证明文件。验证命令在工作树运行，设计命令在主库运行，每条默认超时 600 秒。失败返回输出末尾。提交前后比较快照，锁内重读并比对任务和配置，不覆盖其他任务并行更新。记录 submitted_commit、changed_paths、evidence_hashes、review_policy 和验证命令。禁止跳过验证。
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

主工作树的 `docs/tasks/` 保存以下数据。

| 文件 | 内容 |
|---|---|
| tasks.json | 项目配置与角色，模板版本为 4 |
| tasks.index.json | 以任务 ID 为键，保存阶段、分片编号、状态、负责人、标题、优先级、父子关系及说明路径 |
| milestones/阶段/tasks.open.NNN.json | 本阶段活跃任务详情、租约、依赖、审查快照与历史 |
| milestones/阶段/任务池/任务编号.md | 创建时生成的独立说明，保留人工补充内容，与设计交付物分开 |
| tasks.done.index.json | 完成时间、池、阶段、归档位置、依赖、设计摘要或提交信息 |
| archive/done.<里程碑>.json | 完整已完成任务，按里程碑读取和重开 |
| TASK-00-WBS.md、milestones/、specs/ | 总体设计、阶段契约和任务说明 |
| evidence/ | 证据、日志、截图等随分支提交的材料 |
| tasks.lock、tasks.transaction.json | 本地文件锁及待完成的写入日志，禁止提交 |

同一阶段按 `task_storage.max_tasks_per_file` 分片，默认 50 条。已有任务优先留在原分片，新任务优先填补空位。清空的分片在事务中一并移除。关闭 `auto_partition` 时每个阶段仍独立存放。开启 `auto_create_task_doc` 时，新任务自动生成说明，已有同名文件会阻止创建。仅在主库编辑说明，研发分支仍不得改任务目录中的非证据文件。

摘要、分页、任务树通过索引查询，单项详情只加载目标分片或对应阶段归档。全局状态和任务变更读取全部活跃分片并核对索引，发现缺失、重复或未登记的分片时停止操作。全池共用一把锁，依赖、冲突、角色隔离和集成验收跨阶段生效。

单文件先写临时文件、刷盘并替换。初始化状态、归档和重开等多文件变更先保存目标内容，再逐个替换。下一次持锁加载先重放未完成事务，全部落盘后移除日志。重放覆盖目标快照，不重复追加归档。若介质故障持续，修复存储后重试，勿手工删除日志。外部 Git 操作和初始化说明文件不属于该事务。

新归档和索引记录 `completion_id`，下游保存直接依赖的 `dependency_versions`。提交、复核及里程碑检查会沿依赖链校验版本、冻结摘要和归档记录。旧记录缺少版本时只能使用已有提交或完成时间，不能补证历史依赖。里程碑按全池检测跨阶段环，锁外检查后重新加锁读取配置、开放任务和索引。如有变化，返回 `snapshot_changed` 并暂停关闭，须重新查询。

`status --verify-project` 对整个任务池检查。`milestone_exit_commands` 由用户在初始化时配置并在主库运行。全项目检查和包含 DEV 或 QA 的里程碑都需要有效回归命令。核对各已完成提交属于集成分支，检查工作树干净，排除 `docs/tasks` 中的任务状态与证据。命令执行后重新核对分支、提交和工作树。失败或状态变化时不得关闭。全项目检查允许在有未完成任务时提前执行回归，回归通过和项目可关闭分别报告。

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

运行 `python -m unittest discover -s tests -v`。测试覆盖双模式、领取竞争、租约、设计重开、归档故障恢复、错误证据、工作树隔离、验证期间状态变化、非 main 分支和开发至 QA 的交接。具体用例见 [测试文件](../../tests/test_task_pool_core.py)。
