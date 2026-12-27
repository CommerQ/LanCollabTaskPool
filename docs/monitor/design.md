# 协作运行时（LanCollab Runtime）完整设计与工程规格书

- **文档版本**：v3.20（任务池补齐入池、合入、重领和等待清除）
- **日期**：2026-12-25
- **运行平台**：Windows 10/11 本地桌面环境（Python 3.9+；每次启动都请求管理员权限）
- **适用范围**：作为 `LanCollabTaskPool`（v4/v5）的旁路桌面操作员，实现单进程“账本与窗口双事实对齐”、“受控前台窗口唤醒”与“基于快照的大模型分析”。
- **本文地位**：协作运行时的唯一现行方案。实现、验收和后续修改都以本文为准。
- **取代文档**：`docs/superpowers/specs/2026-12-25-collab-runtime-design.md`、`docs/superpowers/specs/2026-12-25-collab-runtime-build-design.md`，以及原先单独的窗口细则。
- **技能依据**：`SKILL.md`、`references/commands.md`、`references/execution.md`、`references/setup.md`、`docs/design/design.md`，以及当前 `task_pool.py` / `task_status.py` 的实际输出。

**读法**：同一功能只在下表指定的章节写全。其他章节只引用，不另写一套规则。

| 功能 | 正文所在 |
| :--- | :--- |
| 功能与工具有哪些 | 第 3.3 节 |
| 账本只读协议 | 第 4 节 |
| 项目存储与切换 | 第 5 节 |
| 客户端身份、绑定、项目匹配、校准 | 第 6 节 |
| 窗口状态、账本状态、调度状态、待用户处理 | 第 7 节 |
| 截图读图、补看、权限开关、送令、确认 | 第 8 节 |
| 主循环与叫醒优先级 | 第 9 节 |
| 模型观察辅助与进度说明 | 第 10 节 |
| 界面与托盘 | 第 11 节 |
| 异常兜底 | 第 12 节 |
| 分期验收 | 第 13 节 |
| 已锁定的产品决定 | 第 16 节 |

---

## 1. 背景与核心问题

`LanCollabTaskPool` 已经做成可安装技能。技能要求各 Agent 自己跑工作循环：先确认登记名，再用 `team` 看角色，用 `status --actor <本人> --watch` 判断继续、等待还是询问用户；编排者用 `add-batch` 连续入池，执行者用 `claim-next` 连续领取，必须等待时用 `wait` 写入账本。复核是旁路，只拦合入主线和阶段关闭。成功标准只有一句：**编排者的队列里始终有下一批清楚的任务，执行者手里始终有下一项能做的任务。** 用户只看队列与阶段结论，不做传话人。

任务池能回答“谁能做、任务状态、下一步建议给谁”。它不感知客户端窗口，也无法把已经停止生成的 IDE 会话重新叫起来。Agent 一旦停在窗口里，技能循环就断了。

实际协作中存在四类割裂的事实：

| 事实维度 | 当前存储位置 | 信息缺口 |
| :--- | :--- | :--- |
| 成员、角色、任务、租约、等待 | 主库 `.lan-collab/` 账本，或旧池 `docs/tasks/` | 账本不知道客户端窗口是否存活或活跃 |
| 哪个 IDE 开着、当前打开哪个目录 | Windows 窗口标题、进程 | 窗口存活不代表 Agent 正在执行或处于正确工作树 |
| Agent 空闲、生成中、等待授权 | IDE 图形界面 | 各客户端没有统一官方状态接口 |
| 人类能否看懂全局进度与阻塞点 | 需人工切换窗口拼凑 | 缺乏基于客观快照的统一中文研判 |

**核心定位**：本程序是任务池技能的**旁路操作员（Sidecar Operator）**。它收集并对齐“账本事实”与“窗口事实”，在严格满足安全条件时叫醒对应客户端，让该窗口里的 Agent 重新执行技能循环。**任务怎么领、怎么交、怎么审，仍由技能和任务池裁决。运行时不代替任何成员领取、提交、复核、等待或入池。**

---

## 2. 设计原则与硬性边界

### 2.1 必须满足的要求
1. **单进程单实例**：做成一个本地程序，通过 Windows 命名互斥锁（`Global\LanCollabRuntimeMutex`）保证本机同时只运行一个实例，内置窗口观察与送令能力。
2. **双事实对齐**：同时掌握“谁是谁、哪个 Agent 在工作、窗口忙闲、账本进度”。对齐规则见第 7 节。
3. **有限客户端支持**：客户端范围、识别方式和默认可观察 / 可送令，以第 6 节为准。
4. **原生会话复用**：指令直接送入各客户端已打开的对应项目窗口，不另起独立命令行会话。
5. **人工显式授权**：第一期仅观察与展示；第二期自动送令默认关闭。开关见第 8.2.3 节。
6. **只读辅助**：大模型只做第 10 节规定的观察辅助和进度说明。叫不叫醒仍由第 7、9 节规则裁决。
7. **服从现有技能**：叫醒后的动作由被叫醒的 Agent 按 `lan-collab-task-pool` 技能执行。运行时只负责把正确的登记名和“去看技能”送进正确窗口。
8. **用户不做传话人**：阶段结论、等待关系、谁该被叫醒、谁必须由用户处理，都在本程序界面给出。用户只做初始化决定、窗口确认、权限开关，以及技能要求必须由 PM 拍板的事项。

### 2.2 明确不做的事（Non-Goals）
- **不替代、不入侵账本**：不新建第二套任务状态机，不直接读写 `.lan-collab/` 或旧池 `docs/tasks/` 下的 JSON，不调用 `claim`、`claim-next`、`submit`、`done`、`reject`、`add`、`add-batch`、`wait`、`reclaim`、`renew`、`release`、`block`、`unblock`、`triage`、`split`、`approve`、`init` 等写命令。
- **不做接管和交付扫描**：观察循环不调用 `baseline scan`、`baseline reconcile`、`migrate plan`、`migrate apply`。普通进度查询按技能要求不扫描仓库。交付检查 `status --verify-project` 会跑项目回归命令，不进入 5 秒观察循环。
- **不越权操作**：不冒用 PM 身份，不自动执行 Git 合并或清理工作树，不代替用户做 `init` 时的项目形态、成员名单和验证命令决定。窗口辅助动作只按第 8.2.3 节开关执行。
- **不把模型当调度器**：模型不决定叫不叫醒，不改账本，不改送令文本。细则见第 10 节。
- **不做重型自动化**：第一期不自动拉起未打开的 IDE，不接管远程机器，不做通用桌面自动化平台。

### 2.3 与技能的分工

| 事项 | 技能 / 任务池 | 运行时 |
| :--- | :--- | :--- |
| 初始化、接管、入池、领取、提交、复核、等待 | Agent 按技能调用 CLI 或 MCP | 不调用这些写命令 |
| 看阶段结论 | 用户看 `status --human` | 原样展示该文本 |
| 判断某成员继续 / 等待 / 阻塞 | 该成员自己跑 `--watch` | 观察循环代为读取，供对齐窗口；不代替该成员改任务 |
| 窗口是否空闲、是否绑对项目 | 技能不管 | 运行时按第 6、8 节观察 |
| 把停住的会话重新拉回技能循环 | 技能不管 | 第二期按第 8.3、9 节送固定提示 |
| 阶段关闭、合入、PM 复核 | 用户或有权限成员 | 只展示，不代做 |

---

## 3. 架构总览与源码边界

### 3.1 逻辑架构

```mermaid
flowchart LR
  UI[主界面 UI] --> Core[调度核心 Scheduler]
  Core --> Ledger[账本读取 Ledger]
  Core --> Identity[身份绑定 Identity]
  Core --> Window[窗口观察与送令 Windows/Inject]
  Core --> Analyst[大模型分析 Analyst]
  Ledger -->|只读 CLI 子进程| Pool[task_pool.py]
  Window -->|Win32 / 截图 / 剪贴板| IDE[Cursor / CodeBuddy / WorkBuddy / WorkBuddy AI / OpenCode 桌面端 / Codex / VS Code 智能体]
  Window -->|局部截图| Analyst
  Analyst -->|OpenAI 兼容 API| Model[视觉模型]
```

### 3.2 源码目录结构（与 `task_pool.py` 物理隔离）

```text
runtime/
  app.py                 # 进程入口、单实例锁、定时调度线程与生命周期管理
  ledger.py              # 定位 task_pool.py、执行只读 CLI、组装账本数据
  identity.py            # 参与者分类、窗口绑定持久化、冲突检测
  windows.py             # Win32 窗口枚举、进程特征匹配、忙闲观察
  observe.py             # 局部截图裁剪、视觉模型读图、观察结果校验
  observe_tools.py       # 第 3.3.3 节观察与辅助工具的执行和校验
  inject.py              # 前台激活、焦点校准点击、剪贴板保护与指令送达
  scheduler.py           # 双状态对齐、优先级裁决、非阻塞 180s 确认跟踪、holds 管理
  snapshot.py            # 当前项目只读快照（Snapshot）数据模型与实质变化判定（Hash/Diff）
  analyst.py             # 第一期视觉读图辅助；第三期进度说明。两者都不做调度裁决
  store.py               # 公共项目管理、按项目隔离的配置/日志/回执落盘、密钥隔离存储
  ui/                    # PySide6 主窗口、托盘、绑定校准向导与阻塞处理交互
tests/runtime/           # 不依赖真实 IDE 的核心规则单元测试
```

窗口能力做进本程序，使用 `ctypes` 调用 Win32 API。进程启动首行调用 `SetProcessDpiAwareness(2)`，窗口矩形和鼠标模拟使用同一物理像素坐标系。

### 3.3 功能与工具清单

实现和验收都按本清单核对。这里只列“有哪些”；规则正文见读法表。

#### 3.3.1 产品功能

| 编号 | 功能 | 做什么 | 默认 | 规则正文 |
| :--- | :--- | :--- | :--- | :--- |
| F00 | 桌面界面 | 提供主窗口和托盘 | 开 | 第 11 节 |
| F01 | 项目管理 | 登记多个项目，一次只执行一个 | 开 | 第 5 节 |
| F02 | 账本读取 | 只读调用任务池 CLI | 开 | 第 4 节 |
| F03 | 成员识别 | 列出全员，区分可观察、可送令、不可送令 | 开 | 第 6.2 节 |
| F04 | 窗口绑定与校准 | 用户确认窗口并保存输入框相对坐标 | 开 | 第 6.4 节 |
| F05 | 窗口观察 | 判断在不在、是否本项目、忙闲、是否在等用户 | 开 | 第 7.1、8.2 节 |
| F06 | 截图与视觉读图 | 截已绑定窗口，裁局部图，交给已配置的视觉模型 | 开 | 第 8.2.1 节 |
| F07 | 看不全补看 | 补滚、展开折叠并重新读图 | 开 | 第 8.2.2 节 |
| F08 | 辅助权限开关 | 按项目打开或关闭辅助能力 | 开 | 第 8.2.3 节 |
| F09 | 双事实对齐 | 合成调度状态 | 开 | 第 7.3、9 节 |
| F10 | 待用户处理 | 列出必须由人处理的事项 | 开 | 第 7.3 节 |
| F11 | 自动送令 | 向可送令且空闲的窗口发送固定提示 | 关 | 第 8.3 节 |
| F12 | 叫醒确认 | 180 秒内确认叫醒是否生效 | 随 F11 | 第 8.4 节 |
| F13 | 进度说明 | 事实摘要；第三期再写中文研判 | 摘要开 | 第 10.2 节 |
| F14 | 观察 Codex 窗口 | 识别并展示忙闲 | 开 | 第 6.1 节 |
| F15 | 观察 VS Code 智能体窗口 | 只认标题为 `智能体` 的窗口 | 开 | 第 6.1 节 |
| F16 | 叫醒 Codex | 向已绑定 Codex 窗口送固定提示 | 关 | 第 8.2.3 节 |
| F17 | 叫醒 VS Code 智能体 | 向已绑定智能体窗口送固定提示 | 关 | 第 8.2.3 节 |
| F18 | 叫醒编排者入池 | 编排者 `watch` 含 `add_batch` 且没有续做项时叫醒其入池 | 关 | 第 7.2、8.2.3、8.4、9 节 |
| F19 | 切回本项目会话 | 点回本项目会话再核对 | 关 | 第 8.2.3 节 |
| F20 | 还原或移回窗口 | 还原最小化，或把出屏窗口移回可见区 | 关 | 第 8.2.3 节 |
| F21 | 点击重试或批准 | 点 `重试`、`Allow`、`帮我批准` | 关 | 第 8.2.3 节 |
| F22 | 用户暂停和继续 | 用户可暂停或继续当前项目的观察和送令 | 开 | 第 9、11 节 |

