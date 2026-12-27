# 协作运行时（LanCollab Runtime）精细化工程目录与全量任务清单

- **依据规格书**：`v3.20`（唯一现行设计规范）。任务正文写清本任务必须落地的锁定规则；编码细节只要不改变设计第 16 节行为，可以由实现者处理。
- **开发原则**：
  1. 严格遵循三期交付路线（第一期：看得见 -> 第二期：叫得醒 -> 第三期：讲得清）。
  2. 所有任务拆解至**单个模块 / 单一闭环职责**，明确**目标文件路径**、**写入范围（`files_likely_touched`）**、**前置依赖（`depends_on`）**与**可验证验收标准（`acceptance_criteria`）**，可直接映射为 `LanCollabTaskPool` 的 `add-batch` 队列。
  3. 第一期必须能展示账本状态、窗口状态、待用户处理和事实摘要；第二期才打开送令、确认和挂起解锁。
  4. 运行时规则测试使用本仓库现有的 `unittest`。
  5. 运行时不新建第二套任务状态机，不直接读写 `.lan-collab/` 或旧池 `docs/tasks/` 下的 JSON，不调用任务池写命令，不调用 `baseline scan`、`baseline reconcile`、`migrate plan`、`migrate apply`、`status --verify-project`。
  6. 大模型只做观察辅助和进度说明。叫不叫醒由第 7、9 节规则裁决。送令文本只用第 8.3 节固定模板。

---

## 一、完整工程目录结构（含职责边界说明）

```text
<repo_root>/
├── runtime/                                 # 协作运行时主源码目录（与 task_pool.py 物理隔离）
│   ├── __init__.py
│   ├── __main__.py                          # 支持 `python -m runtime` 启动入口
│   ├── app.py                               # [进程控制] 管理员提权、DPI、单实例锁、锁屏休眠、5s 主循环、暂停继续、项目切换
│   ├── store.py                             # [存储引擎] 公共项目管理、project_id、按项目隔离 JSON/JSONL、密钥分离、日志轮转
│   ├── snapshot.py                          # [数据契约] 快照数据类、观察来源、实质内容 SHA-256 差异判定
│   ├── ledger.py                            # [账本只读] 定位 task_pool.py、第 4.1 节 CLI、截断熔断、租约、watch.ready 分类
│   ├── identity.py                          # [身份绑定] 预设分类、observable/bindable、冲突、路径与会话目录匹配
│   ├── windows.py                           # [Win32] 窗口枚举、进程识别、忙闲分层判定、15s 键鼠、出屏校验
│   ├── observe.py                           # [视觉读图] PrintWindow、四块裁剪与 chat_tail、哈希缓存、读图采信
│   ├── observe_tools.py                     # [补看与辅助] 第 3.3.3 节模型工具执行、权限网关、补看上限、视图恢复
│   ├── inject.py                            # [前台送令] 门禁、现场备份、置顶点击、固定模板、现场归还
│   ├── scheduler.py                         # [调度] 双状态对齐、待用户处理、叫醒优先级、180s 确认、holds
│   ├── analyst.py                           # [模型接口] OpenAI 兼容客户端、工具调用探测、事实摘要、第三期中文研判
│   └── ui/                                  # [PySide6]
│       ├── __init__.py
│       ├── main_window.py                   # 单页六分区主窗口
│       ├── tray.py                          # 托盘常驻、关闭主窗收到托盘、暂停/继续/退出、新增待办气泡
│       ├── project_dialog.py                # 项目登记、移除、未初始化提示、指定 task_pool.py
│       ├── settings_dialog.py               # 模型配置与当前项目 16 项权限
│       └── calibration_dialog.py            # 绑定、校准点击、提交快捷键
├── tests/runtime/                           # unittest，Mock Win32 与 CLI
│   ├── __init__.py
│   ├── helpers.py
│   ├── test_store_and_projects.py
│   ├── test_ledger_protocol.py
│   ├── test_identity_and_matching.py
│   ├── test_observe_and_tools.py
│   ├── test_window_state.py                 # 分层 WindowState 判定
│   ├── test_schedule_observe.py
│   ├── test_scheduler_and_holds.py
│   └── test_analyst_fallback.py
└── requirements-runtime.txt
```

## 二、阶段 0 与第一期开发任务清单

### 阶段 0：工程底座、存储与只读契约（Foundation）

