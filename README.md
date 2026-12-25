# LanCollabTaskPool

在同一台机器上按两条并行循环协调设计、开发与验收：编排者持续把下一批任务写入队列，执行者持续领取已就绪任务。复核只拦合入和阶段关闭。用户只决定做什么、谁复核、能不能交付。代理开始任务后自己认角色、做就绪工作，需要配合时进入等待并用 `status --actor <本人> --watch` 查看是否可以续上。代理用 `status --human` 给出人话结论。产品进度看 `docs/architecture/`、源码和测试。待做任务说明在 `docs/queue/`。账本在 `.lan-collab/`，默认不进用户日常目录。CLI 使用 Python 3.9+ 标准库，MCP 服务可选。

## v5 用自然语言接管已有项目

在客户端中告诉 Agent “梳理退款功能还差什么，先给我一份迁移预览”。Agent 会扫描设计、代码、测试与历史任务，按验收条件核对证据，再提出剩余任务。只问完成度会停在对账，只问进度会读摘要。无需手动输入命令。仅当缺少必要信息或需要决定时询问用户。

- 默认返回计数和本地报告路径。历史条件与当前池条件分别统计，未核对的项目会保留为 UNKNOWN。只凭代码存在、旧勾选或文件非空无法证明功能可用，Agent 和复核人还须判断证据的内容及适用版本。
- 基线与提案在主库的 `.lan-collab/baseline/` 和 `.lan-collab/migrations/`。报告保留项目相对路径、条件、结论和审批记录。公开这些资料前应检查内容。扫描不执行项目命令，不修改业务文件或任务状态。
- 多工具需另一名参与者复核。单工具由人类 PM 亲自复核。两种情况都要等用户明确批准具体方案，Agent 才能以自己的身份记录确认并申请执行。记录依赖如实转述，不能证明人类身份。配置了 PM 账号绑定时还会检查系统账号。
- 应用只新增待领取任务，不会将历史成果直接标为完成或自动删除旧工作。已变更的源文件、任务状态和证据会使旧计划失效。重复执行同一已应用计划不会重复建任务。验收仍按正常流程进行。

v5 沿用 v4 分片存储。已有 v4 池可直接使用。接管外部历史资料不等于原地转换 v3 任务池。详见[接管流程](references/takeover.md)和[设计契约](docs/design/design.md)。

## 通用安装与项目设置

面向能读取 `SKILL.md` 且能调用 Python 或 MCP 的客户端。只需一个或多个实际成员，同一成员可兼任多个角色。所有成员使用同一个本地 Git 主仓库及其关联工作树，共享 `.lan-collab` 账本和 `docs/queue` 任务说明。独立克隆或不同电脑上的目录不会自动同步或互锁。

用客户端实际使用的技能父目录安装。允许重复指定 `--skills-dir`，也可直接从源码调用脚本。

~~~powershell
python scripts/install_skill.py install --skills-dir "D:/MyIDE/skills"
python scripts/install_skill.py check --skills-dir "D:/MyIDE/skills"
~~~

运行 `python scripts/install_skill.py detect` 只查看本机客户端。运行 `python scripts/install_skill.py install` 交互选择安装位置。安装位置与项目参与者分别配置。

首次在项目中调用时填写真实成员。名称可含中文、数字和空格，命令行中含空格的名称需加引号。以下是使用 pytest 的项目示例，请按实际技术栈更换。`--exit-command` 可重复提供，配置命令会在本机执行，须先核对。

~~~powershell
$pool = "D:/MyIDE/skills/lan-collab-task-pool/scripts/task_pool.py"
python $pool init --project MyApp --participants "My IDE" "同事的助手" --reviewer "同事的助手" --exit-command "python -m pytest -q"
python $pool status --human
python $pool claim-next --actor Cursor
python $pool status --verify-project
~~~

也可以把 `participants`、`reviewer` 和 `milestone_exit_commands` 放进 `init --config` 使用的 JSON。先确定各成员实际能运行的验证命令和依赖技能，缺少工具时确认等效方法后配置 `skill_fallbacks`。项目脚本只使用 Python 标准库，具体项目的测试命令和技能仍需要使用者准备。

## 大型任务池与按需查询

新项目把账本放进 `.lan-collab/`，待做说明放进 `docs/queue/`。每份分片默认最多 50 条，超过后自动增加文件。任务编号全项目唯一。