#### 3.3.2 运行时内部工具

这些工具由程序自己调用，不交给窗口里的业务 Agent，也不默认交给观察模型。

| 工具 | 所属模块 | 作用 |
| :--- | :--- | :--- |
| `locate_task_pool` | `ledger.py` | 按第 4.2 节查找 `task_pool.py` |
| `run_pool_cli` | `ledger.py` | 只读执行第 4.1 节命令 |
| `normalize_repo` | `ledger.py` | 把工作树路径归一到主库，并缓存合法工作树 |
| `classify_actor` | `identity.py` | 按第 6.2 节判断 `observable` / `bindable` |
| `resolve_window` | `identity.py` / `windows.py` | 按第 6 节找回当周期窗口 |
| `enum_windows` | `windows.py` | 枚举顶层窗口，丢掉不可见辅助窗 |
| `capture_window` | `observe.py` | 按第 8.2.1 节截取目标窗口 |
| `crop_region` | `observe.py` | 裁 `sidebar` / `header` / `composer` / `banner` / `chat_tail` |
| `read_vision` | `observe.py` | 把局部截图交给视觉模型，取回第 8.2.1 节字段 |
| `judge_window_state` | `windows.py` | 按第 8.2 节给出 `WindowState` |
| `read_permissions` | `store.py` | 读取当前项目 `permissions` |
| `build_snapshot` | `snapshot.py` | 生成只读快照并判断实质变化 |
| `inject_prompt` | `inject.py` | 第二期按第 8.3 节送固定提示 |
| `confirm_wake` | `scheduler.py` | 按第 8.4 节做 180 秒确认 |
| `explain_snapshot` | `analyst.py` | 按第 10.2 节生成事实摘要或第三期说明 |

#### 3.3.3 可提供给观察模型的工具

模型只能调用当前项目已打开的工具。每次调用必须说明“当前屏缺什么”。运行时执行并校验，模型不能直接操作鼠标键盘。调用约束见第 8.2.2 节；权限默认值见第 8.2.3 节。

| 工具 | 对应权限 | 默认 | 模型可否调用 |
| :--- | :--- | :---: | :---: |
| `capture_window` | `observe_capture` | 开 | 是 |
| `crop_region` | `observe_capture` | 开 | 是 |
| `read_vision` | `vision_assist` | 开 | 是 |
| `scroll_pane` | `observe_scroll` | 开 | 是 |
| `expand_folded` | `observe_expand` | 开 | 是 |
| `restore_view` | 随观察补看 | 开 | 是，且本轮结束时运行时必做 |
| `switch_session` | `switch_session` | 关 | 仅打开后 |
| `restore_window` | `restore_window` | 关 | 仅打开后 |
| `move_onscreen` | `move_onscreen` | 关 | 仅打开后 |
| `click_retry` | `click_retry` | 关 | 仅打开后 |
| `click_approve` | `click_approve` | 关 | 仅打开后 |
| `scroll_file_tree` | `scroll_file_tree` | 关 | 仅打开后 |
| `read_ledger_snapshot` | 无，运行时先读好 | 开 | 只可读当前快照，不可改账本 |
| `click` / `type` / `send` / `run_pool_write` | 无 | 不提供 | 否 |

`auto_send`、`wake_architect_batch`、`send_codex`、`send_vscode_agent` 是调度功能开关，不是模型工具。打开后仍由第 9 节和第 8.3 节送固定提示。

#### 3.3.4 界面功能

| 界面能力 | 作用 | 规则正文 |
| :--- | :--- | :--- |
| 项目管理 | 添加、打开、移除项目，显示当前执行项目 | 第 5 节 |
| 指定 `task_pool.py` | 自动查找失败时由用户给出路径 | 第 4.2 节 |
| 模型配置 | 填写 OpenAI 兼容地址、观察模型名、说明模型名；密钥可选 | 第 10 节 |
| 暂停和继续 | 用户可暂停或继续当前项目；暂停后不观察窗口、不送令 | 第 9、11 节 |
| 绑定与坐标校准 | 选窗口、点输入框、保存校准 | 第 6.4 节 |
| 辅助权限 | 开关当前项目能力 | 第 8.2.3 节 |
| 允许自动送令 | 第二期打开或暂停当前项目送令 | 第 8.2.3、8.3 节 |
| 阶段结论 / 成员矩阵 / 队列概览 | 展示账本和窗口对齐结果 | 第 7、11 节 |
| 观察截图核对 | 查看最近一次局部截图和读图字段 | 第 8.2.1 节 |
| 待用户处理 | 列出事项，并提供“已处理，允许再试” | 第 7.3 节 |
| 手动刷新 | 立即重读账本；未暂停时同时重读窗口 | 第 11 节 |
| 托盘常驻 | 主窗口可收到托盘；未暂停时观察继续 | 第 11 节 |

#### 3.3.5 明确没有的工具

- 任务池写命令：`init`、`claim`、`claim-next`、`submit`、`done`、`reject`、`add`、`add-batch`、`wait` 等
- 任意坐标 `click`、任意 `type`
- 让模型生成送令文本，或让模型决定叫谁
- 自动 Git 合并、清理工作树、代替 PM 拍板

---

## 4. 与 LanCollabTaskPool 的只读协议契约

运行时通过 `subprocess` 调用技能目录或用户指定位置的 `task_pool.py`。调用形式固定为：

```text
<python> <task_pool.py> --repo <主库路径> <子命令> ...
```

约定：

- `--repo` 必须放在子命令之前。主库路径用第 4.2 节归一后的路径，不把 `.worktrees/` 下的目录直接交给任务池当主库。
- Python 使用 3.9+。默认用运行时自己的解释器；用户可在配置里改。
- 子进程设置 `CREATE_NO_WINDOW`，标准输出和标准错误按 UTF-8 读取。
- 除 `status --human` 外，成功时 stdout 是一份 JSON。失败时退出码非 0，stderr 为 `{"error":"..."}`。界面展示原始 `error` 文本。
- `status --human` 成功时 stdout 是给人看的纯文本，不是 JSON。
- 同一周期内的 CLI 调用串行执行，避免和各 Agent 自己的任务池命令抢同一把文件锁时把界面卡死。单次调用超过 15 秒视为本周期账本读取失败，本周期不送令。
- 运行时使用 CLI，不依赖 MCP 服务是否已启动。技能允许 Agent 自己选 CLI 或 MCP。

### 4.1 允许调用的命令清单

| 用途 | CLI 命令 | 运行时消费方式 |
| :--- | :--- | :--- |
| **成员与分工** | `team` | 读取 `participants`、`roles`、各池 `members` / `approvers`、`merge_owner`。角色名以当前配置为准，不写死工具名 |
| **人类可读结论** | `status --human` | 非 JSON 文本，原样渲染到“阶段结论”区。该命令会列举仓库文件，只在账本摘要变化、打开项目或用户手动刷新时重取 |
| **任务统计** | `status --summary` | 读取 `open_count`、`done_count`、`open_by_status`、`milestones`。每周期都取，用来判断账本有没有变 |
| **全局行动建议** | `status --next --limit 100` | 读取 `next[]`、`skipped[]`、`next_count`、`skipped_count`、`limit`。`next[]` 每项含 `task_id`、`title`、`pool`、`action`、`actor` |
| **成员级就绪检查** | `status --actor <成员> --watch` | 对 `participants` 中每个工具成员调用，包括当时仍不可送令的成员。读取 `action`、`roles`、`ready[]`、`ready_count`、`wait`、`allowed`、`reason`、`text`。允许调用；若该成员已登记的等待已经满足，任务池会删掉对应等待记录，这是原有副作用 |
| **未结任务列表** | `list --limit 100` | 按 `next_offset` 翻页。索引行含 `id`、`pool`、`status`、`owner`、`title`、`task_doc` 等，不含租约时间 |
| **单任务详情** | `show <ID> --brief` | 在需要核对提交人、`claimed_at`、`lease_hours`、`lease_id` 时调用。`list` 不能单独用来判断租约是否过期 |

禁止在观察循环中调用未列入上表的命令。`status --actor <成员>` 若漏掉 `--watch`，CLI 会走推荐页，不能当作等待状态。