| 任务编号 | 任务名称 | `files_likely_touched` | 详细实现内容 | 验收标准（`acceptance_criteria`） | `depends_on` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **RT-001** | 工程骨架与数据模型定义 | `runtime/__init__.py`<br>`runtime/__main__.py`<br>`runtime/snapshot.py`<br>`requirements-runtime.txt` | 定义 `WindowState`（`unsupported` / `absent` / `unbound` / `wrong_project` / `conflict` / `user_active` / `busy` / `awaiting_user` / `idle` / `unknown`）、`ScheduleState`（`observe` / `wake_work` / `wake_review` / `wake_architect` / `hold` / `ask_user`）、`ParticipantBinding`、`MemberSnapshot`、`PendingConfirmation`、`AskUserItem`、`GlobalSnapshot`。`ParticipantBinding` 含 `client_type`、`process_name`、`confirmed_project_path`、`title_hint`、`session_hint`、`input_focus`、`idle_signature`、`submit_shortcut`、`confirmed_at`；第一期 `idle_signature` 为 `null`。`PendingConfirmation` 含 `receipt_id`、`actor`、`hwnd`、`wake_type`、`target_task_ids`、`baseline_in_progress`、`baseline_open_count`、`sent_at`、`timeout_sec`（默认 180）。`wake_type` 含 `claim`、`resume`、`reclaim`、`merge`、`review`、`architect_batch`。视觉字段含 `current_folder`、`session_title`、`generating`、`awaiting_user`、`blocked_reason`、`composer_visible`、`evidence`、`confidence`。`MemberSnapshot` 同时保存窗口状态、账本 `watch` 字段、`observable` / `bindable`。`last-snapshot` 含视觉字段和观察来源，不含截图像素。实现忽略时间戳的 `Snapshot.content_hash()`。依赖声明使用 PySide6、Pillow。Python 3.9+。 | 1. 仅时间戳变化时 `content_hash()` 保持不变。<br>2. 任一成员状态、任务列表、待处理项、视觉字段或观察来源变化时哈希立即变更。<br>3. `PendingConfirmation` 能记录 `merge` / `reclaim`、`baseline_in_progress` 和送令时的 `open_count`。<br>4. `GlobalSnapshot` 不含密钥、剪贴板原文和截图像素。 | 无 |
| **RT-002** | 双层隔离存储与安全日志引擎 | `runtime/store.py` | 在 `%USERPROFILE%\.config\lan-collab-runtime\` 初始化公共块与项目目录。公共文件：`app.json`（`current_project_id`、轮询间隔默认 5s、OpenAI 兼容地址、观察模型名、说明模型名、默认 `task_pool.py` 路径、可选 Python 路径）、`secrets.json`（`api_key`，没有密钥时为空字符串）、`projects.json`（`project_id`、显示名、主库路径、最近打开时间）。`project_id` = 主库目录名小写短名 + `-` + 归一化绝对路径 SHA-1 前 12 位；路径转绝对路径、统一 `/`、去末尾分隔符、按 Windows 忽略大小写。每个 `projects/<project_id>/` 读写 `project.json`（主库路径、`permissions`、可选项目级 `task_pool.py`）、`bindings.json`、`holds.json`、`last-snapshot.json`、`receipts.jsonl`、`runtime.log`、`observe/`。`permissions` 默认值按第 8.2.3 节。日志 5MB×3 轮转，过滤密钥、剪贴板原文和截图内容。公共块不保存绑定、回执、挂起。运行时配置与技能 `%USERPROFILE%\.config\lan-collab-task-pool\participants.json` 分开，运行时不改技能个人默认名单。不写入业务仓库 `.lan-collab/`、`docs/queue/`、`docs/tasks/`。同一主库重复添加回到已有 `project_id`。切换项目只加载目标项目目录。移除项目只删运行时目录和登记项。启动后停在项目列表，`current_project_id` 只用于高亮。未初始化仓库可以登记。 | 1. 两个同名不同路径仓库生成不同 `project_id`，数据互不串写。<br>2. 移除项目后业务仓库 `.lan-collab/` 保持原样。<br>3. 日志、快照和界面数据中不出现 `api_key` 明文。<br>4. 同一主库再次添加时复用已有 `project_id`。<br>5. 新项目 `permissions` 与第 8.2.3 节默认值一致：观察四项为开，其余为关，Codex / VS Code 观察开、送令关。<br>6. 技能 `participants.json` 不被运行时改写。 | `RT-001` |
| **RT-003** | 任务池定位与只读 CLI 协议层 | `runtime/ledger.py` | 调用形式固定为 `<python> <task_pool.py> --repo <主库路径> <子命令>`。`--repo` 在子命令之前，主库用归一后路径，不把 `.worktrees/` 目录直接当主库。Python 默认用运行时解释器，用户可在 `app.json` 改路径。按第 4.2 节查找 `task_pool.py`：项目或公共显式路径 -> `.agents/skills`、`.cursor/skills`、`CODEX_HOME`/`codex`、OpenCode 配置目录、`.codebuddy/skills`、`.workbuddy/skills` 中的 `lan-collab-task-pool/scripts/task_pool.py` -> 当前主库 `scripts/task_pool.py` -> 都没有则停止调度并请用户指定。用 `git rev-parse --git-common-dir` 归一主库，用 `git worktree list --porcelain` 缓存合法工作树。串行调用且只调用：`team`、`status --human`、`status --summary`、`status --next --limit 100`、`participants` 中每个工具成员（含当时不可送令成员）的 `status --actor <成员> --watch`、`list --limit 100` 按 `next_offset` 翻页、`show <ID> --brief`。不对 PM 调用 `--watch`。`status --actor` 必须带 `--watch`。子进程 `CREATE_NO_WINDOW`、UTF-8、单次 15 秒超时；超时视为本周期账本读取失败。除 `status --human` 外成功输出为 JSON；失败时退出码非 0，stderr 为 `{"error":"..."}`，保留原始 `error` 文本。`team` 读取 `participants`、`roles`、各池 `members` / `approvers`、`merge_owner`，角色名以当前配置为准。`status --summary` 读取 `open_count`、`done_count`、`open_by_status`、`milestones`。`status --next` 读取 `next[]`、`skipped[]`、`next_count`、`skipped_count`、`limit`。`watch` 读取 `action`、`roles`、`ready[]`、`ready_count`、`wait`、`allowed`、`reason`、`text`。已初始化判定：存在 `.lan-collab/state/tasks.json` 或仅存在旧池 `docs/tasks/tasks.json`；旧池按 CLI 展示，不迁移不重建。实现截断检测、`snapshot_changed`、租约过期（`claimed_at` + `lease_hours`，模板默认 12 小时）、`watch.ready` 对 `resume` / `reclaim` / `claim` / `add_batch` / `merge` / `review` / `fix_notes` 的分类。`ready` 最多 5 条，真正条数看 `ready_count`；`ready_count > 5` 且已返回项没有 `fix_notes` 时，不能断定没有补说明事项。`add_batch` 不带任务编号。允许 `--watch` 在等待满足时清除该成员等待记录；有已就绪工作时即使登记了等待也按 `continue` 消费。观察循环不调用第 4.1 节以外的命令，不依赖 MCP。 | 1. 业务仓库没有 `scripts/task_pool.py` 时，能按第 4.2 节从技能目录定位，并先查 `.agents/skills`。<br>2. `next_count > len(next)`、`skipped_count > len(skipped)` 或 `snapshot_changed: true` 时标记本周期停止送令。<br>3. PM 不进入 `--watch`；观察循环只调用第 4.1 节命令；`--watch` 等待清除副作用按第 4.2 节接受。<br>4. `status --human` 按纯文本消费；`watch.ready` 能区分 `add_batch`、`merge`、`reclaim`。<br>5. CLI 失败时保留原始 `error` 文本；单次超过 15 秒标记本周期账本读取失败。<br>6. 查找全部失败时停止调度，并给出需要用户指定路径的结果。 | `RT-002` |
| **RT-004** | 阶段 0 核心规则单元测试 | `tests/runtime/helpers.py`<br>`tests/runtime/test_store_and_projects.py`<br>`tests/runtime/test_ledger_protocol.py` | 用 `unittest` 覆盖：`project_id` 归一与同名路径隔离、权限默认值、多项目隔离、重复添加复用、移除不碰业务仓库、密钥不进日志、技能目录查找顺序、显式路径优先、找不到脚本停止调度、`--repo` 在子命令前、截断熔断、`snapshot_changed`、PM 豁免 `--watch`、`--watch` 必带、`watch.ready` 分类与 `ready_count`、租约过期、旧池识别、CLI 错误文本、15 秒超时。 | `python -m unittest discover -s tests/runtime -v` 中本阶段用例全部通过。 | `RT-003` |

---

### 第一期：看得见（Window Observation & UI MVP）

| 任务编号 | 任务名称 | `files_likely_touched` | 详细实现内容 | 验收标准（`acceptance_criteria`） | `depends_on` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **RT-101** | 参与者身份分类与项目匹配引擎 | `runtime/identity.py` | 登记名大小写不敏感，按第 6.2 节预设：`Cursor`→`cursor`；`CodeBuddy` / `CodeBuddy CN`→`codebuddy`；`WorkBuddy`→`workbuddy`；`WorkBuddy AI` / `WorkBuddyAI`→`workbuddy_ai`；`OpenCode`→`opencode`；`Codex`→`codex`；`VS Code` / `VSCode` / `VS Code Agent`→`vscode_agent`。不在表中的名字在指定客户端前为 `client_type=none`、`observable=false`、`bindable=false`、窗口 `unsupported`；指定后、确认窗口前为 `unbound`。`PM` 为 `unsupported`。第 6.1 节默认可观察客户端 `observable=true`。`observe_codex` / `observe_vscode_agent` 关闭后，对应成员不再观察。默认可送令客户端完成绑定后 `bindable=true`。Codex 与 VS Code 只有打开对应送令权限并完成绑定后才 `bindable=true`。冲突按参与者计算：同一参与者匹配到多个同项目窗口为 `conflict`。同一当周期 `HWND` 不能绑给两名成员。每个周期重新枚举并解析 `HWND`。按第 6.3 节匹配：先归一主库和全部工作树完整路径并统计目录基名；能解析完整路径时，只有等于主库或任一工作树才算匹配，否则 `wrong_project`；完整路径比较前归一绝对路径、忽略大小写和末尾分隔符。只能解析目录名时：该目录名在本任务池只出现一次且用户已绑定，允许继续忙闲观察，仍不等于解析出完整路径；目录名对应多个合法路径，或本机另有同名目录窗口，记 `unknown`；目录名不在集合中记 `wrong_project`。会话标题和顶栏项目名不能代替左侧选中文件夹，也不能代替完整路径。看不清当前会话记 `unknown`。 | 1. `WorkBuddy`、`WorkBuddy AI`、`CodeBuddy CN` 按进程和安装路径独立，标题里的 WorkBuddy 字样不能把 CodeBuddy 认成 WorkBuddy。<br>2. 自定义名指定客户端前为 `unsupported`，指定后未绑定前为 `unbound`。<br>3. 同一参与者匹配到 2 个同项目窗口时输出 `conflict`；同一 `HWND` 不能绑两名成员。<br>4. 完整路径指向其他仓库为 `wrong_project`；唯一目录名且已绑定允许继续观察；同名目录冲突为 `unknown`。<br>5. 关闭 `observe_codex` 或 `observe_vscode_agent` 后，对应成员不再做窗口观察。 | `RT-003` |
| **RT-102** | Win32 窗口枚举与进程特征探测器 | `runtime/windows.py` | 每个周期重新遍历顶层窗口。只保留 `IsWindowVisible` 为真且标题非空的窗口；忽略面积明显过小的辅助窗。进程 `MainWindowTitle` 不能代替这次枚举。用 `GetWindowThreadProcessId`、`OpenProcess`、`QueryFullProcessImageNameW` 读进程文件名和完整路径；`AccessDenied` 记 `unknown`。按第 6.1 节识别：Cursor `Cursor.exe`，可见主窗口标题 `Grok Build <版本>`，类名 `Chrome_WidgetWin_1`，当前会话窗口也按这一条，不另立 Grok 客户端；CodeBuddy `CodeBuddy CN.exe`，Win32 标题 `Agents`；WorkBuddy `WorkBuddy.exe`；WorkBuddy AI `WorkBuddyAI.exe`；OpenCode 只认 `opencode-desktop.exe`，标题 `OpenCode`，类名 `RuneWindow`，忽略不可见的 `Rune Event Target`；Codex `ChatGPT.exe`，同时核对产品名 `Codex` 和安装路径，不能按标题认成普通 ChatGPT；VS Code `Code.exe` 且标题为 `智能体`。`cmd.exe`、`OpenCode.exe`、`CodeBuddy.exe`、`WindowsTerminal.exe`、`pwsh.exe`、`opencode-cli.exe`、开始菜单 `Grok Bot` 都不是识别对象。检测 `IsIconic` 与 `GetLastInputInfo`。校验客户区、校准点和发送钮是否落在可见屏幕内。提权后仍读不到或激活不了目标窗口时记 `unknown`。第一期不自动拉起未打开的 IDE。WorkBuddy / WorkBuddy AI 实窗未测时仍按通用路径观察。 | 1. 能按第 6.1 节区分上述客户端。Windows Terminal、`pwsh.exe`、OpenCode 终端、VS Code 欢迎页和普通编辑器都排除在目标窗口之外。<br>2. `AccessDenied`、最小化窗口，以及提权后仍读不到的窗口，都返回 `unknown`。<br>3. 键鼠 15 秒内有输入时记录整机未空闲。<br>4. 校准点或发送钮出屏时标记本周期不可送令，观察仍可继续。 | `RT-101` |
| **RT-103** | OpenAI 兼容模型客户端与事实摘要 | `runtime/analyst.py` | 调用 OpenAI 兼容 Chat Completions。地址可本机可远程。密钥为空时不发 `Authorization` 头。观察读图和进度说明默认同址；说明模型名为空时与观察模型共用。读图超时 20s，说明超时 15s。探测观察模型是否支持读图和工具调用；接口拒绝工具调用视为不支持，只截当前屏。读图输入只含当前项目已绑定窗口局部截图，不传密钥、剪贴板原文和无关窗口。输出只接受第 8.2.1 节字段。模型不能调用未打开工具，不能任意点击输入，不能直接送令，不能改任务状态，不能推断任务已做完，不能建议跳过绑定校准和项目核对，不能决定叫不叫醒。第一、二期按第 10.2 节从脱敏快照生成事实摘要，包含视觉模型读到的当前文件夹和阻塞文字。未配置地址或观察模型名时，向主循环返回“先完成模型配置”。 | 1. 本地无密钥接口与带密钥远程接口都能调用。<br>2. 网络超时或接口报错时主循环不崩溃。<br>3. 观察模型不支持工具调用时，只截当前屏，看不清记 `unknown`。<br>4. 事实摘要含当前文件夹和阻塞文字，且不含密钥和截图像素。<br>5. 说明模型名为空时使用观察模型。 | `RT-002` |
| **RT-104** | 局部截图裁剪与异步视觉读图引擎 | `runtime/observe.py` | 对已绑定且未最小化的桌面窗口调用 `PrintWindow(hwnd, hdc, 2)`。被挡住时仍截目标窗口自己的画面。截图失败、全黑或面积异常记 `unknown`。`PrintWindow` 能画出屏幕外区域时观察继续。OCR 不做观察主路径。按客户区比例裁剪并写入该项目 `observe/`，只保留当前观察结果：`sidebar` 左侧 0%–28% 宽、标题栏以下到底；`header` 28%–100% 宽、标题栏以下再取 12% 高；`composer` 以校准点为中心、左右各 22% 宽、上下各 48 物理像素；`banner` 紧贴 `composer` 上方、高度 14%；`chat_tail` 仅补看时使用，取会话区底部 35% 高。先把四块局部图交给视觉模型；不够时才送 `chat_tail` 或整窗图。返回 JSON 字段固定；`generating`、`awaiting_user`、`composer_visible` 只能是布尔值；`confidence` 为 0 到 1。结论必须能在 `evidence` 指出画面文字或控件。`confidence < 0.80` 或 `evidence` 为空记 `unknown`。目录名按第 6.3 节处理。会话标题出现另一个项目名时，仍以左侧选中文件夹为准。四块局部图 SHA-256 都没变则复用上一周期结果。单次读图超过 20 秒视为失败。读图在后台进行；本周期尚无新结果时沿用上一周期，没有上一周期则记 `unknown`。模型超时或看不清记 `unknown`，观察循环不停。识别 Cursor「思考中」和方块停止钮、VS Code 输入框右上角持续圆形进度、CodeBuddy 额度错误和「重试」、Codex 额度用尽、`添加额度`、`帮我批准`。截图不进业务仓库，不写进 `runtime.log`。 | 1. 画面未变化时不重复请求视觉模型。<br>2. 置信度低于 `0.80` 或 `evidence` 为空时返回 `unknown`。<br>3. 后台读图不阻塞 5 秒主循环。<br>4. 截图失败或全黑时记 `unknown`，读图字段包含 `session_title`。<br>5. 裁剪比例与第 8.2.1 节一致；`observe/` 只留当前局部截图。 | `RT-102`<br>`RT-103` |
| **RT-111** | 分层窗口状态判定 | `runtime/windows.py`<br>`runtime/observe.py`<br>`runtime/identity.py` | 每个周期按绑定找回窗口后，按第 8.2 节顺序判定，命中即返回：找不到窗口为 `absent`；最小化为 `unknown`，是否先还原只看 `restore_window`；键鼠不足 15 秒或用户正在操作目标窗口为 `user_active`；能给出完整路径时按第 6.3 节判定；截图读图取得当前文件夹、忙闲、审批和额度；当前会话不属于本项目为 `wrong_project`，看不清为 `unknown`；命中 `Allow`、`允许`、`Run command`、`Approve`、`Accept`、`确认执行`、`帮我批准` 为 `awaiting_user`；命中失败重试、额度用尽或 `添加额度` 且不能确认已恢复输入时为 `unknown` 并提示用户；CodeBuddy「允许完全访问」不单独当成审批弹窗。只有明确看到停止钮、「思考中 / Generating / Running」或 VS Code 持续进度指示才返回 `busy`。只有确认输入就绪、当前会话属于本项目、且没有失败重试条或额度阻断时才返回 `idle`。裁剪区越界、特征丢失、模型看不清、模型说空闲但给不出画面依据、读图失败，都返回 `unknown`。UIA 仅作补充，读不到控件名时不得据此判 `idle`。发送钮出屏时仍可观察。OpenCode 终端和 Windows Terminal 不进入观察。`observable=false` 的成员窗口状态固定 `unsupported`。`unknown` 按不可送令处理。 | 1. 第 8.2 节 8 步按顺序判定，矛盾或无法确认时返回 `unknown`。<br>2. 审批条集合能判 `awaiting_user`；CodeBuddy「允许完全访问」单独出现时不因此判审批。<br>3. 额度条、重试条且不能确认可继续输入时返回 `unknown`。<br>4. 模型无画面依据、UIA 读不到控件、截图失败时都不能判 `idle`。<br>5. VS Code 持续进度指示时不能判 `idle`。 | `RT-101`<br>`RT-104` |
| **RT-105** | 视觉补看工具与项目权限网关 | `runtime/observe_tools.py` | 实现第 3.3.3 节工具：`capture_window`、`crop_region`、`read_vision`、`scroll_pane`、`expand_folded`、`restore_view`、`switch_session`、`restore_window`、`move_onscreen`、`click_retry`、`click_approve`、`scroll_file_tree`、`read_ledger_snapshot`。不提供任意 `click` / `type` / `send` / `run_pool_write`。`auto_send`、`wake_architect_batch`、`send_codex`、`send_vscode_agent` 是调度开关，不是模型工具。只有当前观察仍是 `unknown` 且原因是当前屏看不全时才开放补看工具；已经看清就不再滚。模型不支持工具调用时只截当前屏，运行时不自行补滚；当前屏已看清因此本轮不请求工具，不算不支持。键鼠不足 15 秒或用户正在操作该窗口时不滚不展开，保持 `unknown`。每窗口每轮最多补滚或展开 3 次；`scroll_pane` 固定 3 格；滚动落点必须在对应栏内；点偏到会话项立即停止并记 `unknown`。左侧只滚不点会话；只允许展开 `+N more workspaces` 或「展开显示」；会话区只滚到底部；输入区被挤出时重裁输入区、发送钮、提示条；顶栏截断时重裁顶栏，不点芯片下拉。每次动作后重新截图并重新读图。本轮结束、失败或用户夺回操作时都调用 `restore_view`；恢复失败提示「观察后侧栏位置可能已变化」。模型每次调用必须说明当前屏缺什么。工具名、原因和前后截图记入该项目观察记录，画面内容不写入 `runtime.log`。未打开的工具即使被点名也拒绝。`switch_session` 点完必须再核对本项目选中项。`restore_window` 只还原该成员已确认窗口，还原后重新观察。`move_onscreen` 只移动已绑定窗口，移动后重新检查校准。`click_retry` 仅在画面明确是失败重试时点击，同一窗口两次至少间隔 30 秒。`click_approve` 只处理当前审批条，不点合并、删除、提交。`scroll_file_tree` 只作旁证，不能单独证明完整路径。`read_ledger_snapshot` 只读当前快照。权限关闭后下一周期停止调用。默认权限按第 8.2.3 节。 | 1. 未打开的工具被拒绝执行。<br>2. 单轮补滚或展开超过 3 次后停止并记 `unknown`。<br>3. 补看结束或用户移动鼠标时调用 `restore_view`。<br>4. 当前结果已看清，或键鼠未空闲满 15 秒时，不执行补滚。<br>5. 默认权限与第 8.2.3 节一致。<br>6. 观察记录含工具名和原因，`runtime.log` 不含截图内容。 | `RT-111` |
| **RT-110** | 第一期账本对齐、待用户处理与事实摘要组装 | `runtime/scheduler.py` | 第一期实现双状态对齐。对每个工具成员展示 `watch.text`、`wait`、`allowed`。`continue` 时：含 `resume` / `reclaim` / `claim` 表示账本具备开工条件；含 `merge` 表示先合入；仅含 `review` 不触发开工，复核由 `--next` 点名驱动；含 `add_batch` 且不含 `resume` / `reclaim` / `fix_notes` 时编排者应先补队列，即使同时还有 `claim`；含 `fix_notes` 转入待用户处理，同时出现 `add_batch` 时仍先处理补说明；未知动作转入待用户处理。`waiting` 展示 `waiting_for`、`waiting_on`、`resume_when`。`blocked` 转入待用户处理并展示 `reason`。账本忙碌与窗口忙碌同时展示。租约到期只提示可回收，不代调 `reclaim`。执行循环停住、编排循环停住、复核积压都要写明原因；阶段关闭仍由用户决定。按第 7.3 节计算展示状态。第一期只展示对齐结果，送令留到第二期。收集第 7.3 节全部待用户处理事项：窗口 `conflict` / `unbound` / `wrong_project` / `unknown` / `absent` 且该成员有就绪工作；账本 `blocked` 或任务 `status=blocked`；`fix_notes`；尚未 `wait --clear` 的 `until=user`；第二期才出现的叫醒超时失败；`next` 指向 PM 或当时仍不可送令成员；单工具项目需用户亲自复核；两工具项目独立 QA 审批落到 PM；没有初始提交；空队列且编排者 `ready` 含 `add_batch`；仓库尚未初始化任务池；额度失败、添加额度或其他读图阻塞条。复核人以当前项目 `team` 和 `--next` 点名为准。成员没有就绪工作、窗口只是 `unknown` 或 `absent` 时保持 `observe`，界面仍展示原因。待用户处理不取消其他成员已经安全的候选。把双状态、待办和事实摘要交给快照。锁屏唤醒后的首个周期只观察。 | 1. 不可送令成员仍显示账本状态；可观察成员同时显示窗口状态。<br>2. 第 7.3 节列出的待用户处理事项能进入列表，界面同时能展示 `watch.text`、`wait`、`allowed`。<br>3. 第一期成员具备叫醒条件时，界面展示原因，送令留到第二期。<br>4. 空队列且编排者 `watch` 含 `add_batch` 时，提示阶段关闭仍由用户决定。<br>5. 租约过期只提示可回收。 | `RT-003`<br>`RT-105` |
| **RT-106** | 进程入口、提权与单实例调度主循环 | `runtime/app.py` | 启动首行 `SetProcessDpiAwareness(2)`，窗口矩形和后续鼠标模拟使用同一物理像素坐标系。每次启动请求管理员权限，拒绝则退出。命名互斥锁 `Global\LanCollabRuntimeMutex`，已有实例则激活原窗口并退出。监听 `WM_WTSSESSION_CHANGE` / `WM_POWERBROADCAST`。5 秒周期，`threading.Lock` 防止重入。主循环按第 9 节执行：未打开项目只显示列表，不读账本，不观察窗口；用户暂停时只刷新账本和界面，不观察、不补滚；锁屏或休眠恢复后的首个周期做完整观察并跳过送令；未初始化任务池时只展示登记信息，不调用成员 `watch`；按第 4.1 节读账本；截断或 `snapshot_changed` 时本周期不送令并只刷新界面，下一周期重读；清理过期 `holds`；已配置模型地址和观察模型名后才观察已绑定窗口，密钥可空；生成不可变快照；计算调度状态；第一期没有送令路径，`auto_send` 保持锁定关闭。快照实质变化或新增 `ask_user` 时更新说明；新增待办发托盘气泡。未暂停时键鼠未空闲满 15 秒只挡住本周期送令。打开项目后默认继续。暂停状态只记在当前进程，重启后回到继续。切换项目时停止当前观察和送令，丢弃内存确认且不补送，保存当前项目再加载目标项目。崩溃重启后恢复配置，仍先显示项目列表；再次点开项目后按进程和已确认路径重新找窗口，不按旧回执补发。`status --human` 只在账本摘要变化、打开项目或手动刷新时重取。不把 `status --human` 的文件列举结果写回仓库。 | 1. 拒绝管理员提权后直接退出。<br>2. 启动第二个实例自动激活已有窗口。<br>3. 点击“暂停”后停止窗口截图、读图与补滚，账本继续刷新；点击“继续”恢复。<br>4. 未配好模型地址或观察模型名时不开始窗口观察，账本和成员列表仍可展示。<br>5. 未初始化项目不调用成员 `watch`。<br>6. 重启后先停在项目列表，不按旧回执补发。 | `RT-003`<br>`RT-110` |
| **RT-107** | PySide6 单页六分区主界面与系统托盘 | `runtime/ui/main_window.py`<br>`runtime/ui/tray.py`<br>`runtime/ui/project_dialog.py`<br>`runtime/ui/settings_dialog.py` | 界面与观察循环同进程，主技术 PySide6。启动停留在项目列表，不自动打开上次项目，一次只运行一个项目。六分区固定：左侧项目列表，顶部控制栏，中上阶段结论，中部成员矩阵，中下队列概览，右侧待用户处理和进度说明。阶段结论原样展示最近一次 `status --human`，并展示 `status --summary` 的未结 / 完成计数。成员表为 `participants` + `PM`，每行至少包括登记名、角色、客户端类型、绑定窗口、`observable` / `bindable`、窗口状态、账本状态，并展示 `watch.text`、`wait`、`allowed`；不可送令成员标明原因。队列概览分页展示待领取、进行中、待复核任务，以及 `--next` 的 `skipped` 原因。右侧置顶待用户处理列表，每条旁提供「已处理，允许再试」；第一、二期说明区展示事实摘要；点成员后显示该成员最近局部截图和读图字段。项目管理支持添加、打开、移除；未初始化标明「尚未初始化」。控制栏包含项目管理、指定 `task_pool.py`、模型配置、绑定与坐标校准、手动刷新、允许自动送令、暂停/继续、辅助权限。手动刷新立即重读账本；未暂停时同时重读窗口。第一期 `auto_send` 保持锁定关闭。模型配置填写地址、观察模型名、说明模型名，密钥可选。辅助权限列出第 8.2.3 节全部 16 项；打开高风险开关时写明会动哪个窗口、可能造成什么后果；关闭后下一周期停止调用；只作用于当前项目。底部状态栏显示当前项目、自动送令状态和是否处于用户暂停。CLI 失败时展示原始 `error` 文本。找不到 `task_pool.py` 时可手动指定。关闭主窗口收到托盘，进程继续运行；托盘菜单提供暂停、继续和退出。新增待办发气泡并写入主界面列表。切换项目停止当前观察并加载目标项目数据。界面进度以账本为准，截图只作观察附件。 | 1. 启动后先选项目再开始观察，一次仅运行一个项目。<br>2. 成员表完整展示第 11 节要求的列、双维度状态及不可送令原因。<br>3. 新增待处理事项时触发托盘气泡，并写入主界面列表。<br>4. 自动查找失败时可手动指定 `task_pool.py`；手动刷新会重读账本，未暂停时同时重读窗口。<br>5. 关闭主窗口后进程仍在托盘运行，未暂停时观察继续。<br>6. 阶段结论区展示 `status --human` 原文和未结 / 完成计数；CLI 失败展示原始 `error`。<br>7. 待用户处理列表每条旁有「已处理，允许再试」。 | `RT-106` |
| **RT-108** | 交互式窗口绑定与坐标校准向导 | `runtime/ui/calibration_dialog.py`<br>`runtime/identity.py`<br>`runtime/store.py` | 成员旁提供绑定与校准。自定义名必须先指定客户端。列出第 6.1 节候选窗口。若该窗口同时开着多个项目，用户须先在客户端里选中当前任务池对应会话，再确认绑定。置顶目标窗口后，用临时 `WH_MOUSE_LL` 捕获用户左键点击中间会话栏底部输入框内部空白处，ESC 取消。点击必须落在目标窗口客户区内，再保存 `offset_x_ratio = (click_x - rect.left) / rect.width` 和 `offset_y_from_bottom = rect.bottom - click_y`。同时保存完整项目路径、进程名、客户端类型、`title_hint`、`session_hint`、校准参数和提交快捷键。提交快捷键为 `enter` 或 `ctrl+enter`，默认 `enter`。绑定键使用 `team.participants` 里的登记名，大小写与任务池保存的名字一致。`HWND` 不写入 `bindings.json`。第一期绑定必须完成校准点击；`idle_signature` 保持 `null`。不提供终端模式。OpenCode 只按桌面端窗口校准。 | 1. 校准点击落在窗口外时提示重选。<br>2. `bindings.json` 持久化相对坐标、完整项目路径、进程名、客户端类型、会话提示和提交快捷键，且不含 `HWND`。<br>3. 绑定键大小写与 `team.participants` 一致。<br>4. 重启后打开项目，能按进程和已确认路径重新找回已绑定窗口。<br>5. 未完成校准点击时，该成员保持未完成绑定。 | `RT-107` |
| **RT-109** | 第一期规则与观察模块单元测试 | `tests/runtime/test_identity_and_matching.py`<br>`tests/runtime/test_observe_and_tools.py`<br>`tests/runtime/test_window_state.py`<br>`tests/runtime/test_schedule_observe.py`<br>`tests/runtime/test_vision_and_identity.py` | 用 `unittest` 覆盖第 13 节要求的第一期规则：成员分类与别名、`observable` / `bindable`、自定义名流转、冲突与同窗双绑、完整路径匹配、唯一目录名、同名目录 `unknown`、视觉置信度、无 `evidence`、模型无依据不得判 `idle`、审批条、额度条、CodeBuddy「允许完全访问」、补看 3 次上限、权限默认值、未打开工具拒绝、看清后不补滚、键鼠未空闲不补滚、用户键鼠活动、第一期 `ask_user` 全类收集、事实摘要、未初始化不调 `watch`。窗口枚举、截图读图、补滚恢复用手工验收。 | 1. 第一期全部规则单测通过。<br>2. 手工完成第 13 节第一期 7 项验收。<br>3. WorkBuddy 或 WorkBuddy AI 当时未打开，不阻塞第一期验收；一旦打开，读不清显示 `unknown`。 | `RT-108` |

## 三、第二期与第三期开发任务清单

### 第二期：叫得醒（Controlled Injection & Confirmation）

| 任务编号 | 任务名称 | `files_likely_touched` | 详细实现内容 | 验收标准（`acceptance_criteria`） | `depends_on` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **RT-201** | 安全前台送令与现场归还引擎 | `runtime/inject.py`<br>`tests/runtime/test_inject.py` | 目标窗口必须是当周期有效句柄且未最小化。前置复核全部满足才送令：`auto_send` 开、当前未暂停、整机键鼠空闲 `>=15s`、目标成员 `bindable=true`、窗口仍为 `idle` 且项目匹配、校准点和发送钮落在可见屏幕内。窗口已最小化时，只有打开 `restore_window` 才允许先还原再送令。先确认当前会话属于本项目，再按第 6.4 节校准点送令。备份 `prev_hwnd` 和文本剪贴板；非文本跳过备份，允许覆盖，结束后不恢复非文本。`AttachThreadInput` 置顶后解除关联。核对 `GetForegroundWindow()` 仍是目标窗口，失败则中止。按当前窗口矩形还原校准坐标并左键点击输入框。发送 `WM_IME_CONTROL` 尽量切到英文。再次检查前台仍是目标窗口且鼠标未被移动；用户此时移动鼠标立即中止并进入用户暂停。写入固定模板后 `Ctrl+V`，延时 150ms 发送该成员保存的快捷键。三类模板必须使用第 8.3 节原文，只替换登记名：开工模板覆盖 `claim` / `resume` / `reclaim`；复核模板覆盖 `merge` / `review`；编排入池模板仅在 `wake_architect_batch` 打开时使用。延时 200ms 后，原先是文本则恢复剪贴板，再尝试归还 `prev_hwnd`，并追加 `receipts.jsonl`。焦点没进输入框、粘贴后窗口内容无变化，记失败并询问用户，不自动连发。剪贴板原文不写日志；恢复失败只记错误码。送令中途夺回前台，本周期作废，不记成功，进入用户暂停。 | 1. 送令文本与第 8.3 节三类固定模板一致，并填入准确登记名。<br>2. 门禁任一项不满足时不送令，包括 `bindable=false`、项目不匹配、发送钮出屏。<br>3. 送令中途用户移动鼠标或抢焦点时立即作废并进入用户暂停。<br>4. 送令失败后询问用户，不自动连发。<br>5. 剪贴板原文不写入日志；非文本剪贴板被覆盖后不恢复非文本内容。 | `RT-109` |
| **RT-202** | 叫醒裁决、非阻塞 180s 确认与挂起 | `runtime/scheduler.py`<br>`runtime/observe_tools.py` | 在第一期对齐结果上启用送令候选。`wake_work`：`bindable=true`、窗口 `idle`、`watch` 有 `resume` / `reclaim` / `claim`、关联任务不在 `holds.json`。仅可观察、不可送令的成员即使窗口 `idle` 也不进入候选。`wake_review`：`bindable=true`、窗口 `idle`、`--next` 点名该成员执行 `merge` 或 `review`、该成员不是该任务 `owner`、不在 `holds.json`。`wake_architect`：`bindable=true`、窗口 `idle`、编排者 `watch` 含 `add_batch` 且不含 `resume` / `reclaim` / `fix_notes`、`wake_architect_batch` 打开、该编排者不在入池挂起中。编排者没有续做项时，即使还有可领取任务也先入池。`holds.json` 中的任务或 `architect-batch` 不再自动叫醒。四梯队优先级：续做 `resume` / `reclaim` > 编排入池 > 新领取 `claim` > 合入 / 复核且 `merge` 先于 `review`。同梯队先看 `--next` 排位，再按 `participants` 顺序。单周期至多叫醒 1 窗。全局闸门：`auto_send` 开、未暂停、键鼠空闲满 15 秒、无未完成确认、第 4.2 节门禁通过。确认期 180 秒跨周期跟踪，确认结束前禁止第二次送令。新领取必须以账本 `in_progress` 相对 `baseline_in_progress` 新增为准，窗口变 `busy` 不算成功。续做 / `reclaim`：原有 `in_progress` 出现新提交、等待、阻塞或租约更新，或窗口离开 `idle` 进入 `busy` / `awaiting_user`；续做后改去 `wait` 也算生效。`merge` / `review`：`--next` 从 `merge` 变为 `review`，或任务离开 `in_review`，或窗口离开 `idle`。编排入池：`open_count` 大于 `baseline_open_count`，或窗口离开 `idle`。窗口开始生成只证明叫醒生效，不证明任务已提交或已复核。超时后清除确认，成员置为 `ask_user`；有任务编号则写入 `holds.json`，编排入池用 `architect-batch`。用户点「已处理，允许再试」前不自动重试。任务状态不再等于 `ledger_status_at_hold` 时自动清除挂起；`architect-batch` 在 `open_count > 0` 后自动清除。`click_retry` 点完进入第 8.4 节确认。锁屏唤醒首周期不送令。待用户处理不取消其他成员已经安全的叫醒。提示阶段关闭由用户决定时，若 `wake_architect_batch` 已打开且编排者含 `add_batch`，该编排者仍可进入 `wake_architect`；用户正在操作整机时除外。同一窗口同一时刻只允许一次未完成送令。 | 1. 多人就绪时单周期只叫醒 1 个最高优窗口，顺序符合第 9 节。<br>2. 新领取以账本出现新的 `in_progress` 为准；窗口单独变 `busy` 时确认仍继续。<br>3. `merge` 在 `--next` 变为 `review` 后可判定叫醒生效。<br>4. 超时写入 `holds.json` 并进入待用户处理；用户点「已处理，允许再试」前不重复叫醒。<br>5. 任务状态变化后自动解除挂起；`architect-batch` 在出现未结任务后清除。<br>6. 复核只叫醒 `--next` 点名且不是该任务 `owner` 的成员。<br>7. `click_retry` 成功点击后进入 180 秒确认。 | `RT-201` |
| **RT-203** | 第二期界面联动与挂起解锁交互 | `runtime/ui/main_window.py`<br>`runtime/ui/settings_dialog.py`<br>`runtime/ui/tray.py` | 开放 `auto_send`、`wake_architect_batch`、`send_codex`、`send_vscode_agent`。默认 `auto_send` 关闭，必须由用户打开。打开高风险开关时写明窗口和后果。Codex 与 VS Code 打开对应送令权限并完成绑定后才可送令。顶部控制栏的「允许自动送令」对应 `auto_send`。状态栏显示当前项目、自动送令状态、用户暂停；并显示运行中 / 键鼠避让中 / 180s 确认等待中。待用户处理列表每条旁提供「已处理，允许再试」，点击后移除 `holds.json` 对应项。空队列且编排者 `watch` 含 `add_batch` 时提示阶段关闭仍由用户决定。下一步落到不可送令成员时进入第 7.3 节列表，其他可送令成员仍可被叫醒。托盘在第二期继续提供暂停、继续、退出。 | 1. 默认 `auto_send` 关闭，手动打开后方可执行送令。<br>2. 点击「已处理，允许再试」后，下一周期可重新评估该任务或该次入池。<br>3. 打开 `wake_architect_batch` 后，编排者无续做项时可被叫醒入池。<br>4. 打开 `send_codex` 或 `send_vscode_agent` 并完成绑定后，对应成员才变为可送令。<br>5. 状态栏能区分运行中、键鼠避让、确认等待和用户暂停。 | `RT-202` |
| **RT-204** | 第二期调度与确认规则单元测试 | `tests/runtime/test_scheduler_and_holds.py` | 用 `unittest` 覆盖：四梯队优先级与平局、`claim` / `resume` / `reclaim` / `merge` / `review` / 入池确认、新领取不能只靠窗口变忙、`merge` 变为 `review`、180 秒超时挂起、超时进入 `ask_user`、`holds.json` 自动失效、`architect-batch` 清除、复核人不是 `owner`、待办不取消其他叫醒、截断与 `snapshot_changed` 不送令、锁屏唤醒首周期不送令、未暂停时键鼠活跃只挡送令、用户暂停拦截、`click_retry` 后进入确认。前台送令用手工验收。 | 1. 第二期全部规则单测通过。<br>2. 手工完成第 13 节第二期 8 项验收。 | `RT-203` |

### 第三期：讲得清（LLM Progress Analyst）

| 任务编号 | 任务名称 | `files_likely_touched` | 详细实现内容 | 验收标准（`acceptance_criteria`） | `depends_on` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **RT-301** | 异步中文进度研判与故障降级 | `runtime/analyst.py`<br>`runtime/ui/main_window.py` | 当 `Snapshot.content_hash()` 实质变化或新增 `ask_user` 时，后台组装脱敏快照，只传 Snapshot JSON，不传 API Key、剪贴板原文和截图像素，调用说明模型，超时 15 秒。System Prompt 固定要求：只根据快照事实用中文总结；不得输出可直接复制执行的终端修改命令；不得把窗口开始生成等同于任务已完成或已复核通过；按技能口径说明编排队列是否还在补任务、执行者手里是否还有可做任务、复核是否只是旁路等待；固定输出 `【当前阶段】`、`【成员动态】`、`【调度与未唤醒原因】`、`【需您决定的事项】`。超时、报错或未配置时回退事实摘要，并标注「模型分析暂不可用」。分析失败和观察读图失败都不触发送令。观察与送令主循环不受说明请求影响。 | 1. 分析文本中的任务状态都能在快照中找到依据，且不含可执行修改命令。<br>2. 说明模型不可用时，观察与送令不受影响，说明区降级为事实摘要并标注暂不可用。<br>3. 分析失败或读图失败都不触发送令。 | `RT-204` |
| **RT-302** | 第三期分析降级单测与全量集成验收 | `tests/runtime/test_analyst_fallback.py`<br>`tests/runtime/test_e2e_fallback.py` | 用 `unittest` 验证说明模型脱敏输入、超时降级、未配置降级、Prompt 四段结构和禁止修改命令。执行第一至三期全量单测，并按第 13 节做端到端手工联调。全量规则测试至少覆盖：成员分类、`observable` / `bindable`、技能目录查找、项目匹配、`watch.ready`、`snapshot_changed`、叫醒优先级、确认结果、`holds.json`、用户活动、模型无依据不得判 `idle`、权限默认值、未打开工具被拒绝、补看次数上限。 | 1. 全部单元测试通过。<br>2. 满足 `v3.20` 第 13 节三期全部验收标准。<br>3. 三期都完成后，主循环、界面、观察、送令、确认和说明按设计第 16 节锁定值工作。 | `RT-301` |

---

## 四、任务依赖与并行执行路径图

```mermaid
flowchart TD
  RT001[RT-001 骨架与快照模型] --> RT002[RT-002 隔离存储引擎]
  RT002 --> RT003[RT-003 只读CLI协议]
  RT002 --> RT103[RT-103 模型客户端与事实摘要]
  RT003 --> RT004[RT-004 阶段0单测]
  RT003 --> RT101[RT-101 身份与路径匹配]
  RT101 --> RT102[RT-102 Win32窗口探测]
  RT102 --> RT104[RT-104 截图与视觉读图]
  RT103 --> RT104
  RT101 --> RT111[RT-111 分层窗口状态判定]
  RT104 --> RT111
  RT111 --> RT105[RT-105 补看工具与权限]
  RT003 --> RT110[RT-110 第一期对齐与待办]
  RT105 --> RT110
  RT110 --> RT106[RT-106 主循环与提权锁]
  RT106 --> RT107[RT-107 PySide6主界面]
  RT107 --> RT108[RT-108 绑定与坐标校准]
  RT108 --> RT109[RT-109 第一期单测与验收]
  RT109 --> RT201[RT-201 前台送令引擎]
  RT201 --> RT202[RT-202 叫醒确认与挂起]
  RT202 --> RT203[RT-203 第二期界面联动]
  RT203 --> RT204[RT-204 第二期单测与验收]
  RT204 --> RT301[RT-301 异步中文研判]
  RT301 --> RT302[RT-302 第三期单测与总验收]