~~~text
docs/architecture/          # 产品设计
docs/queue/
  DES-002.md
  DEV-001.md
docs/plan.md                # 由队列生成的阶段计划
.lan-collab/
  state/                    # 默认忽略
    tasks.json
    tasks.index.json
    milestones/M1/tasks.open.001.json
  archive/                  # 默认忽略
  evidence/                 # 提交时生成，可入库
~~~

`init`、`add`、`split` 和自动派生 QA 时，每个新任务生成一份 `docs/queue/<ID>.md`。入池必须写清实施说明。任务完成后说明移出当前队列。设计交付物 `target_doc` 放在 `docs/architecture/`。状态、租约和历史用 `show` 查询，不写进任务说明。已有 `docs/tasks/` 旧池继续可读。

~~~powershell
python $pool status --summary
python $pool list --milestone M1 --pool dev --limit 20 --offset 0
python $pool list --milestone M1 --include-done
python $pool show DEV-001 --brief
python $pool tree DEV-001
python $pool claim-next --actor Cursor --limit 5
~~~

摘要、分页和父子树只读配置与索引。`status` 默认返回最多 20 条协调行，按 `coordination_next_offset` 翻页；角色矩阵用 `team`。`list` 默认返回最多 20 条未完成任务，按 `next_offset` 翻页，单页上限 500 条。`add` 回执只含编号、状态、池和说明路径，`add-batch` 只返回编号。`show` 读取任务所在的分片或归档，`--brief` 去掉空字段和内部字段。`tree` 按父子关系返回含 `depth` 的节点，保留已归档子任务。查询不会触发里程碑验收。领取、推荐、提交和验收仍核对全池。`status --next` 默认只返回最多 5 条建议和 5 条跳过原因，此时 `--milestone` 仅筛选建议。验收请单独运行 `status --milestone M1` 或 `status --verify-project`。

在 `init --config` 的 JSON 中可按需设置以下选项。使用 `init --force` 更新同一 v4 项目时，调整容量会重新分配现有活跃任务，保留编号、租约和文档。关闭自动分片后每个阶段只保留一个活跃文件。关闭自动建文档只影响之后的新任务。

~~~json
{
  "participants": ["Cursor", "CodeBuddy"],
  "task_storage": {
    "max_tasks_per_file": 50,
    "auto_partition": true,
    "auto_create_task_doc": true
  }
}
~~~

## 协作与整体验收

- 先看 `status` 的 `coordination`。只有写入范围重叠时才带 `reserved_paths`。任务可并行读取同一文件。不同任务同时写同一文件、文件和父目录重叠时不能同时领取。进行中、阻塞中、待复核任务保留范围。新入池的研发和测试任务必须声明 `files_likely_touched`。旧池里未声明路径的 DEV 或 QA 仍独占研发和测试写入。可对待领取任务执行 `python $pool triage DEV-001 --actor PM --files src/orders tests/test_orders.py`。
- `submit` 对照 Git 实际差异检查写入范围，报告越界路径。建议把每个任务的独立证明放在 `.lan-collab/evidence/<ID>.json`。路径预留约束任务池内操作，无法阻止外部编辑器直接写文件。
- `status --verify-project` 在集成分支验证各任务提交归属和工作树状态，运行共同回归命令。命令应覆盖跨模块契约、关键业务流程和旧功能。项目有未关闭任务时仍可提前跑回归。命令行的全项目检查仅在项目可关闭时退出码为 0。即使回归通过，仍须处理未结任务才能得到 `READY_TO_CLOSE`。`status --milestone M1` 只核对该阶段，含 DEV 或 QA 时也必须有整体检查。
- `NOT_CONFIGURED` 表示缺少回归命令，`WAITING_FOR_TASKS` 表示等待任务完成，`FAILED` 请看返回错误和输出，`STALE` 表示检查期间状态发生变化。对已有项目，可由有权限的成员执行 `init --force` 并附上原项目名、模式、本人身份和 `--exit-command`。归档单项任务不会自动判定项目验收成功。

## Windows 多客户端安装

在源码根目录打开 PowerShell，运行以下命令。第一条只检测，第二条进入选择菜单。

~~~powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 detect
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 install
~~~