### 4.2 协议边界与防错规则
1. **防建议截断熔断**：`status --next` 默认只返回 5 条。`get_status(recommend=True)` 先算全量再切片，因此 `--limit 100` 时 `next_count` 是全量条数。若 `next_count > len(next)` 或 `skipped_count > len(skipped)`，界面提示建议或跳过原因被截断，本周期禁止送令。
2. **账本快照变化**：`--next` 在两次读锁之间若发现账本已变，会返回空的 `next` / `skipped`，并带 `snapshot_changed: true`。这不是“现在没人可做”。本周期只刷新界面，不送令，下一周期重读。
3. **PM 豁免 `--watch`**：`team.participants` 不含 PM。界面成员表由 `participants` + `PM` 组成，但不对 `PM` 调用 `--watch`。
4. **主库与工作树归一**：若用户选择的目录位于 `.worktrees/` 下，先用 `git rev-parse --git-common-dir` 解析主库，再用 `git worktree list --porcelain` 缓存合法工作树路径。任务池自己也会把工作树调用归一到主库，运行时仍先归一，保证项目登记键稳定。
5. **已初始化判定**：主库存在 `.lan-collab/state/tasks.json`，或仅存在旧池 `docs/tasks/tasks.json`，都视为已有任务池，可以观察。两者都没有时，界面说明需要先按技能初始化，运行时不代为 `init`。
6. **旧池可读**：技能仍可读旧单文件池。运行时按 CLI 返回展示，不迁移、不重建。
7. **`watch` 的有限写副作用**：`status --actor <本人> --watch` 在该成员已登记的等待已经满足时，会删掉 `waits.json` 里属于该成员的那条记录。这是任务池原有行为。运行时可以调用它，但不代替任何成员登记新的 `wait`，也不改任务状态。有已就绪工作时，即使登记了等待，`--watch` 仍返回 `continue`。
8. **`watch.ready` 最多 5 条**：真正条数看 `ready_count`。`ready` 的顺序是：本人名下 `in_progress` 的 `resume` 或版本失效后的 `reclaim`，然后是编排者在没有续做项时的 `add_batch`，然后是针对该成员的 `--next` 建议（`claim`、`merge` 或 `review`），最后是编排者 / 复核人 / 产品角色看到的 `fix_notes`。只要已返回的 `ready` 里出现 `resume`、`reclaim` 或 `claim`，就可以进入开工资格判断。`add_batch` 不带任务编号。未合入的研发/QA 待审项动作是 `merge`，合入后才是 `review`。若 `ready_count > 5` 且已返回项里没有 `fix_notes`，不能据此断定没有补说明事项。
9. **`task_pool.py` 查找顺序**：
   1. 当前项目 `project.json` 或公共 `app.json` 里的显式路径
   2. 本机技能安装目录中的 `lan-collab-task-pool/scripts/task_pool.py`，按下面顺序找第一个存在的文件：
      - `%USERPROFILE%\.agents\skills\`（Cursor / Codex / OpenCode 的共享安装位置）
      - `%USERPROFILE%\.cursor\skills\`
      - `%CODEX_HOME%\skills\`，未设置时用 `%USERPROFILE%\.codex\skills\`
      - `%OPENCODE_CONFIG_DIR%\skills\`；未设置时用 `%XDG_CONFIG_HOME%\opencode\skills\`，再否则 `%USERPROFILE%\.config\opencode\skills\`
      - `%USERPROFILE%\.codebuddy\skills\`
      - `%USERPROFILE%\.workbuddy\skills\`
   3. 当前主库自己的 `scripts/task_pool.py`（仅当这个仓库本身就是任务池源码库时才会命中）
   4. 都没有则停止调度，请用户指定路径

业务仓库通常不包含 `task_pool.py`。技能要求 Agent 使用技能目录里的脚本，并对目标主库传 `--repo`。查找时必须先找共享安装目录 `.agents/skills`。

---

## 5. 本地存储与数据契约（零仓库污染）

运行时产生的所有配置、状态与日志一律存放在当前 Windows 用户的配置目录下，不写入业务仓库的 `.lan-collab/`、`docs/queue/` 或旧池 `docs/tasks/`。

存储分成两层：

1. **公共项目管理块**：登记有哪些项目、当前执行哪一个、整机共用的模型配置。
2. **项目独立数据**：每个项目自己的绑定、开关、快照、回执、挂起和日志。项目之间不共用这些文件。

一次只执行一个项目。切换项目时，先停止当前项目的观察和送令，再加载目标项目自己的数据。

**根目录**：`%USERPROFILE%\.config\lan-collab-runtime\`

```text
lan-collab-runtime/
  app.json                 # 上次选中项目、轮询间隔、模型地址和模型名、默认 task_pool.py 路径、可选 Python 路径
  secrets.json             # 大模型密钥
  projects.json            # 公共项目登记表
  projects/
    <project_id>/
      project.json         # 该项目主库路径、permissions、可选 task_pool.py 路径
      bindings.json
      holds.json
      last-snapshot.json
      receipts.jsonl
      runtime.log
      observe/             # 最近一次观察用的局部截图，只留当前周期，不进业务仓库