```

## 五、设计条款与任务对照

实现时以 `docs/monitor/design.md` v3.20 为唯一规则正文。下表用于核对任务清单是否覆盖锁定条款。

| 设计条款 | 覆盖任务 |
| :--- | :--- |
| 第 2 节边界、不写账本、不跑交付扫描 | 文首原则，`RT-003`，`RT-106` |
| 第 3.2 节源码文件 | 目录结构，各实现任务 |
| 第 3.3 节功能与工具清单 | `RT-103`，`RT-105`，`RT-107`，`RT-202`，`RT-203` |
| 第 4 节只读协议与查找顺序 | `RT-003`，`RT-004` |
| 第 5 节存储、`project_id`、切换移除 | `RT-002`，`RT-106`，`RT-107` |
| 第 6.1–6.3 节识别、绑定约束、项目匹配 | `RT-101`，`RT-102`，`RT-108` |
| 第 6.4 节校准与发送键 | `RT-108` |
| 第 7.1–7.3 节双状态、对齐、待用户处理 | `RT-110`，`RT-111` |
| 第 8.1–8.2.2 节枚举、分层观察、读图、补看 | `RT-102`，`RT-104`，`RT-111`，`RT-105` |
| 第 8.2.3 节 16 项权限 | `RT-002`，`RT-105`，`RT-107`，`RT-203` |
| 第 8.3 节送令与固定模板 | `RT-201` |
| 第 8.4 节 180 秒确认与 holds | `RT-202` |
| 第 9 节主循环与叫醒优先级 | `RT-106`，`RT-202` |
| 第 10 节模型接口、事实摘要、第三期研判 | `RT-103`，`RT-301` |
| 第 11 节界面与托盘 | `RT-107`，`RT-203` |
| 第 12 节异常兜底 | `RT-102`，`RT-106`，`RT-201`，`RT-103` |
| 第 13 节分期验收与规则测试 | `RT-004`，`RT-109`，`RT-204`，`RT-302` |
| 第 16 节已锁定产品决定 | 全文任务 |