输入编号或名称，例如 `1`、`1,3` 或 `Cursor，WorkBuddy`。菜单中的 `all` 只选检测到的客户端。核对目录和操作后输入 `y` 确认，直接回车取消。未选中的已有独立副本会保留。安装完成后在各客户端开启新会话，再在项目中选参与者。

| 编号 | 客户端 | 默认独立技能父目录 |
|---|---|---|
| 1 | Codex | `~/.codex/skills` |
| 2 | Cursor | `~/.cursor/skills` |
| 3 | CodeBuddy | `~/.codebuddy/skills` |
| 4 | OpenCode | `~/.config/opencode/skills` |
| 5 | WorkBuddy | `~/.workbuddy/skills` |

检测查看 PATH、Windows 注册表中仍存在的程序文件及 macOS 应用目录，不启动 IDE。只有配置目录的客户端会标为未确认，仍可手动选择。Codex 支持 `CODEX_HOME`，OpenCode 优先读取 `OPENCODE_CONFIG_DIR`，其次是 `XDG_CONFIG_HOME/opencode`。其他客户端或便携安装可用 `-SkillsDir` 指定实际技能父目录。客户端可能自行扫描其他目录，安装位置无法限制访问权限。

**自动化安装**需显式指定目标。以下示例依次为预览、安装和检查。PowerShell 中可用 `-Target cursor,workbuddy`，Python 中用空格分隔目标。显式参数 `-Target all` 表示全部五个预设，即使部分未检测到。

~~~powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 install -Target cursor,workbuddy -DryRun
python scripts/install_skill.py install cursor workbuddy
python scripts/install_skill.py check cursor workbuddy
~~~

**已有共享安装**位于 `~/.agents/skills`，供 Codex、Cursor、OpenCode 共用。保留现状用 `install.ps1 update`，或同时选择三端，安装器复用原共享目录。仅选择其中一部分时，菜单会提示备份并移走共享副本，输入 `split` 才执行。其他读取共享目录的客户端也会失去这份副本。脚本模式先运行 `python scripts/install_skill.py install cursor --split-shared --dry-run` 确认范围，去掉 `--dry-run` 后执行。直接选择 `shared` 可操作整份共享安装。

- 安装和更新会先执行单元与 Git 集成测试，再试运行两个项目模式、逐文件校验并发布。相同版本保持原样。预览不运行测试、不写入目标。
- 不指定目标的 `update`、`check` 和 `uninstall` 只处理已有受管预设副本。自定义目录需再次显式传入。`check` 检查文件摘要，在隔离工程初始化、领取设计任务和读取状态。`uninstall` 只移走受管副本，备份保存在 skills 同级的 `.lan-collab-backups` 目录。发生重名冲突、本地编辑或文件缺失时停止覆盖。
- 目录与技能 ID 均为 lan-collab-task-pool。打开新对话，要求“使用 lan-collab-task-pool，只执行脚本 --help 检查可用性，不初始化项目”。宿主需要本机文件读取和终端运行能力。安装不会给已有项目自动添加角色，也不会安装第三方技能或修改 MCP 服务。
- 仅在显式选用五工具示例预设 `--participants all` 时，才得到下文示例分工表；其他名单由引擎从模板推导，不写死任何工具。任何时候运行 `python $pool team`（或 MCP 的 `task_team`）查看当前项目实际分工的 JSON，随参与者变化自动更新。

## 快速开始

把技能目录放入宿主的技能目录，或直接使用其中的脚本。在目标仓库根目录操作。下面使用 PowerShell，按实际安装目录修改 `$skill`。

```powershell
$skill = Join-Path $HOME '.codebuddy/skills/lan-collab-task-pool'
$pool = Join-Path $skill 'scripts/task_pool.py'
python $pool init --project MyApp --mode greenfield --participants all
python $pool status --human
python $pool claim-next --actor CodeBuddy
python $pool add-batch --actor CodeBuddy --file ./next-batch.json
python $pool status --milestone M0
```

