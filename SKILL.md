---
name: lan-collab-task-pool
description: LanCollabTaskPool，管理多智能体或多人协作的任务池。在初始化新项目或既有项目、拆解设计与开发任务、领取及回收租约、核验证据、审查合入和里程碑验收时使用。
---

# LanCollabTaskPool 多智能体协作任务池

使用技能安装目录中的 `scripts/task_pool.py` 或等价 MCP 工具。下文 `$pool` 表示此脚本的绝对路径，命令在目标仓库执行。状态变更统一经过引擎，禁止手改任务清单、索引、归档及事务文件。

## 在不同客户端运行

从加载本技能的 SKILL.md 所在目录解析脚本绝对路径。使用宿主提供的本地终端，在用户指定的项目目录运行 Python 3.9+。命令形式为 python -B "<技能目录>/scripts/task_pool.py" --repo "<项目绝对路径>" status。PowerShell 的 $pool 为示例变量，须先赋值。不要将技能目录当成业务项目。无终端权限时只说明操作步骤，不声称已执行。

用户要求检查技能时只运行 python -B "<技能目录>/scripts/task_pool.py" --help，不初始化、不领取、不生成项目文件。只有用户明确要管理任务时才进入项目流程。可使用任意兼容的 IDE 或代理。操作时严格使用项目返回的登记名。未登记或技能缺失时，说明缺少的角色或能力并按下文处理，不冒用其他成员。

仅使用本机共享主工作树。遇到网络盘锁错误时停止，保留现场。配置了 `actor_accounts` 时可用 CLI 的 `whoami` 核对当前进程账号。绑定账号不符时不要替换身份或绕过检查。

## 初始化前先确认

1. 查看当前工作区、主工作树、已有 `docs/tasks/tasks.json` 及项目测试入口。已初始化的项目先执行 `status`，避免重复初始化。
2. 首次初始化由用户配置真实参与者。优先使用用户指定的名单，未指定时读取 `~/.config/lan-collab-task-pool/participants.json`。未配置或为 `null` 时询问“这个项目有哪些实际参与的 IDE 或代理？可填一个或多个名字。多人时由谁复核？PM 自动保留。”只询问未知项，不要求使用特定品牌。不把示例当成实际名单，不为同一代理创建多个身份。每个客户端始终使用自己的登记名。
3. 共同确认模式、分工、各预设验证命令和跨模块回归命令。核查真实技能可用性，缺少外部技能时与用户确定可验证的 `skill_fallbacks`，不虚报执行。参照[配置示例](templates/init.example.json)，用实际值执行 `python $pool init --project <项目名> --mode <模式> --config <配置文件>`，或调用 `task_init`。`needs_participants` 时请求选择。已初始化的项目读取 `status`，禁止各代理另建任务池或覆盖名单。
4. 单工具承担设计、研发与开发自检，PM 手动批准。独立 QA 需另一成员。多工具可通过 `reviewer` 指定复核人，默认优先 Codex，否则使用名单首位。两工具分担研发和独立 QA 时，PM 批准 QA。若 `reviewers` 仅有 PM，展示证据，等待用户亲自批准，禁止代理冒用 PM。
5. 返回种子任务 ID，用 `team` 查看项目实际分工（角色成员、各池审批人、派单偏好、合入负责人），并确认是否由架构师领取。新项目先完成 WBS，创建 M1 设计任务和契约草案。存量项目遵循 [摸底指南](references/brownfield-migration-guide.md)。

## 执行任务