```

`project_id` 固定为：主库目录名的小写短名，加归一化绝对路径 SHA-1 的前 12 位，中间用 `-` 连接。路径先转成绝对路径，统一 `/`，去掉末尾分隔符，再按 Windows 规则忽略大小写后计算。两个都叫 `MyApp` 的仓库因此不会写进同一目录。界面显示项目名和主库路径，不要求用户记住 `project_id`。

运行时配置目录与技能自己的 `%USERPROFILE%\.config\lan-collab-task-pool\participants.json` 分开。前者只管窗口和送令，后者是任务池初始化时的个人默认名单。运行时不改技能的个人默认名单。

### 5.1 公共文件

| 文件名 | 格式 | 存储内容与安全规则 |
| :--- | :--- | :--- |
| `app.json` | JSON | 上次选中的 `project_id`、轮询间隔（固定默认 `5s`）、OpenAI 兼容接口地址（本机或远程）、观察模型名、说明模型名、默认 `task_pool.py` 路径、Python 路径。说明模型名为空时，与观察模型共用同一地址和模型名。启动后不自动打开项目 |
| `secrets.json` | JSON | 大模型 API Key（`{"api_key": "..."}`）。密钥可选，没有密钥时该字段为空字符串。不进入快照正文、界面展示及任何项目日志 |
| `projects.json` | JSON | 已登记项目列表：`project_id`、显示名、主库路径、最近打开时间 |

公共块只做项目管理，不保存某个项目的窗口绑定、叫醒回执或任务挂起。

### 5.2 项目独立文件

每个 `projects/<project_id>/` 只服务一个主库。

| 文件名 | 格式 | 存储内容与安全规则 |
| :--- | :--- | :--- |
| `project.json` | JSON | 主库路径、`permissions`（含默认关闭的 `auto_send`）、可选的项目级 `task_pool.py` 路径 |
| `bindings.json` | JSON | 该项目各成员的窗口绑定与输入框坐标校准参数 |
| `holds.json` | JSON | 该项目送令超时未生效的任务挂起记录 |
| `last-snapshot.json` | JSON | 该项目最近一个周期的只读快照，含视觉观察字段和观察来源，不含截图像素 |
| `receipts.jsonl` | JSONL | 该项目每次前台送令的回执及 180 秒确认结果 |
| `runtime.log` | Text | 该项目日志。按大小轮转（单文件上限 5MB，保留 3 份）。不记录剪贴板原文、密钥和截图内容 |
| `observe/` | PNG | 最近一次侧栏、会话顶栏、输入区和提示条局部截图。只保留当前观察结果，供界面核对；不写入日志正文 |

权限按项目保存。项目 A 打开某项能力，不影响项目 B。`permissions` 的键和默认值以第 8.2.3 节为准。

### 5.3 核心持久化 JSON 结构契约

#### `projects.json` 结构示例
```json
{
  "projects": [
    {
      "project_id": "myapp-3f2a9c1b7e04",
      "display_name": "MyApp",
      "repo_path": "D:/Projects/MyApp",
      "last_opened_at": "2026-12-25T10:00:00+08:00"
    }
  ]
}
```

上次选中哪一个项目，只记在 `app.json` 的 `current_project_id`，供界面高亮。启动后停在项目列表，由用户点开后再观察。

#### 项目内 `bindings.json` 结构示例
```json
{
  "Cursor": {
    "client_type": "cursor",
    "process_name": "Cursor.exe",
    "confirmed_project_path": "D:/Projects/MyApp",
    "title_hint": "Grok Build 3.36.4",
    "session_hint": "LanCollabTaskPool",
    "input_focus": {
      "mode": "relative_click",
      "offset_x_ratio": 0.85,
      "offset_y_from_bottom": 65
    },
    "idle_signature": null,
    "submit_shortcut": "enter",
    "confirmed_at": "2026-12-25T10:00:00+08:00"
  }
}
```

`HWND` 只在当周期内存中使用，不写入 `bindings.json`。绑定键必须使用 `team.participants` 里的登记名，大小写与任务池保存的名字一致。

#### 项目内 `holds.json` 结构示例与自动失效规则
```json
{
  "DEV-003": {
    "actor": "Cursor",
    "action": "wake_work",
    "reason": "180s 确认超时：账本无新领取且窗口保持 idle",
    "ledger_status_at_hold": "pending",
    "created_at": "2026-12-25T10:15:00+08:00"
  }
}
```
> **自动失效规则**：若后续周期读取该项目账本发现 `DEV-003` 的状态已不再等于 `ledger_status_at_hold`（例如用户已手动介入完成该任务或重新分配），运行时自动从该项目的 `holds.json` 中清除该条记录，避免界面的过期告警残留。`architect-batch` 在 `open_count` 大于 0 后自动清除。

### 5.4 项目登记、切换与移除

1. 用户选择主库后，运行时归一化路径。若 `projects.json` 中还没有该路径，就分配新的 `project_id` 并创建独立目录。
2. 打开已登记项目时，只读取该项目目录下的绑定、开关、挂起和快照。
3. 切换项目时：停止当前周期送令，丢弃内存中的 `PendingConfirmation` 且不补送，保存当前项目数据，再加载目标项目。
4. 从登记表移除项目时，只删除运行时自己的 `projects/<project_id>/` 和登记项。不删除业务仓库，不改 `.lan-collab/`。
5. 同一主库重复添加时，回到已有 `project_id`，不新建第二套项目数据。
6. 未初始化任务池的仓库可以登记，但只显示“尚未初始化”，不开始成员观察和送令。

---

## 6. 身份与窗口绑定规则（Identity）

运行时以持久化绑定记录作为成员唯一标识。窗口标题只用于当周期观察。成员能否领任务、审任务，以 `team` 返回的角色和池权限为准，不以窗口所属客户端猜测。

### 6.1 客户端识别表

本机 2026-12-25 实测后的默认值如下。进程名按可执行文件名匹配，标题只作辅助。

| `client_type` | 默认进程候选名 | 识别要点 | 默认可观察 | 默认可送令 |
| :--- | :--- | :--- | :---: | :---: |
| `cursor` | `Cursor.exe` | 可见主窗口标题为 `Grok Build <版本>`，类名 `Chrome_WidgetWin_1`。当前会话窗口也按这一条识别，不另立 Grok 客户端 | 是 | 绑定后是 |
| `codebuddy` | `CodeBuddy CN.exe` | Win32 标题为 `Agents`，窗口左上角画出的产品名是 `WorkBuddy Code CN`。不能按标题里的 WorkBuddy 字样认成 WorkBuddy | 是 | 绑定后是 |
| `workbuddy` | `WorkBuddy.exe` | 必须按进程路径与 CodeBuddy、WorkBuddy AI 区分。实窗尚未实测时，仍按第 8.2.1 节通用四块裁剪读图；读不清记 `unknown` | 是 | 绑定后是 |
| `workbuddy_ai` | `WorkBuddyAI.exe` | 必须按进程路径与 CodeBuddy、WorkBuddy 区分。实窗尚未实测时，仍按第 8.2.1 节通用四块裁剪读图；读不清记 `unknown` | 是 | 绑定后是 |
| `opencode` | `opencode-desktop.exe` | 只认桌面端。标题 `OpenCode`，类名 `RuneWindow`。忽略同进程不可见的 `Rune Event Target`。不绑定 `WindowsTerminal.exe` / `pwsh.exe` | 是 | 绑定后是 |
| `codex` | `ChatGPT.exe` | 必须同时核对产品名 `Codex` 和安装路径。系统标题是 `ChatGPT`，不能按标题认成普通 ChatGPT | 是 | 否 |
| `vscode_agent` | `Code.exe` | 只认用户确认过、标题为 `智能体` 的窗口。欢迎页和普通编辑器不当成智能体窗口 | 是 | 否 |

`cmd.exe`、`OpenCode.exe`、`CodeBuddy.exe`、`WindowsTerminal.exe`、`pwsh.exe` 都不是上表客户端的识别对象。`opencode-cli.exe` 是后台服务，没有可送令主窗口。开始菜单里的 `Grok Bot` 也不能当成另一个可绑定客户端。

Codex 与 VS Code 智能体打开第 8.2.3 节对应送令权限并完成绑定后，才改为可送令。聚焦方式一律先确认当前会话属于本项目，再按第 6.4 节校准的输入框送令。

### 6.1.1 本机窗口实测依据

本节只保留观察事实，供实现对照。由此导出的规则见第 6.2、6.3、6.4、8.2 节。

观察范围：已打开的 Cursor、CodeBuddy CN、OpenCode 桌面端、当前会话窗口、Codex 桌面端、VS Code 智能体窗口；WorkBuddy 与 WorkBuddy AI 只核对了安装文件和开始菜单，当时没有运行中的窗口。

1. Cursor 左侧同时列出 LanCollabTaskPool、LanForge 等会话。CodeBuddy 的 `Agents` 窗口左侧按 LanForge、LanCollabTaskPool、LanHub、ComfyOrg 分组。OpenCode 左侧按 HyperQuest、hysmart2、LanCollabTaskPool、LanForge 等分组。
2. Cursor、CodeBuddy、OpenCode 的可见主窗口标题分别是 `Grok Build 3.36.4`、`Agents`、`OpenCode`；Codex 系统标题是 `ChatGPT`；VS Code 智能体窗口标题是 `智能体`。这些标题都不带当前仓库路径。项目名出现在侧栏或会话标题里，而且经常只有目录名。
3. CodeBuddy 开始菜单和窗口产品名是 `WorkBuddy Code CN`，进程文件是 `CodeBuddy CN.exe`，安装目录是 `D:\Programs\CodeBuddy CN\`。真正的 WorkBuddy 是 `D:\Programs\WorkbuddyCn\WorkBuddy.exe`，以及 `D:\Programs\WorkBuddy\WorkBuddyAI\WorkBuddyAI.exe`。
4. CodeBuddy 同进程还有不可见的编辑器窗口；OpenCode 还有 `Rune Event Target`。
5. Cursor、CodeBuddy、OpenCode、Codex 和 VS Code 智能体窗口的输入框都在中间会话栏底部。VS Code 普通编辑器的聊天在右侧栏。
6. 对上述桌面主窗口，UIA 基本只能看到最小化、最大化、关闭。
7. CodeBuddy 当时输入框仍在，但会话里出现额度错误和“重试”。
8. 本机 OpenCode 主窗口类名是 `RuneWindow`，不是 `WindowsTerminal` 或 `pwsh`。最小化后 `MainWindowTitle` 会变成 `Rune Event Target`。
9. 设计核对当时，当前会话窗口的进程是 `Cursor.exe`，系统标题是 `Grok Build 3.36.4`。本机当时没有单独的 `Grok Bot` 进程。
10. Codex 主窗口进程是 `ChatGPT.exe`，路径在 `C:\Program Files\WindowsApps\OpenAI.Codex_...\app\ChatGPT.exe`。文件版本信息里的产品名是 `Codex`，开始菜单名却是 `ChatGPT`。左侧按 LanForge、LanCollabTaskPool、workspace、LanTechAI 等分组。当时界面提示额度已用完，并出现“帮我批准 / 添加额度 / 升级”。
11. VS Code 进程都是 `Code.exe`，安装路径 `D:\Programs\VsCode\Code.exe`。当时同时开着智能体窗口、欢迎窗口和普通编辑器。智能体窗口左侧有 `+8 more workspaces`，会话顶部有项目芯片。输入框右上角可出现持续的圆形进度指示。
12. Windows Terminal 的 `PrintWindow` 截出来是黑图。

### 6.1.2 各窗口对照

布局会随侧栏开合变化，坐标仍以第 6.4 节校准为准。

| 窗口 | 项目线索在哪里 | 输入区 | 可观察的忙闲/阻塞信号 | 观察难点 |
| :--- | :--- | :--- | :--- | :--- |
| Cursor / Grok Build | 左侧“工作区”文件夹名；当前会话挂在对应文件夹下 | 中间会话栏底部。占位文字“发送后续消息” | 生成中出现“思考中”，发送钮变成方块停止；空闲时是圆形发送钮 | 右侧文件树会占掉一块宽度，不能按整窗右下角找输入框 |
| CodeBuddy Agents | 左侧“空间”下的文件夹名。会话标题可以提到别的项目 | 中间栏底部。占位文字“一起改变世界...” | 会话中可出现额度错误和“重试”。输入区下方还有“允许完全访问” | 窗口可能超出主屏。`PrintWindow` 能画出屏幕外按钮，屏幕点击却到不了 |
| OpenCode 桌面端 | 左侧按项目分组。会话顶栏项目名在斜杠左侧 | 中间栏底部。占位文字“随便问点什么” | 最小化后只能记 `unknown` | `MainWindowTitle` 在最小化后不可靠 |
| Codex | 左侧“项目”文件夹名 | 中间栏底部。占位文字“和 Codex 一起工作” | 额度用尽横幅、`添加额度`、`帮我批准` | 系统标题和进程名都像 ChatGPT |
| VS Code 智能体 | 左侧会话所属项目，中间顶部项目芯片 | 中间栏底部。占位文字“跟 Copilot 聊天” | 输入框右上角持续圆形进度指示时，不能判 `idle` | 同进程还有欢迎页和普通编辑器 |
| WorkBuddy / WorkBuddy AI | 实窗尚未实测 | 实窗尚未实测 | 实窗尚未实测 | 打开后走第 8.2.1 节通用四块裁剪；读不清记 `unknown` |
| Windows Terminal / OpenCode 终端 | 不作为本方案支持的窗口 | 不绑定 | `PrintWindow` 是黑图 | 不进入观察和送令 |

### 6.2 绑定硬性约束
1. **严格区分同类客户端**：`WorkBuddy`、`WorkBuddy AI` 与 `CodeBuddy CN` 必须按进程文件和安装路径独立绑定，三者是三个客户端。窗口标题、开始菜单名或界面上的 `WorkBuddy Code CN` 字样，都不能单独当成 WorkBuddy 或 WorkBuddy AI。
2. **自定义名称不盲猜**：登记名大小写不敏感，按下表自动预设 `client_type`。不在表中的名字，在用户指定客户端之前保持 `client_type = none`、`observable = false`、`bindable = false`、窗口状态 `unsupported`。指定客户端之后、确认窗口之前，窗口状态改为 `unbound`。

| 登记名 | `client_type` |
| :--- | :--- |
| `Cursor` | `cursor` |
| `CodeBuddy`、`CodeBuddy CN` | `codebuddy` |
| `WorkBuddy` | `workbuddy` |
| `WorkBuddy AI`、`WorkBuddyAI` | `workbuddy_ai` |
| `OpenCode` | `opencode` |
| `Codex` | `codex` |
| `VS Code`、`VSCode`、`VS Code Agent` | `vscode_agent` |

   - `observable=true`：该成员可以做窗口观察。第 6.1 节默认可观察的客户端都是 `observable=true`。
   - `bindable=true`：当前项目允许向该成员送令。默认可送令客户端在完成绑定后为 `true`。Codex 与 VS Code 智能体只有打开对应送令权限并完成绑定后才为 `true`。
3. **一对一冲突熔断**：冲突按参与者计算，不按 `client_type` 计算。同一参与者在同一时刻只能匹配一个工作窗口。若该参与者匹配到多个打开的同项目窗口，窗口状态置为 `conflict`。
4. **一个窗口只绑一名成员**：当前项目里，同一个当周期 `HWND` 不能同时作为两名成员的观察或送令目标。
5. **项目匹配**：完整路径和目录名的判定以第 6.3 节为准。
6. **非支持成员处理**：`PM` 及尚未指定客户端的自定义名统一标记为 `unsupported`。`next` 把任务派给仍不可送令的成员时，按第 7.3 节进入待用户处理。
7. **窗口句柄只作当周期缓存**：`bindings.json` 保存进程名、客户端类型、用户确认过的项目路径、会话提示和校准参数。每个周期重新枚举窗口并解析当前 `HWND`。
8. **只观察可见主窗口**：`IsWindowVisible` 为假的窗口、面积明显过小的辅助窗，一律忽略。进程的 `MainWindowTitle` 不能代替这次枚举。
9. **多项目窗口必须核对当前会话**：找到 HWND 之后，还要确认当前选中会话属于本项目。以左侧选中项所属文件夹为准，会话标题只作旁证。看不清当前会话时记 `unknown`。是否允许自动切回本项目会话，只看第 8.2.3 节的 `switch_session`。
10. **OpenCode 窗口范围**：只接受已打开的 `opencode-desktop.exe` 主窗口。不支持 OpenCode 终端模式，也不绑定 `WindowsTerminal.exe` 或 `pwsh.exe`。

### 6.3 项目匹配

这些桌面窗口的系统标题通常完全不带项目名。目录名只能用来缩小候选，不能单独证明完整路径。

1. 先把主库和全部关联工作树的完整路径归一化，并统计这些路径的目录基名。研发和 QA 的默认工作树在仓库内 `.worktrees/`。
2. 若窗口能解析出完整路径，只拿完整路径和上述集合比较。完整路径等于主库根目录，或等于任一工作树目录，才判定为项目匹配。比较前归一成绝对路径，忽略大小写和末尾分隔符。指向其他仓库判定为 `wrong_project`。
3. 会话标题、顶栏文字里出现某个项目名，不能代替左侧选中项所属文件夹，也不能代替完整路径。
4. 若窗口只能解析出目录名：
   - 该目录名在当前任务池路径集合中只出现一次，并且用户已经把这个窗口确认绑定给当前项目，才允许继续做忙闲观察。这时判定为“会话目录对上本项目”，仍不等于解析出了完整路径。
   - 该目录名对应多个合法路径，或本机还开着另一个同名目录的窗口，记为 `unknown`，请用户确认。
   - 该目录名不在当前任务池路径集合中，记为 `wrong_project`。
5. 绑定记录里保存的是用户确认时的完整项目路径。

### 6.4 交互式坐标校准

不同用户的分辨率、DPI 缩放和侧边栏宽度不同，硬编码像素坐标容易点偏。首次绑定窗口时走校准向导：

1. 用户点击某成员旁的 `[绑定与校准]`，从候选窗口中选中对应窗口。自定义参与者名必须先指定客户端。若该窗口同时开着多个项目，用户须先在客户端里选中当前任务池对应的会话，再确认绑定。
2. 运行时将该窗口置顶，提示用户用鼠标左键点击一次该窗口中间会话栏底部输入框内部空白处，按 ESC 取消。
3. 运行时用临时全局低级鼠标钩子捕获这次点击，校验点击落在目标窗口客户区内，再保存：
   - `offset_x_ratio = (click_x - rect.left) / rect.width`
   - `offset_y_from_bottom = rect.bottom - click_y`
4. 保存用户确认时的完整项目路径、进程名、客户端类型和校准参数。输入框按当时的中间会话栏定位。第一期绑定也必须完成这次校准点击。
5. 绑定时让用户选择提交快捷键：`enter` 或 `ctrl+enter`，默认 `enter`。送令时使用该成员保存的快捷键。
6. 第一期不采样 `idle_signature`。绑定记录里该字段保持 `null`。忙闲只以第 8.2.1 节视觉读图为准。
7. 不提供终端模式。OpenCode 只按桌面端窗口校准和送令。

---

## 7. 双维度状态模型与对齐裁决

每个成员在每个周期都读取账本状态。`observable=true` 的成员另外观察窗口状态。调度器只对账本状态、窗口状态和 `bindable` 对齐后的结果执行动作。`observable=false` 的成员窗口状态固定为 `unsupported`。

### 7.1 窗口状态枚举（WindowState）

状态含义以本表为准。具体怎么判定，见第 8.2 节。

| 状态值 | 判定条件 | 允许进入送令判断 |
| :--- | :--- | :---: |
| `unsupported` | PM，或尚未指定客户端类型的自定义成员 | 否 |
| `absent` | 进程不存在或未找到已绑定的有效窗口 | 否 |
| `unbound` | 已指定客户端，但用户尚未确认绑定 | 否 |
| `wrong_project` | 窗口已绑定，但当前会话或可解析路径不属于本任务池主库或关联工作树 | 否 |
| `conflict` | 同一参与者匹配到多个同项目候选窗口，无法唯一确定 | 否 |
| `user_active` | 最近 **15 秒**内检测到系统键鼠输入，或用户正在操作目标窗口 | 否 |
| `busy` | 视觉读图明确看到停止钮、“思考中 / Generating / Running”、或 VS Code 智能体输入区旁的持续进度指示 | 否 |
| `awaiting_user` | 视觉读图明确看到 `Allow` / `允许` / `确认执行` / `帮我批准` 等人工审批条 | 否 |
| `idle` | 窗口存活、当前会话按第 6.3 节对上本项目、用户无操作、输入就绪、且没有生成、审批或额度阻断信号 | **是** |
| `unknown` | 窗口被权限隔离、最小化无法读取、当前会话无法确认或读图失败 | 否 |

`unknown` 按不可送令处理。宁可少叫，不可叫错。窗口为 `idle` 只表示该窗口当前可接受送令；是否真的送令，还要看该成员 `bindable=true`。

### 7.2 账本状态解析（LedgerState）

1. **成员就绪检查（`watch`）**：对 `participants` 中的每个工具成员执行。界面同时展示 `watch.text`、`wait` 和 `allowed`。
   - `watch.action == "continue"`：遍历已返回的 `watch.ready[]`：
     - 含 `resume`、`reclaim` 或 `claim` -> 账本上具备开工条件。是否进入叫醒候选，还要看第 7.3 节。
     - 含 `merge` -> 复核人先合入被审查提交。是否叫醒，看第 7.3 节 `wake_review`。
     - 仅含 `review` -> 不触发开工指令。复核由全局 `status --next` 点名的复核人驱动。
     - 含 `add_batch` 且不含 `resume` / `reclaim` / `fix_notes` -> 编排者应先补队列，即使同时还有 `claim`。是否叫醒，只看第 8.2.3 节的 `wake_architect_batch`。
     - 含 `fix_notes` -> 不送令，转入待用户处理。同时出现 `add_batch` 时仍先处理补说明。
     - 出现其他未知动作 -> 不送令，转入待用户处理。
   - `watch.action == "waiting"`：保持观察，展示 `wait.waiting_for`、`wait.waiting_on`、`wait.resume_when`。
   - `watch.action == "blocked"`：转入待用户处理，并展示 `reason`。
2. **双忙碌交叉语义**：
   - **账本忙碌 + 窗口 `idle` + `bindable=true`**：允许进入 `wake_work`（续做）。仅可观察、不可送令的成员即使窗口 `idle`，也不进入叫醒候选。
   - **账本空闲 + 窗口 `busy`**：不派发新任务。
   - **租约过期**：对 `in_progress` 任务调用 `show <ID> --brief`，用 `claimed_at` 与 `lease_hours` 计算。模板默认租约 12 小时。到期只在界面提示可回收，运行时不代调 `reclaim`。
3. **两条主循环是否还在转**：
   - 执行循环停住：某执行者 `continue` 且有 `claim` / `resume`，但窗口不空闲或未绑定。界面写明原因。
   - 编排循环停住：`status --summary` 的 `open_count` 为 0，且编排者 `--watch` 为 `continue`、`ready` 含 `add_batch`。界面提示用户：阶段关闭仍由用户决定。编排者继续排下一批，直到用户明确叫停。是否叫醒编排者 `add-batch`，只看第 8.2.3 节的 `wake_architect_batch`。编排者没有 `resume` / `reclaim` 时，即使还有可领取任务，也优先按编排入池叫醒。
   - 复核积压：`open_by_status.in_review` 大于 0，且 `--next` 把复核派给当时仍不可送令的成员。复核人是谁，以当前项目 `team` 和 `--next` 的点名为准，不写死 Codex。界面提示用户处理，不改派给其他复核人。

账本忙碌只表示该成员名下有 `in_progress` 任务。窗口忙碌表示正在生成。两者同时展示，互不覆盖。

### 7.3 对齐后的调度状态（ScheduleState）

| 调度状态 | 触发条件 | 运行时动作 |
| :--- | :--- | :--- |
| `observe` | 无就绪工作、处于 `waiting`、或不可送令成员当前没有待办 | 仅刷新界面展示 |
| `wake_work` | `bindable=true` + 窗口 `idle` + `watch` 有 `resume`/`reclaim`/`claim` + 关联任务不在 `holds.json` | 纳入本周期开工候选 |
| `wake_review` | `bindable=true` + 窗口 `idle` + `status --next` 点名该成员执行 `merge` 或 `review` + 该成员不是该任务 `owner` + 不在 `holds.json` | 纳入本周期复核或合入候选 |
| `wake_architect` | `bindable=true` + 窗口 `idle` + 编排者 `watch` 含 `add_batch` 且不含 `resume`/`reclaim`/`fix_notes` + `wake_architect_batch` 打开 + 该编排者不在 `holds.json` 的入池挂起中 | 纳入本周期编排入池候选 |
| `hold` | 有就绪工作，但窗口处于 `busy`、`user_active` 或 `awaiting_user` | 暂不打扰，保持观察 |
| `ask_user` | 该成员当前有待办或窗口异常需要人处理，且命中下方任一事项 | 写入待用户处理列表 |

待用户处理列表至少覆盖：

- 窗口 `conflict` / `unbound` / `wrong_project` / `unknown` / `absent`，且该成员有就绪工作
- 账本 `blocked`，或任务 `status` 为 `blocked`
- 需要 `fix_notes`
- `until=user` 的等待尚未 `wait --clear`
- 叫醒超时失败
- `next` 指向 PM，或指向当时仍不可送令的成员。复核人是谁，以当前项目 `team` 和 `--next` 的点名为准
- 单工具项目需要用户亲自复核
- 两工具项目里独立 QA 审批落到 PM
- 没有初始提交，不能进入研发
- 没有未结任务，且编排者 `ready` 含 `add_batch`：提示用户阶段关闭仍由用户决定
- 仓库尚未初始化任务池
- 额度失败、添加额度，或其他读图看到的阻塞条

成员没有就绪工作、窗口只是 `unknown` 或 `absent` 时，保持 `observe`，界面仍展示原因。

同一窗口同一时刻只允许一次未完成的送令。一名成员需要用户处理时，其他成员只要自身条件满足，仍可成为本周期的叫醒候选。界面提示阶段关闭由用户决定时，若 `wake_architect_batch` 已打开且编排者 `watch` 含 `add_batch`，该编排者仍可进入 `wake_architect`。用户正在操作整机时除外。

复核人是否可审，以 `--next` 的点名和 `show --brief` 的 `owner` 为准。运行时不另写一套回避规则。界面如何展示本列表，见第 11 节。

---

## 8. 窗口观察、前台送令与非阻塞确认规范

第一期实现完整的窗口观察；第二期开放前台送令与非阻塞确认。

### 8.1 Win32 基础枚举
每个周期重新遍历桌面顶层窗口：

1. 只保留 `IsWindowVisible(hwnd) == True` 且标题非空的窗口。
2. 通过 `GetWindowThreadProcessId`、`OpenProcess`、`QueryFullProcessImageNameW` 读取进程文件名。遇到 `AccessDenied` 记为 `unknown`。
3. `IsIconic(hwnd)` 为真时，默认记为 `unknown`。是否允许先还原再观察，只看第 8.2.3 节的 `restore_window`。
4. 用 `GetLastInputInfo` 计算整机键鼠空闲时间。不足 15 秒记为 `user_active`。

### 8.2 分层窗口观察策略（`windows.py`）
每个调度周期先按绑定记录找回当前窗口，再按以下顺序判定状态，命中即返回：

1. **窗口存活校验**：按第 6.1、6.2 节找不到窗口，返回 `absent`。
2. **最小化校验**：按第 8.1 节处理。
3. **整机键鼠空闲校验**：不足 15 秒返回 `user_active`。
4. **路径解析层**：能给出完整路径时，按第 6.3 节判定。给不出路径时，不据此判匹配，交给下一步看当前会话。
5. **截图与视觉读图**：按第 8.2.1 节取得当前会话文件夹、忙闲迹象、审批/额度提示。忙闲和阻塞只以视觉读图字段为准。
6. **当前会话校验**：按第 6.2、6.3 节核对。不属于本项目返回 `wrong_project`。看不清返回 `unknown`。
7. **人工授权与阻塞检测**：读图结果命中 `Allow`、`允许`、`Run command`、`Approve`、`Accept`、`帮我批准` 时返回 `awaiting_user`。命中失败重试、额度用尽或 `添加额度`，且不能确认窗口已恢复可继续输入时，返回 `unknown` 并按第 7.3 节提示用户。CodeBuddy 的“允许完全访问”不单独当成审批弹窗。
8. **生成状态检测**：
   - **桌面端**：只有明确看到第 7.1 节的生成中信号才返回 `busy`。只有确认输入就绪、当前会话属于本项目、且没有失败重试条或额度阻断时才返回 `idle`。裁剪区越界、特征丢失、模型看不清，返回 `unknown`。发送钮落在屏幕外时，仍可观察，但本周期不送令。UIA 仅作补充，读不到控件名时不得据此判 `idle`。
   - **不支持的窗口**：OpenCode 终端、Windows Terminal 不进入观察和送令。

任一层级出现矛盾或无法确认时返回 `unknown`。模型说“看起来空闲”但给不出画面依据时，也返回 `unknown`。

### 8.2.1 截图与视觉读图

UIA 读不到的内容，用窗口画面补。观察主路径是已配置的视觉模型直接读局部截图。OCR 不作为观察主路径，也不作为送令依据。

1. **截图**：对已绑定且未最小化的桌面窗口调用 `PrintWindow`。被其他窗口挡住时，仍截目标窗口自己的画面。截图失败、画面全黑或面积异常时，记 `unknown`。`PrintWindow` 能画出屏幕外区域，观察可以继续。
2. **裁剪**：固定裁四块，局部截图写入该项目的 `observe/`。默认比例按窗口客户区计算，再用第 6.4 节校准点修正输入区：
   - `sidebar`：左侧 `0%–28%` 宽，标题栏以下到底
   - `header`：`28%–100%` 宽，标题栏以下再取 `12%` 高
   - `composer`：以校准点为中心，左右各 `22%` 宽、上下各 `48` 物理像素
   - `banner`：紧贴 `composer` 上方，高度 `14%`
   - `chat_tail`：仅补看时使用，取会话区底部 `35%` 高
3. **视觉读图**：把这四块局部图交给已配置的视觉模型。局部图仍不够时，才允许再送 `chat_tail` 或整窗图。模型必须返回 JSON，字段固定为：`current_folder`、`session_title`、`generating`、`awaiting_user`、`blocked_reason`、`composer_visible`、`evidence`、`confidence`。`generating`、`awaiting_user`、`composer_visible` 只能是布尔值。`confidence` 是 `0` 到 `1` 的小数。
4. **采信规则**：
   - 模型结论必须能在 `evidence` 里指出画面上的文字或控件。
   - `confidence < 0.80`，或 `evidence` 为空，记 `unknown`。
   - 目录名仍按第 6.3 节处理。
   - 会话标题里出现另一个项目名时，仍以左侧选中文件夹为准。
5. **频率与超时**：四块局部图的 SHA-256 都没变，就复用上一周期观察结果。同一窗口同一画面不重复提问。单次读图超过 `20` 秒视为失败。读图在后台进行，不阻塞 `5` 秒主循环；本周期若还没有新结果，沿用上一周期结果，没有上一周期结果则记 `unknown`。未配置模型地址或观察模型名时不开始窗口观察。模型超时或看不清时，记 `unknown`，观察循环不停，本周期不送令。
6. **权限**：视觉读图只产生观察字段。看不全时按第 8.2.2 节调用观察工具。调度器只读取由此得到的 `WindowState`。

Windows Terminal 的 `PrintWindow` 目前是黑图，这条截图读图路径对它无效。最小化窗口的截图也只有标题栏，不能靠模型猜里面的会话。

### 8.2.2 看不全时的观察工具

一张截图经常看不全。这时允许视觉模型按需调用第 3.3.3 节已打开的工具。工具由运行时执行和校验。

观察要补看的内容只有这些：

| 看不全的内容 | 允许的动作 | 补完要得到什么 |
| :--- | :--- | :--- |
| 左侧项目/会话栏被滚动条截住 | 只滚左侧栏，不点任何一项 | 看见当前高亮项所属文件夹 |
| 左侧出现 `+N more workspaces` 或“展开显示” | 只允许展开这一处折叠，不点具体会话 | 看见被折叠的项目名或会话名 |
| 会话区底部状态被挡住 | 只滚中间会话区到底部 | 看见输入区上方的最新提示 |
| 输入区和发送钮被挤出裁剪框 | 按窗口重裁输入区、发送钮、提示条 | 再交给视觉模型读忙闲和阻塞 |
| 顶栏项目芯片或会话标题被截断 | 重裁顶栏，不点芯片下拉去改项目 | 读出可见标题，仍只作旁证 |

默认关闭、不交给模型直接点的动作，以第 8.2.3 节为准。

调用约束：

1. 只有当前成员观察结果仍是 `unknown`，并且原因是“当前屏看不全”时，才开放这些工具。已经看清就不再滚。观察模型必须支持工具调用。接口拒绝工具调用，视为不支持：只截当前屏，看不清记 `unknown`，运行时不自行补滚。当前屏已经看清、因此模型本轮不请求工具，不算不支持。
2. 整机键鼠空闲不足 15 秒，或用户正在操作该窗口时，不滚、不展开，保持 `unknown`。
3. 一次观察对一个窗口最多补滚或展开 3 次。每次 `scroll_pane` 固定滚动 3 格。每次动作后必须重新截图，并重新交给视觉模型读图。
4. 滚动落点必须在对应栏内部。点偏到会话项上，立即停止并记 `unknown`。
5. 本轮观察结束、失败或用户夺回操作时，都要调用 `restore_view`。恢复失败就在界面提示“观察后侧栏位置可能已变化”。
6. 观察补滚只为看清，不送令。送令仍走第 8.3 节。
7. 模型每次调用都要写明为什么当前屏不够。运行时把工具名、原因和前后截图记入该项目观察记录，不把画面内容写入 `runtime.log`。
8. 补看之后仍按第 8.2.1 节采信。
9. 未打开的工具，模型即使点名也拒绝执行。
10. 未配置模型地址或观察模型名时，不开始窗口观察。模型不支持工具调用时，运行时也不自行补滚。

### 8.2.3 辅助能力开关

哪些功能允许、哪些不允许，做成当前项目可改的开关。默认值按“先看清、少打扰”来设。用户可以在界面上逐项打开或关闭。

| 权限键 | 作用 | 默认 | 打开后仍要满足 |
| :--- | :--- | :---: | :--- |
| `observe_capture` | 截图、裁剪 | 开 | 窗口已绑定且未最小化，或已允许还原 |
| `observe_scroll` | 补滚左侧栏或会话底部 | 开 | 当前是 `unknown` 且看不全；键鼠空闲；结束后恢复 |
| `observe_expand` | 展开 `+N more` / “展开显示” | 开 | 画面上确实有该折叠；不点具体会话 |
| `vision_assist` | 视觉模型读局部图并调用已打开的观察工具 | 开 | 已配置视觉模型；低置信仍记 `unknown` |
| `switch_session` | 当前会话不是本项目时，点回本项目会话 | 关 | 目标会话能按第 6.3 节对上本项目；点完必须再核对当前选中项 |
| `restore_window` | 还原已绑定但被最小化的窗口 | 关 | 只还原该成员已确认的窗口；还原后重新观察 |
| `move_onscreen` | 把发送钮或校准点移回可见屏幕 | 关 | 只移动已绑定窗口；移动后重新校准检查 |
| `click_retry` | 额度或调用失败后点 `重试` | 关 | 画面上明确是失败重试；同一窗口两次点击至少间隔 `30` 秒，点完进入第 8.4 节确认 |
| `click_approve` | 点击客户端里的批准/允许 | 关 | 仅处理该窗口当前审批条；不点合并、删除、提交 |
| `scroll_file_tree` | 滚动文件树寻找路径线索 | 关 | 只作观察旁证，不能单独证明完整路径 |
| `auto_send` | 第二期自动送令 | 关 | 第一期锁定；打开后仍走第 8.3、9 节全部门禁 |
| `wake_architect_batch` | 编排者 `watch` 含 `add_batch` 且没有 `resume` / `reclaim` 时叫醒其入池 | 关 | 只送固定提示，运行时自己不入池。即使队列里还有可领取任务，也先补队列。关阶段仍提示用户另行决定。`fix_notes` 仍只提示用户 |
| `observe_codex` / `send_codex` | 观察或叫醒 Codex 窗口 | 观察开 / 送令关 | 送令打开后仍按第 6.1 节识别 |
| `observe_vscode_agent` / `send_vscode_agent` | 观察或叫醒 VS Code 智能体窗口 | 观察开 / 送令关 | 只认标题为 `智能体` 的窗口 |

不提供开关、始终不做的事：见第 2.2 节和第 3.3.5 节。

打开高风险开关时，界面要写明它会动哪个窗口、可能造成什么后果。关闭后立即生效，下一周期不再调用。权限写入该项目 `project.json` 的 `permissions`。

```json
{
  "repo_path": "D:/Projects/MyApp",
  "permissions": {
    "observe_capture": true,
    "observe_scroll": true,
    "observe_expand": true,
    "vision_assist": true,
    "switch_session": false,
    "restore_window": false,
    "move_onscreen": false,
    "click_retry": false,
    "click_approve": false,
    "scroll_file_tree": false,
    "auto_send": false,
    "wake_architect_batch": false,
    "observe_codex": true,
    "send_codex": false,
    "observe_vscode_agent": true,
    "send_vscode_agent": false
  }
}
```

### 8.3 受控前台送令流程（`inject.py`）
目标窗口必须仍是当周期解析到的有效句柄，且未最小化。

1. **前置复核**：`auto_send` 为开、当前未处于用户暂停、整机键鼠空闲 `>= 15s`、目标成员 `bindable=true`、窗口仍为 `idle` 且项目匹配。校准点击点和发送钮必须落在当前可见屏幕内，否则中止并提示用户把窗口移回屏幕。若窗口已最小化，只有打开了 `restore_window` 才允许先还原再送令。
2. **现场备份**：记录当前前台窗口句柄 `prev_hwnd`；读取并暂存当前系统剪贴板文本。若为非文本格式则跳过文本备份，允许覆盖剪贴板并继续送令，结束后不恢复非文本内容。不把剪贴板内容写入任何日志文件。
3. **安全激活与输入法防呆**：
   - 配合 `AttachThreadInput` 激活目标窗口并置顶，然后解除关联。
   - 校验 `GetForegroundWindow()` 仍是目标窗口，失败则中止。
   - 若绑定配置为 `relative_click`，按当前窗口矩形还原屏幕坐标并左键点击，确保光标落入聊天输入区。
   - 发送 `WM_IME_CONTROL`，尽量将目标窗口输入法切换至英文状态。
   - 再次检查前台窗口仍是目标窗口，且鼠标未被用户移动。用户此时移动鼠标，立即中止送令并进入用户暂停。
4. **固定模板粘贴与发送**：
   - 将固定指令写入剪贴板，发送 `Ctrl+V`。
   - 延时 `150ms` 后发送该成员绑定时保存的提交快捷键（`enter` 或 `ctrl+enter`）。
5. **现场归还与落盘**：延时 `200ms` 后，若送令前剪贴板是文本则恢复原文本；原先不是文本则不恢复。然后尝试将焦点归还给 `prev_hwnd`，并将本次送令记录追加至 `receipts.jsonl`。

**固定指令模板（不由大模型动态改写）**：

- **开工指令（`wake_work`）**：
  ```text
  使用 lan-collab-task-pool。你的登记名是 <参与者>。先看 team，再用 status --actor <参与者> --watch。返回 continue 就以自己的身份领取或续做：若 ready 含 reclaim，先 release 再重新领取；否则执行者用 claim-next 领取已就绪任务，打开 docs/queue 里的说明做完并 submit。一项在等时，其它已就绪任务继续做。必须等待时用 wait 登记；返回 waiting 就保持等待。用户决定后用 wait --clear。不要冒用其他成员，不要手改账本。
  ```
- **复核指令（`wake_review`）**：
  ```text
  使用 lan-collab-task-pool。你的登记名是 <参与者>。用 status --actor <参与者> --watch 看待你复核的任务。若 ready 含 merge，先在获得用户授权后把被审查提交合入主线，再 done 或 reject。不要复核自己提交的任务，不要冒用 PM，不要手改账本。
  ```

- **编排入池指令（仅当 `wake_architect_batch` 打开）**：
  ```text
  使用 lan-collab-task-pool。你的登记名是 <参与者>。先看 team 和 status --actor <参与者> --watch。若返回 continue 且 ready 含 add_batch，用 add-batch 排入下一批，写清 depends_on、files_likely_touched、acceptance_criteria 和 implementation。不要冒用其他成员，不要手改账本。
  ```

送令失败，例如焦点没进输入框、粘贴后窗口内容无变化，记失败并询问用户。不自动连发。

### 8.4 非阻塞 180 秒生效确认（`scheduler.py`）
确认窗口默认 180 秒。这段时间只判断叫醒有没有生效，不要求任务在 180 秒内做完。任务是否完成，始终只看账本。

为避免界面卡死，180 秒确认期不阻塞 5 秒主循环，而是作为 `Scheduler` 的内存状态对象 `PendingConfirmation` 跨周期跟踪：

```text
PendingConfirmation {
  receipt_id: str
  actor: str
  hwnd: int
  wake_type: enum          # claim | resume | review | architect_batch
  target_task_ids: list[str]
  baseline_in_progress: set[str]  # 送令瞬间该成员名下已有的 in_progress 任务 ID 集合
  baseline_open_count: int        # 送令瞬间的 open_count
  sent_at: float           # 单调时钟时间戳 time.monotonic()
  timeout_sec: float       # 默认 180.0
}
```

在 `PendingConfirmation` 存在期间，每 5 秒轮询照常刷新账本与窗口，但全局禁止发起第二次送令，并按以下规则判定结果：

| 指令类型 | 判定“叫醒生效”的充分条件（确认期内满足其一即清除 `PendingConfirmation`） |
| :--- | :--- |
| **新领取（`claim`）** | 必须以账本为准：该成员当前名下的 `in_progress` 集合相比 `baseline_in_progress` 出现了新增任务 ID。仅窗口变 `busy` 不算成功。只要新增至少 1 项即算领取生效 |
| **续做（`resume`）** | 账本中原有 `in_progress` 任务出现新提交、等待、阻塞或租约更新，或目标绑定窗口离开 `idle` 进入 `busy` / `awaiting_user`。续做后若该成员改去 `wait`，也算叫醒生效 |
| **合入或复核（`merge` / `review`）** | 合入后该任务的 `--next` 动作从 `merge` 变为 `review`，或对应任务离开 `in_review`（已 `done` 或被 `reject`），或目标绑定窗口离开 `idle` 进入 `busy` / `awaiting_user` |
| **编排入池（`architect_batch`）** | `open_count` 大于送令时的 `baseline_open_count`，或目标绑定窗口离开 `idle` 进入 `busy` / `awaiting_user` |

窗口开始生成只证明这次叫醒生效，不证明任务已提交或已复核通过。界面上的任务结论仍以账本为准。

超时后账本和窗口都没有上述变化：清除 `PendingConfirmation`，将该成员置为 `ask_user`。有关联任务时，将 `task_id` 写入 `holds.json`；编排入池没有任务编号时，用固定键 `architect-batch` 写入。用户点击“已处理，允许再试”之前，同一任务或同一次编排入池不再自动叫醒。

送令过程中若用户夺回前台，本周期送令作废，不记成功，进入用户暂停。用户点“继续”之前，不观察窗口，也不送令。

---

## 9. 调度主循环与裁决优先级（`app.py` / `scheduler.py`）

默认调度周期为 **5 秒**（使用 `threading.Lock` 保证上一周期未结束时不重入）。确认等待跨周期跟踪，确认结束前不开始新的送令。账本门禁见第 4.2 节，窗口观察见第 8 节，调度状态见第 7.3 节。

```text
[周期开始]
  1. 若尚未打开项目：只展示项目列表，不读账本，不观察窗口，不送令。
  2. 若用户已暂停：只按第 4.1 节刷新账本和界面，不观察窗口，不补滚，不送令。用户点“继续”后，从下一周期恢复。
  3. 若刚从系统锁屏/休眠唤醒：执行一次完整观察并刷新 UI，跳过本周期送令。
  4. 若当前项目尚未初始化任务池：只展示登记信息，不调用成员 watch，不送令。
  5. 按第 4.1 节读取账本。
  6. 若第 4.2 节判定建议截断或 snapshot_changed，本周期不送令。
  7. 清理 holds.json 中任务状态已发生变更的过期挂起项。
  8. 已配置模型地址和观察模型名时，按第 8 节观察所有已绑定窗口；未配好时跳过窗口观察，界面提示先完成模型配置。密钥可空。然后生成不可变只读快照 Snapshot。
  9. 若存在 PendingConfirmation：按第 8.4 节检查是否生效或超时，本周期跳过新送令。
 10. 按第 7.3 节计算每个成员的调度状态。
 11. 检查全局送令闸门：auto_send 为开、当前未处于用户暂停、整机键鼠空闲 >= 15s、无 PendingConfirmation，且第 4.2 节门禁通过。
     若全部满足，从所有 wake_work / wake_review / wake_architect 成员中按下面优先级选出至多 1 名，按第 8.3 节送令并创建 PendingConfirmation。
 12. 若 Snapshot 实质内容变化，或新增 ask_user 事项：按第 10.2 节更新说明。新增 ask_user 事项时同时发托盘气泡。
 13. 刷新主窗口 UI。