- 规划阶段先确认项目模式、参与者和验证命令。需要定制时，复制 [初始化示例](templates/init.example.json) 并编辑，在首次 `init` 追加 `--config ./pool-init.json`。配置中的命令会在项目中执行，请先核对。已有项目使用 `--mode brownfield`，从 `DES-AUDIT-001` 开始。
- 完成 WBS 和 M1 文档后，参考 [设计证据](templates/evidence.design.example.json) 记录真实结果，再执行 `submit`。示例中的订单场景须换成项目内容。设计由另一名有权限的成员复核、执行 `done` 后冻结。
- 参照 [研发任务](templates/dev-task.example.json) 和 [研发证据](templates/evidence.template.json) 组织后续工作。开发与 QA 需要有初始提交的 Git 仓库和独立工作树。审查者先核对并合入 `submitted_commit`，随后执行 `done`。详见 [工作树指南](references/worktree-bootstrap-guide.md)。
- `init --force` 仅允许在项目名及模式一致时更新明确给出的配置，保留现有任务和历史。本版仅支持 [v4 分片格式](docs/design/design.md#upgrade)，不迁移旧池。

## 首次选择参与者

对任一已安装该技能的助手说“这个项目只用 Cursor”或“用 Codex、Cursor 和 OpenCode”。PM 始终是用户本人，无需填写。一个成员可以同时负责多个任务或兼任多个角色。不同任务分别领取，研发和 QA 各用独立工作树与租约。兼任仍按同一身份检查自审、自测。

只想设置一次时，编辑个人文件 `~/.config/lan-collab-task-pool/participants.json`，五个客户端共用。文件内容例如

~~~json
{"participants": ["Cursor"]}
~~~

多选可以填 `["Codex", "Cursor", "OpenCode"]`。填 `null` 表示每个新项目首次使用时询问。也可在终端执行 `python $pool init --project MyApp` 后按提示输入编号或名称。以下写法任选一种，用于新项目。

~~~powershell
python $pool init --project MyApp --participants Cursor
python $pool init --project MyApp --participants Codex Cursor OpenCode
python $pool init --project MyApp --participants all
~~~

- 命令行名单优先于 `--config` 内的名单，其次采用个人默认值。自定义 `roles` 是独立的高级设置，与 `participants` 互斥。
- 只选一个工具时，它承担设计和开发，提交后由你复核。将单测、回归要求写进 DEV 验收标准，独立 QA 需另选测试者。[研发示例](templates/dev-task.example.json) 包含独立 QA，单工具项目请依实际验收要求调整。核对证据并完成需要的合入后，你可以亲自运行 `python $pool done DES-001 --actor PM --notes "已核对设计与验收证据"`。按真实任务替换编号和结论。
- 多选时优先采用用户指定的复核人，默认由 Codex 负责复核，未选 Codex 时由名单第一位负责。两工具模式中，研发作者和测试者均需回避 QA 复核，由 PM 手动批准 QA。工具只在自己已登记的角色范围内工作。
- `status` 显示当前项目的参与名单，角色用 `team`。个人配置变化仅对新项目生效。以参与者模式创建的项目如需换人，先完成或释放活跃任务，再由 PM 执行 `python $pool init --project MyApp --mode greenfield --force --actor PM --participants Codex Cursor`，使用原项目名和模式。它会按模板重新计算角色和推荐顺序，保留任务与归档。

## 示例预设分工

下表仅为 `--participants all` 五工具预设的结果。其他名单的分工由引擎从模板推导，用 `python $pool team` 查看 JSON（含各池成员、审批人、派单偏好与合入负责人）。

| 角色 | 成员 | 工作 |
|---|---|---|
| reviewer | Codex | 串行复核、冻结设计、合入及清理 |
| architect | Codex、CodeBuddy、Cursor | 设计摸底和契约，默认由 CodeBuddy 或 Cursor 主领 |
| developer | Cursor、CodeBuddy、OpenCode | 前端优先 Cursor，后端优先 OpenCode，CodeBuddy 可补位 |
| qa | WorkBuddy、OpenCode、Cursor、CodeBuddy | WorkBuddy 主测，其余成员交叉验收，回避全部上游 DEV 作者 |
| product | PM | 确定需求、优先级和里程碑验收结论 |

在各工具里说“使用 lan-collab-task-pool，以本人登记名查看下一项可做的任务”。PM 是用户本人。Codex 在默认配置中是唯一能批准设计的成员，保留架构师权限参与设计。增加另一位有权批准设计的成员后，Codex 才可独立领取设计。

~~~powershell
python $pool claim-next --actor Cursor
python $pool status --batch --actor Cursor --pool dev --milestone M1
~~~

`next` 按优先级和任务编号排列，每条只含 `task_id`、`title`、`pool`、`action`、`actor`。`claim` 表示可领取，`review` 表示待复核，仍须检查证据和合入情况。推荐先考虑空闲成员，再参考 `routing_hints`。`skipped` 列出未满足的条件，以及指定 `--actor` 后本人不是候选人的项。`claim-next` 默认最多领取 5 项，同批相同的技能、隔离方式和租约提到回执顶层。工作树命令仅当同批相同时提升。领取后打开 `task_doc` 查看实施说明。查询不会代替领取。未加 `--watch` 的 `--actor` 或 `--pool` 走推荐页。指定里程碑时仍执行该项目配置的退出命令。

### 拆分已领取的任务

以 Cursor 已领取 DEV-001 为例。先按项目修改[子任务示例](templates/split.example.json)，为父任务保留真实的集成改动。用本次领取结果中的 `lease_id` 替换示例值。

~~~powershell
python $pool split DEV-001 --actor Cursor --lease-id "本次租约" --file ./children.json
python $pool claim-next --actor Cursor --pool dev
~~~

子任务继承任务池、里程碑和前置依赖。设计子任务需要各自的 Markdown 路径。父任务退回待领取，待全部子任务复核通过后重新领取并按原标准验收。每次重新领取都会更新租约，工作树和分支会增加 `.r2` 等后缀。执行 `submit`、`split`、`block` 或本人 `release` 时传 `--lease-id`，仅首次领取可省略。保留旧工作树中的未合入修改。

## 可选 MCP

```powershell
python -m pip install "mcp>=1.30,<3"
python "$skill/scripts/mcp_server.py"
```

在宿主注册同一解释器和脚本绝对路径，传输选择 stdio。调用时传 `repo_path` 指向目标仓库或当前工作树。已验证 SDK 1.30.0 与 2.0.0 的工具发现、初始化、领取和状态查询。CLI 和 MCP 共用同一引擎。

## 账号与本地存储

默认信任调用者填写的 `actor`。多人共用机器时，如果 PM 使用独立的系统登录账号，可以在 PM 自己的终端运行 `python $pool whoami`，把返回的 `account` 原样填入初始化配置的 `actor_accounts`，用实际值替换下面的示例。

~~~json
{
  "participants": ["My IDE"],
  "actor_accounts": {"PM": "MYPC\\project-owner"}
}
~~~

使用 `init --actor PM --config <配置文件>` 创建，或在已有项目中以 PM 身份配合 `--force` 和原项目名、模式设置。已有项目只添加绑定时，配置文件仅需 `actor_accounts`。绑定在 CLI 和 MCP 共用的引擎里生效。MCP 使用服务进程的有效账号。绑定 PM 后，修改配置也须显式使用对应账号的 PM 身份。请勿在配置中填写密码或令牌。

同一系统账号下的多个工具与人无法通过这项检查相互区分。它也无法防止有文件写权限的人直接改动脚本、配置或任务记录。共用账号时应在独立的受控环境复核重要合入。

本机文件锁只支持同一台机器的本地工作树。Windows 会拒绝识别到的网络锁路径。其他挂载、同步文件夹和 NAS 不能依赖这种检查保证互斥。

## 源码与分发

以 Git 中的脚本、测试和模板为准。`outputs/` 的 ZIP 与历史表格只用于交付，安装器按 `scripts/install_skill.py` 的文件清单从源码取文件。生成物、本机索引和缓存不纳入版本管理。

## 验证与边界

```powershell
python -m unittest discover -s tests -v
python -m unittest discover -s tests/runtime -v
```

第一条覆盖任务引擎与 CLI，第二条覆盖协作运行时；`tests/runtime` 不是包目录，默认发现不会递归进入，且其用例依赖从仓库根导入 `runtime` 包，不能靠补 `__init__.py` 合并。测试使用临时目录和真实 Git 工作树。集成测试用简短的本地命令验证流程，项目的业务测试、截图和验收结论仍由实际执行人及审查者负责。`actor` 是协作登记名，技能执行记录是可审查的声明。可选绑定只核对系统账号。工具不自动调用第三方技能、合并分支或删除工作树。

[技能操作说明](SKILL.md) · [设计与数据契约](docs/design/design.md) · [角色扩展](references/role-extension-guide.md) · [存量改造](references/brownfield-migration-guide.md)