- 使用 v4 分片任务池。先用 `status --summary` 查看总量，再用 `list --milestone M1 --limit 20` 分页，按 `next_offset` 继续。用 `show <ID>` 查看单项和 `task_doc`，用 `tree <ID>` 核对子任务。无需逐个打开分片。独立说明可补充实施细节，冻结交付物与当前依赖按引擎要求核验。
- 先查看 `docs/tasks/RULES.md`。用 `status --next --actor <本人> --limit 5` 区分可领取与待复核任务，推荐不自动领取。禁止冒用其他成员。测试人和复核人均不得是相关上游研发作者。
- 记录 `claim` 返回的 `lease_id`。本人执行 `submit`、`block`、`release`、`split` 时传 `--lease-id` 或 MCP 的 `lease_id`。重新领取后须使用新租约和新工作树，保留旧工作成果。
- 本人持有的设计或研发任务需要拆分时，参照[拆分示例](templates/split.example.json)创建至少两个同池子任务。子任务可继续拆分。父任务等待子任务完成后再领取，预留集成改动并按原标准交审。
- `claim` 返回租约、验收条件、技能顺序、冲突和工作树命令。检查冲突后再动工。只使用登记的本人身份。
- 设计任务直接在主库编辑分配的 Markdown，使用 [里程碑模板](templates/milestones/M1-milestone.template.md) 和 [设计证据](templates/evidence.design.example.json)。不要手工标为冻结。研发任务须显式依赖对应设计，粒度 S 至多 2 个源码文件，M 至多 5 个。
- DEV、QA 按 [工作树指南](references/worktree-bootstrap-guide.md) 隔离。根据项目需求准备本地依赖。验证后把代码、证据和附件提交到任务分支，确保工作树干净。发现设计缺陷用 `block` 登记，交架构师和复核人处理。设计版本变化后按 `unblock` 返回的新状态决定是否重新领取。
- 按 `required_skills` 的 plan、analyze、implement、verify 顺序执行，每项在 `skill_runs` 中写入 stage、skill、proof。规划时按需核对 SDK，分析时检查调用链，开发遵循 TDD，UI 检查交互及布局，QA 记录端到端结果、控制台和截图。技能不可用时只采用已配置的同名 fallback，并记录 reason；没有批准的替代办法就阻塞任务。未建立 CodeGraph 索引时不得自行建索引。
- `criteria_checks` 逐条抄录实际验收条件并提供可核查的证明。`skill_artifacts` 满足当前预设所需字段。参考 [研发证据示例](templates/evidence.template.json)。文件路径相对设计主库或任务工作树。遇到验证失败先修复，禁止跳过。
- 复核人与提交人必须不同。按 `reviewer_skills` 独立核查影响面、技能记录、附件和实际改动。开发和 QA 先合入核验过的提交，再运行 `done`，留下具体复核结论。未获合入授权时保留 `in_review`。对已归档任务执行 `reject` 会重开，设计文档会退回草稿。

## 协作与整体回归

1. 工作前及交接时都看 `status` 的 `coordination`。即使指定了 `--actor`，也要查看他人的负责人、写入范围、等待依赖和阻塞原因。把影响上下游的接口或数据变更写进共同设计和验收标准，显式关联 `depends_on`。
2. DEV、QA 在 `files_likely_touched` 声明项目相对文件或目录，包含测试代码。范围重叠或未声明范围时先协调顺序，通过 `triage --files` 修正待领取任务。范围变化时保留改动并释放、重新规划和领取。不得改动其他任务的分支、证据或设计。
3. 合入后在集成分支执行 `status --verify-project`。核对提交、失败命令和影响范围。集成失败需登记修复任务或重开问题任务，注明影响和负责人，修复后重跑。禁止跳过失败项、替换为无关命令或把任务归档数当作项目通过。没有配置回归命令时先与用户确认实际检查项。

## 入口速查

| CLI 子命令 | MCP 工具 |
|---|---|
| `init --project <项目> --participants Cursor` | `task_init` |
| `status --summary` | `task_status` 传 `summary=true` |
| `list --milestone M1 --pool dev` | `task_list` 可传 `milestone_id`、`pool`、`limit`、`offset`、`include_done` |
| `show <ID>` / `tree <ID>` | `task_show` / `task_tree` 传 `task_id` |
| `status --milestone M1` | `task_status` |
| `status --verify-project` | `task_status` 传 `verify_project=true` |
| `status --next --actor <本人> --pool dev` | `task_status` 传 `recommend=true`，可选 `actor`、`pool`、`limit`（只返回建议，不执行验收） |
| `team` | `task_team`（只读，回显实际分工 JSON） |
| `split <ID> --actor <成员> --file <子任务数组.json>` | `task_split` 传 `children` 数组 |
| `add --actor <成员> --file <任务.json>` | `task_add` |
| `triage <ID> --actor <成员> --depends-on DES-002` | `task_triage` |
| `claim <ID> --actor <成员>` | `task_claim` |
| `release <ID> --actor <成员>` | `task_release` |
| `reclaim --actor <评审人>` | `task_reclaim_expired` |
| `block <ID> --actor <成员> --reason <原因>` | `task_block` |
| `unblock <ID> --actor <成员> --note <处理结果>` | `task_unblock` |
| `submit <ID> --actor <成员> --evidence docs/tasks/evidence/<ID>.json` | `task_submit` |
| `done <ID> --actor <复核人> --notes <结论>` | `task_done` |
| `reject <ID> --actor <复核人> --reason <原因>` | `task_reject` |

MCP 应传入 repo_path，非默认工作树可使用 worktree_dir。CLI 的全局 `--repo` 放在子命令之前，自定义工作树在 `submit` 后指定 `--worktree`。配置、版本和迁移见 [设计文档](docs/design/design.md)。