[周期结束]
```

### 多候选人裁决优先级（单周期至多叫醒 1 个窗口）
1. **全局最高拦截**：用户点了“暂停”，或送令被打断、用户抢回前台时，进入用户暂停，须等用户点“继续”后才恢复观察和送令。未暂停时，用户正在操作键鼠只挡住本周期送令；键鼠空闲满 15 秒后，本周期可再按闸门判断。
2. **第一执行梯队**：续做（`wake_work` 且含 `resume` 或 `reclaim`）。
3. **第二执行梯队**：编排入池（`wake_architect`）。
4. **第三执行梯队**：新领取（`wake_work` 且含 `claim`）。
5. **第四执行梯队**：合入或独立复核（`wake_review`，`merge` 先于 `review`）。
6. **同梯队平局**：先看 `status --next` 排位，再按 `team.participants` 名单顺序。

待用户处理事项不单独取消其他成员已经安全的叫醒候选。第一期没有送令路径，`auto_send` 锁定禁用。用户可随时点“暂停”或“继续”。暂停后仍刷新账本和界面，窗口观察和送令都停，直到用户点“继续”。打开项目后默认处于继续状态。暂停状态只记在当前进程，不写入项目文件；重启后回到继续。

---

## 10. 大模型规范（`analyst.py`）

大模型做两件只读的事：帮窗口观察补看不清的画面，以及把已经形成的快照讲给人听。它可以调用当前项目已打开的观察工具，但不能修改账本，也不能触发送令。

### 10.1 观察辅助

第一期就必须接入。读图字段、采信规则和补看工具，以第 8.2.1、8.2.2、3.3.3 节为准。没有配置模型地址或观察模型名时，不开始窗口观察；界面提示先完成模型配置。密钥可选。观察模型必须支持读图和工具调用；不支持工具调用时只截当前屏。账本读取和成员列表仍可展示。

- **输入**：当前项目已绑定窗口的局部截图。不传密钥、剪贴板原文和无关窗口。
- **可调用工具**：只限当前项目已打开的第 3.3.3 节工具。
- **输出**：只接受第 8.2.1 节固定字段。
- **禁止**：调用未打开的工具；任意点击和任意输入；直接送令；根据截图改任务状态；推断“任务已经做完”；建议跳过绑定、校准和项目核对；决定叫不叫醒。

### 10.2 进度说明

第三期把说明写成人能读的研判。第一期和第二期的说明区直接显示事实摘要，其中包括视觉模型读到的当前文件夹和阻塞文字。

- **输入约束**：仅允许传入脱敏后的 `Snapshot` JSON。不传入 API Key、剪贴板原文或截图像素。
- **System Prompt 硬性约束**：
  1. 严格基于快照事实用中文总结，不编造未出现在快照中的任务状态或代码进度。
  2. 输出中不得包含可直接复制执行的终端修改命令，不得将“窗口开始生成”等同于“任务已完成/已复核通过”。
  3. 按技能口径说明两条循环：编排队列是否还在补任务，执行者手里是否还有可做任务，复核是否只是在等待旁路处理。
  4. 固定输出结构：**【当前阶段】**、**【成员动态】**、**【调度与未唤醒原因】**、**【需您决定的事项】**。
- **故障降级**：说明请求超过 `15` 秒、报错或未配置模型时，不中断监控与调度循环，说明区回退为事实摘要，并标注“模型分析暂不可用”。

模型接口固定为 OpenAI 兼容的 Chat Completions。地址可以是本机，也可以是远程，只要接口兼容。地址和模型名由用户在界面填写，密钥可选。请求时若密钥为空，不发送 `Authorization` 头。观察读图和进度说明默认共用这一套配置；用户可另填说明模型名，但仍走同一地址。密钥只存在本机运行时配置。方案不绑定某一家模型厂商，实现时也不再另选接口形态。

---

## 11. 主界面信息架构（UI）

需要单独的界面程序。绑定窗口、点击校准、开关权限、核对截图、处理挂起、打开自动送令，都要由人在界面上完成。命令行可以留给调试，不能代替主界面。

界面做成 Windows 本机桌面程序，和观察、送令放在同一个 Python 进程里。主技术选用 **PySide6**。不把浏览器页面当作主界面。`tkinter` 不作为主方案。

主窗口固定为单页布局，实现时不再另选信息架构：

1. **阶段结论区**：原样展示最近一次 `status --human` 文本，以及 `status --summary` 的未结 / 完成计数。
2. **成员状态矩阵**：展示 `participants` + `PM`。每行至少包括登记名、角色、客户端类型、绑定窗口、`observable` / `bindable`、第 7.1 节窗口状态、第 7.2 节账本状态。不可送令成员标明原因。
3. **队列概览区**：分页展示待领取、进行中、待复核任务，以及 `--next` 的 `skipped` 原因。
4. **智能分析与提示区**：第一、二期展示事实摘要，并允许点开该成员最近一次局部截图。顶部置顶显示第 7.3 节待用户处理列表，每条旁提供“已处理，允许再试”。

**项目管理块**：按第 5 节展示和切换项目。未初始化的仓库标明“尚未初始化”。

**顶部控制栏**：
- `[项目管理]` | `[指定 task_pool.py]` | `[模型配置]` | `[绑定与坐标校准]` | `[手动刷新]`
- `[允许自动送令：关/开]`：对应第 8.2.3 节 `auto_send`
- `[暂停]` / `[继续]`：第一期和第二期都提供。暂停后不观察窗口、不补滚、不送令；点继续后恢复
- `[辅助权限]`：列出第 8.2.3 节当前项目每项能力
- 底部状态栏：当前项目、自动送令状态和是否处于用户暂停

界面展示的进度以账本为准。窗口截图只作观察附件。主窗口按下面固定分区，像素尺寸实现时按屏幕缩放，分区本身不再改：
- 左侧：项目管理列表
- 顶部：第 11 节控制栏
- 中上：阶段结论
- 中部：成员状态矩阵
- 中下：队列概览
- 右侧：待用户处理和进度说明；点成员后在右侧显示该成员最近局部截图

程序启动后先显示项目列表，不自动打开上次项目。用户点开项目后才开始该项目的账本读取和窗口观察，并默认处于继续状态。程序可最小化到托盘；未暂停时观察继续。关闭主窗口默认收到托盘，不退出进程。托盘菜单提供 `[暂停]`、`[继续]` 和 `[退出]`。新增待用户处理事项时，托盘发气泡提醒，同时写进主界面列表。

---

## 12. 安全、隐私与异常兜底

本节只补异常时怎么收场。正常规则仍以对应正文为准。

| 异常/边界场景 | 系统处理策略 |
| :--- | :--- |
| **多实例冲突** | 启动时申请命名互斥锁；若已有实例则激活已有窗口并退出新进程 |
| **用户暂停** | 用户点“暂停”，或送令中途夺回焦点、移动鼠标：停止窗口观察和送令，账本仍刷新；点“继续”后恢复 |
| **用户键鼠活跃** | 未暂停时，键鼠未空闲满 15 秒只挡住本周期送令 |
| **权限隔离（UIPI）** | 每次启动都请求管理员权限，以便观察管理员权限打开的 IDE。用户拒绝提权则退出，不以降权方式继续观察。若提权后仍读不到或激活不了目标窗口，标记为 `unknown` |
| **锁屏或系统休眠恢复** | 恢复后的首个周期只观察不送令 |
| **程序崩溃重启** | 恢复第 5 节配置，仍先显示项目列表；用户再次点开项目后加载该项目数据，按进程和已确认路径重新查找窗口，不依据旧回执补发指令 |
| **切换项目** | 按第 5.4 节处理，不串写项目数据 |
| **剪贴板恢复异常** | 只在 `runtime.log` 记录错误码，不写用户剪贴板原文 |
| **任务池未初始化 / CLI 报错 / 找不到脚本 / CLI 超时** | 按第 4 节停止本周期送令并提示 |
| **`--next` 快照变化或结果截断** | 按第 4.2 节本周期不送令 |
| **高 DPI、窗口出屏、最小化** | 按第 6.4、8.1、8.2.1、8.3 节处理 |
| **粘贴成功但未发出** | 走第 8.4 节确认 |
| **高风险点击** | 未打开第 8.2.3 节对应开关时不点；合并、删除、提交始终不点 |
| **视觉模型未配置** | 未配置地址或观察模型名时，不开始窗口观察，界面提示先完成模型配置 |
| **观察模型不支持工具调用** | 只截当前屏；看不清记 `unknown`，运行时不自行补滚 |
| **视觉模型看不清或超时** | 按第 8.2.1 节记 `unknown`，界面保留局部截图供人核对 |
| **模型地址为远程** | 局部截图会发到用户填写的 OpenAI 兼容地址；密钥不进快照和项目日志 |
| **截图含会话内容** | 只留在该项目 `observe/`，不进业务仓库，不写进 `runtime.log` |
| **观察补滚失败或模型请求未打开的工具** | 按第 8.2.2 节停止并记 `unknown` |
| **用户打开高风险权限** | 只对当前项目生效；关闭后下一周期停止调用 |

本程序每次启动都请求管理员权限。用户拒绝提权则退出。运行时不把业务仓库当资料库扫描，也不把 `status --human` 的文件列举结果写回仓库。

---

## 13. 分期交付路线与验收标准

验收只核对结果。具体规则以读法表中的正文为准。

### 第一期：看得见（观测与绑定闭环）
- **交付范围**：完成观察、绑定、存储、快照、界面和观察用模型读图。禁用自动送令。默认只打开第 8.2.3 节观察项。
- **验收标准**：
  1. 打开已初始化项目后，能按第 4、5、6 节列出全量成员和阶段结论，并且一次只执行一个项目。
  2. 业务仓库没有 `scripts/task_pool.py` 时，仍能按第 4.2 节读到账本。
  3. 启动后先显示项目列表。配好模型地址和观察模型名后，才开始窗口观察；密钥可空。观察模型不支持工具调用时只截当前屏。绑定必须完成校准点击。绑定后能按第 6.1 节识别 Cursor、CodeBuddy、OpenCode 桌面端，以及默认观察开启时的 Codex 和 VS Code 智能体窗口。WorkBuddy 或 WorkBuddy AI 若当时仍未打开，不阻塞第一期验收；一旦打开，按第 6.1 节通用读图路径观察，读不清显示 `unknown`。不把 Windows Terminal 或 OpenCode 终端当成可绑定窗口。项目匹配、读图、补看和 `unknown` 展示符合第 6.3、8.2 节。新增待用户处理事项时有托盘气泡。
  4. 关闭窗口、辅助窗、冲突、同一窗口绑两名成员、CodeBuddy / Codex / VS Code 误识别，都按第 6.2 节表现。
  5. 自定义名在指定客户端前后，分别保持 `unsupported` 和 `unbound`。
  6. 不可送令成员仍显示账本状态；默认可观察成员还要显示窗口忙闲。重启后能重新找到已绑定窗口。主界面和托盘都能暂停、继续；暂停后不再截图、读图或补滚，点继续后恢复。
  7. 未初始化仓库和 `snapshot_changed` 按第 4.2 节展示。

第一期单独可用，但不能自动推进协作。

### 第二期：叫得醒（受控送令与确认闭环）
- **交付范围**：启用第 8.3、8.4、9 节送令与确认，并补充 `tests/runtime/` 规则单测。
- **验收标准**：
  1. `auto_send` 默认关闭；打开后只在第 7.3、8.3 节条件满足时送令，文本含登记名。
  2. 多人同时就绪时，按第 9 节优先级单周期只叫醒 1 个窗口。
  3. 叫醒确认符合第 8.4 节。
  4. 超时挂起后，用户点“已处理，允许再试”前不重复抢焦点。
  5. 复核只叫醒 `--next` 按当前项目配置点名的成员；下一步落到不可送令成员时进入第 7.3 节列表，其他可送令成员仍可被叫醒。
  6. 用户键鼠活动时本周期不送令。抢回前台、送令中途移动鼠标或点“暂停”后进入用户暂停；点“继续”前不观察窗口、不送令。
  7. 第 4.2 节截断时本周期不送令。
  8. 没有未结任务且编排者 `watch` 含 `add_batch` 时，界面提示阶段关闭仍由用户决定；若已打开 `wake_architect_batch`，可按第 7.3、9 节叫醒编排者入池。编排者没有续做项时，即使还有可领取任务也先叫醒入池。

规则测试至少覆盖：成员分类、`observable` / `bindable`、技能目录查找、项目匹配、`watch.ready`、`snapshot_changed`、叫醒优先级、确认结果、`holds.json`、用户活动、模型无依据不得判 `idle`、权限默认值、未打开工具被拒绝、补看次数上限。窗口枚举、截图读图、补滚恢复和前台送令用手工验收。

### 第三期：讲得清（大模型分析接入）
- **交付范围**：在第一期观察读图之外，增加第 10.2 节进度说明。
- **验收标准**：
  1. 分析文本中的任务状态都能在快照中找到依据。
  2. 说明模型不可用时，观察与送令不受影响，分析区降级为事实摘要。
  3. 分析失败或观察读图失败都不触发送令。

三期都完成，才构成完整程序。

---

## 14. 可行性与主要风险

可以实现，但难点不在任务池，而在窗口观察和送令。任务池和技能已经提供成员、角色、进度、建议、等待和单项状态。

已经具备的部分：

- 技能规定了 Agent 被叫醒后该怎么继续
- 任务池 CLI 能提供第 4.1 节只读命令
- 本机可以枚举窗口、读取标题和进程
- 这几家桌面窗口可以用 `PrintWindow` 取到画面，局部内容可以由已配置的视觉模型直接读图
- 大模型适合读截图和做说明；它不适合单独充当状态源或调度器

主要风险：

1. 主窗口标题不带项目路径，必须先做绑定和人工确认。
2. 这些客户端都是一个窗口挂多个项目，只绑 HWND 会送错会话。
3. 输入区位置因客户端和版本而异，聚焦和粘贴需要实测。
4. 生成中没有统一信号，UIA 又读不到聊天控件；读图失败时必须停。
5. CodeBuddy、WorkBuddy 与 WorkBuddy AI 的对外名字容易认错。
6. WorkBuddy 与 WorkBuddy AI 实窗尚未实测。打开后若通用读图不稳，只能记 `unknown`，不因此改方案。
7. 当前会话窗口就是 Cursor 的 `Grok Build` 窗口。
8. Codex 的进程名和系统标题都像 ChatGPT。
9. VS Code 智能体窗口必须和欢迎页、普通编辑器分开。
10. 窗口出屏后看得到不等于点得到。
11. Windows Terminal 不能依赖 `PrintWindow`。
12. 会话标题不能代替左侧选中文件夹。
13. `--next` 点名的复核人若当时仍不可送令，待审只能提示用户。
14. 未打开 `wake_architect_batch` 时，阶段推进可能停在需要继续排任务。
15. 本方案不支持 OpenCode 终端。用终端跑的 OpenCode 不能靠窗口观察推进。
16. `status --human` 和每成员 `--watch` 都不能无节制地放进 5 秒循环。
17. `--watch` 只返回 5 条 `ready`，必须同时看 `ready_count`。
18. 视觉模型读小字、停止钮或额度条可能不稳，低置信必须记 `unknown`。

---

## 15. 实现约束

实现时按第 3.2 节文件名和第 16 节已锁定决定执行。不再保留“实现前再选”的产品项。编码细节只要不改变第 16 节的行为，可以由实现者处理，例如具体控件间距。

## 16. 已锁定的产品决定

这些决定已经写进正文。实现前不再拿出来重新选择。运行时用户操作见第 17 节。

| 决定 | 锁定值 | 正文 |
| :--- | :--- | :--- |
| 平台与界面 | Windows 本机；必须做桌面程序；PySide6；与观察循环同进程；每次启动都请求管理员权限，拒绝则退出 | 第 11、12 节 |
| 源码位置 | 本仓库 `runtime/`，只读调用技能目录中的 `task_pool.py` | 第 3.2、4.2 节 |
| 存储 | 用户目录；项目数据隔离；一次只执行一个项目 | 第 5 节 |
| 观察周期 | `5` 秒；CLI 单次超时 `15` 秒；键鼠避让 `15` 秒；叫醒确认 `180` 秒 | 第 4、7、8、9 节 |
| 叫醒 | 同一周期最多 1 个窗口；顺序为续做 > 编排入池 > 新领取 > 合入/复核 | 第 9 节 |
| 自动送令 | 第一期不做；第二期默认关闭，必须由用户打开 | 第 8.2.3、13 节 |
| 观察主路径 | 已配置的视觉模型读局部截图；OCR 不做主路径 | 第 8.2.1 节 |
| 读图门槛 | `confidence < 0.80` 或没有画面依据，记 `unknown`；单次读图超时 `20` 秒 | 第 8.2.1 节 |
| 模型接口 | OpenAI 兼容 Chat Completions；本机或远程都可以；密钥可选；观察与说明默认同址同模；未配好地址或观察模型名不开始窗口观察；观察模型必须支持工具调用，否则只截当前屏；说明超时 `15` 秒 | 第 10、8.2.2 节 |
| 发送键 | 绑定时选择 `enter` 或 `ctrl+enter`，默认 `enter` | 第 6.4、8.3 节 |
| 用户暂停和继续 | 主界面和托盘都提供暂停、继续；暂停后不观察窗口、不送令，账本仍刷新；打开项目后默认继续 | 第 9、11 节 |
| 剪贴板 | 非文本剪贴板允许覆盖并继续送令，结束后不恢复非文本内容 | 第 8.3 节 |
| 启动项目 | 启动后停在项目列表，由用户点开后再观察 | 第 5、11 节 |
| 待处理提醒 | 新增待用户处理事项时托盘气泡，并写进主界面列表 | 第 11 节 |
| 编排入池叫醒 | 编排者 `watch` 含 `add_batch` 且没有续做项、并打开 `wake_architect_batch` 时叫醒；关阶段仍提示用户另行决定 | 第 7.2、8.2.3、8.4、9 节 |
| 第一期校准 | 绑定时必须点击输入框完成校准 | 第 6.4 节 |
| 客户端默认 | Cursor、CodeBuddy、WorkBuddy、WorkBuddy AI、OpenCode 桌面端默认可送令；Codex 与 VS Code 智能体默认可观察、送令关闭；不支持 OpenCode 终端 | 第 6.1 节 |
| 复核人 | 以当前项目 `team` 和 `--next` 点名为准，不写死 Codex | 第 7.2、7.3 节 |
| 项目匹配 | 已绑定且目录名在本任务池只出现一次时，允许继续观察忙闲 | 第 6.3 节 |
| `--watch` | 允许运行时调用，接受等待满足后清除等待记录的原有副作用 | 第 4.1、4.2 节 |
| 辅助权限 | 默认只开截图、读图、补滚、展开；其余关闭 | 第 8.2.3 节 |
| 补看上限 | 每窗口每轮最多 3 次；每次滚动 3 格 | 第 8.2.2 节 |
| 功能清单 | 以第 3.3 节为完整清单 | 第 3.3 节 |
| WorkBuddy / WorkBuddy AI | 两个独立客户端；实窗未测不阻塞设计和第一期；打开后走通用读图，读不清记 `unknown` | 第 6.1、13 节 |

## 17. 运行时仍由用户完成的操作

这些是使用时的操作，不是设计分叉。程序按已锁定规则执行，不在实现前再向用户要方案选择。

1. 启动后从项目列表点开要执行的项目。
2. 登记项目、确认窗口、点击输入框完成校准，并选择发送键。
3. 自定义成员指定客户端。
4. 填写模型地址和模型名。地址可以是本机或远程 OpenAI 兼容接口。密钥可选。未填地址或观察模型名时，不开始窗口观察。
5. 按项目打开或关闭第 8.2.3 节权限，包括第二期的自动送令。需要停下时点“暂停”，恢复时点“继续”。
6. 处理第 7.3 节待用户处理事项，以及技能要求必须由 PM 拍板的事项。
7. 启动时同意管理员提权。拒绝则程序退出。

实现按本文执行。本文没有写出的产品选择，不得在编码时临时补判。
