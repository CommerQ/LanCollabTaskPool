# 协作运行时实现覆盖核对（tasks.md × 工作树快照）

- **核对时间**：2026-12-25 约 20:00（本地）
- **引擎基线**：Git `07891ce`（main，已提交，133 项引擎测试全绿；技能副本已更新并 check 通过）
- **核对对象**：工作树中未跟踪的 `runtime/`、`tests/runtime/`、`requirements-runtime.txt` 在制品。并行会话最后写入 18:34（`scheduler.py`）；19:40 的两处变更为引擎侧分析会话所修：
  1. `runtime/ledger.py`：`list_worktrees()` 函数级 import 移到首次使用之前（原 UnboundLocalError，任何调用必崩）；
  2. `tests/runtime/test_ledger_protocol.py`：`test_list_worktrees_lists_all_entries` 移除 `@unittest.expectedFailure` 转正。
  修复后 `tests/runtime` 124 项全绿（原 expected failures=1 归零）。
- **核对方法**：tasks.md 的 RT 任务清单 × runtime 源码中的 RT 引证 × tests/runtime 测试类与计划文件清单三方对照。仅读取，未修改任何在制品。

## 一、逐任务状态（22 项）

状态：✅ 实现+测试齐备；🔶 实现就位、验证不全；❌ 测试任务基本未做。

| 任务 | 实现证据 | 测试证据 | 状态 |
|---|---|---|---|
| RT-001 骨架/数据模型 | `snapshot.py`（多处引证）、`runtime/__init__.py`；**`runtime/__main__.py` 缺失**（入口在 `app.py:1192 main()`，`python -m runtime` 不可用） | `content_hash` 两条验收**零测试**（tests/runtime 无匹配） | 🔶 |
| RT-002 双层存储/安全日志 | `store.py` | `test_store_and_projects.py` 5 类：ID 归一、注册隔离、权限默认、密钥不落盘不进日志、移除不碰业务库 | ✅ |
| RT-003 只读 CLI 协议层 | `ledger.py`（`assert_read_only` 黑名单、15s 超时、错误原文透传） | `test_ledger_protocol.py` **16 类**逐条对应验收：argv 顺序、技能查找序、显式路径优先、找不到脚本停调度、截断熔断、snapshot_changed 熔断、PM 豁免 watch、watch 必带、ready 分类、租约过期、旧池识别、CLI 错误原文、超时、工作树 git、read_cycle 基础 | ✅ |
| RT-004 阶段 0 单测 | `helpers.py` + 上述两文件 | 另有计划外 `test_app.py` | ✅ |
| RT-101 身份分类/项目匹配 | `identity.py`（分类、observable/bindable、`SEND_GATES`） | 无专测（仅作为类型被 scheduler 测试引用） | 🔶 |
| RT-102 Win32 窗口枚举 | `windows.py`（26KB） | 无专测 | 🔶 |
| RT-103 模型客户端/事实摘要 | `analyst.py`（文件头引证 RT-103/RT-301） | 无 | 🔶 |
| RT-104 截图裁剪/视觉读图 | `observe.py` + `app.py` 引证（裁剪落盘、后台收取不阻塞） | 无 | 🔶 |
| RT-105 补看工具/权限网关 | `observe_tools.py`（`NEVER_PROVIDED`、30s 点击间隔、补看上限 3） | 无 | 🔶 |
| RT-106 进程入口/主循环 | `app.py:1172` 起（单实例 mutex、提权、5s 主循环、暂停） | `test_app.py` 7 类（计划外，覆盖常量/无项目/未初始化/暂停/会话事件/打开项目/Win32 单实例） | ✅ |
| RT-107 主界面/托盘 | `ui/main_window.py`、`ui/tray.py`、`ui/adapter.py`（UiBridge）、`ui/project_dialog.py`、`ui/settings_dialog.py` | 无 Qt 测试（计划亦未含；headless 经 FakeUI 间接覆盖） | 🔶 |
| RT-108 绑定/校准向导 | `ui/calibration_dialog.py`、`identity.py:369`、`app.py:443` | 无 | 🔶 |
| RT-110 账本对齐/待用户处理 | `scheduler.py`（多处 RT-110 引证：对齐、ask-user 收集） | 部分（`test_scheduler_and_holds.py` 覆盖 gate/ask-user；计划的 `test_schedule_observe.py` 缺失） | 🔶 |
| RT-111 分层窗口状态 | `windows.py:214`（自注 pure 逻辑） | **无**（计划的 `test_window_state.py` 缺失） | 🔶 |
| RT-109 第一期单测 | — | 计划 5 个测试文件**缺 4 个**：identity_and_matching、observe_and_tools、window_state、schedule_observe | ❌ |
| RT-201 安全送令/现场归还 | `inject.py`（夺前台/动鼠标中止、场景备份归还、固定模板、回执） | **零测试**；且 tasks.md 计划文件清单本无 inject 测试位（计划自身缺口） | 🔶⚠️ |
| RT-202 叫醒裁决/180s 确认/挂起 | `scheduler.py`（`global_gate`、`begin_confirmation`、超时写 HoldRecord、holds 剪枝） | `test_scheduler_and_holds.py`：TierPriority、WakeType、Confirmation、HoldsPrune、ReviewOwner、GlobalGate 等 | ✅ |
| RT-203 UI 联动/挂起解锁 | `app.py:418`、`scheduler.py:184`、`main_window.py:628` 状态栏、`tray.py`、`settings_dialog.py` | headless 层部分（AppLayerTest）；UI 交互无测 | 🔶 |
| RT-204 第二期单测 | — | `test_scheduler_and_holds.py` 文件头自引"RT-204 自动验收项"，9 类 | ✅ |
| RT-301 中文研判/降级 | `analyst.py`、`main_window.py` 解释区（引证 RT-301） | 无 | 🔶 |
| RT-302 降级单测+集成验收 | — | `test_analyst_fallback.py` 缺失；全量集成验收未做 | ❌ |

**合计：✅ 6，🔶 14，❌ 2。** 三期代码全部就位（20/22 有实现引证），验证集中在阶段 0 与第二期调度/确认。

## 二、缺口按风险排序

1. **RT-201 inject 零测试（最高优先）**：全系统唯一向用户 IDE 窗口键入内容的模块。中止条件（夺前台、动鼠标）、剪贴板/焦点/文本现场归还、固定模板门禁、回执落盘全部只有实现没有验证。补测前需先修订 tasks.md（计划无 inject 测试位）：建议新增 RT-205 或并入 RT-204 范围。
2. **RT-111 窗口状态判定无测试**：`windows.py:214` 为 pure 分层判定，是叫醒裁决的事实基础；最易测、价值高。
3. **RT-101 身份匹配无测试**：绑定错配会导致叫醒错误窗口，属安全相关路径。
4. **RT-109 整体缺 4/5**：第一期验收闭环未建立。
5. **RT-302 + analyst 无测试**：模型降级路径未验证，第三期不可宣告完成。
6. **RT-001 收尾**：`__main__.py` 缺失；`content_hash` 验收无测试。

## 三、与计划的偏差记录

**正向偏差**（建议追认进 tasks.md）：
- `ui/adapter.py`（UiBridge）：Qt 信号与 RuntimeApp 解耦，使 headless 测试成为可能；
- `test_app.py`：计划外文件，实际覆盖 RT-106。

**负向偏差**：
- 缺 `runtime/__main__.py`、`tests/runtime/__init__.py`；
- `app.py` 53KB 职责 creeping（计划定位"[进程控制]"，现含 UI 回调、送令分发、视觉落盘）；
- 5 个计划测试文件未产出（见 RT-109/RT-302 行）。

**注意**：`tests/runtime/__init__.py` 若日后补加，须先解决与仓库根 `runtime/` 的包名遮蔽——现有用例经 `sys.path` 导入根级 `runtime` 包，加 `__init__.py` 会使默认发现将其识别为同名包并导致 `from runtime.ledger import …` 失败。当前口径：双命令分别发现（README「验证与边界」、design.md §8 已文档化）。

## 四、与引擎侧修复的兼容性

无冲突，runtime 无需改动：
- 引擎已将"须释放重领"错误结构化为 `TaskPoolReclaimRequired`（`07891ce`），`watch.ready` 的 `reclaim` 动作分类更准；runtime 侧 `WatchReadyClassificationTest` 与 `test_reclaim_maps_to_resume_wake_type` 表明其已按结构化 `action` 消费 `reclaim`（映射 RESUME 唤醒），行为兼容；
- `list_worktrees` 修复属 RT-003/RT-004 覆盖范围，修复后对应用例转正；
- 引擎 `watch()`/`register_idle_wait()` 已两阶段化（锁外跑 git），runtime 5s 轮询对全局锁的占用随之下降，只读协议契约（返回结构）未变。

## 五、建议施工顺序（供并行会话参考）

1. `tests/runtime/test_inject.py`（RT-201）：mock platform，覆盖 aborted-focus / aborted-mouse、现场归还（剪贴板、焦点、选区文本）、仅固定模板、门禁拒绝、回执发射；同步修订 tasks.md 测试位；
2. `tests/runtime/test_window_state.py`（RT-111/RT-102）：分层判定纯逻辑、键鼠 15s 空闲、出屏校验；
3. `tests/runtime/test_identity_and_matching.py`（RT-101）：预设分类、observable/bindable、冲突、路径与会话匹配、PM 处理；
4. `runtime/__main__.py`（RT-001 收尾，3 行 shim → `app.main()`）+ `content_hash` 验收测试（仅时间戳变→哈希不变；成员/任务/待处理/视觉/观察来源变→哈希立变）；
5. `tests/runtime/test_observe_and_tools.py`（RT-104/RT-105）：裁剪区、chat_tail、哈希缓存、`NEVER_PROVIDED` 强制、点击重试节流、补看上限、空闲门禁；
6. `tests/runtime/test_analyst_fallback.py` + `test_schedule_observe.py`（RT-103/RT-301/RT-110/RT-302）：OpenAI 兼容客户端 mock、工具调用探测、事实摘要、降级路径、观察周期组装；
7. RT-302 全量集成验收：按 design.md 第 13 节分期验收，在真实窗口环境做端到端演练（人工/半自动，前六步的单测不替代它）。

——本文件由引擎侧分析会话生成，作为对 `docs/monitor/design.md`（v3.20）与 `docs/monitor/tasks.md` 的只读核对快照；在制品继续演进后请以最新工作树复核。

## 更新记录

- **2026-12-25 ~20:15**：补 `tests/runtime/test_inject.py`（RT-201，35 用例，纯 fake 平台、0.002s）：
  - 验收 1：三类模板按 design.md §8.3 原文**独立转录**锁定（不从实现反推），wake_type→模板映射、仅登记名替换、未知类型抛错；
  - 验收 2：门禁 13 项逐项拦截 + 验收点名的三条原因文案 + 被拦时**平台零接触**；
  - §8.3 全序列**精确匹配**（17 步调用序、0.05/150ms/200ms 延时、Ctrl+V→快捷键、无效快捷键回退 enter、最小化先还原）；
  - 验收 3：夺前台/动鼠标中途作废、`aborted_by_user=True`、模板从未送出、场景仍归还；
  - 验收 4：激活/前台/剪贴板/还原四类失败均单回执、零按键、不连发；
  - 验收 5：非文本剪贴板不恢复、原文不进回执、恢复异常只吞不改结果、sink 异常吞掉。
  - runtime 套件 124 → **159 全绿**。§一 RT-201 行、§二.1、§五.1 的缺口就此闭合。
  - 待办仍留：tasks.md 的修订（给 inject 增设测试位，并入 RT-204 或新增任务）属并行会话规格，未代改。

- **2026-12-25 ~20:30**：补 `tests/runtime/test_window_state.py`（RT-111 + RT-102，57 用例，纯层 0.001s）。本文件是 tasks.md 计划内测试位（§一目录清单），非计划外新增：
  - **RT-111 验收 1**：八层顺序 first-hit-wins 逐级锁定（unsupported→absent→minimized→user_active→path→vision_unclear→session→vision 缺失），矛盾/无法确认一律 `unknown`；
  - **验收 2**：审批关键词表按 design 原文锁定；`vision.awaiting_user` +「允许完全访问」**单独出现不判审批**（落回 IDLE），与真审批词共存才判；`awaiting_user=False` 时仅有关键词也不判；
  - **验收 3**：额度/重试条（含从 vision.evidence 派生）→ `unknown`；仅当 `block_recovered` **且** `composer_ready` 同时成立才放行落回；审批层先于阻断层、阻断层先于 busy 层的优先级均有用例；
  - **验收 4**：`idle_without_evidence=True` + `composer_ready=True` → `unknown`（模型无画面依据不得判 idle）；busy 证据优先于该检查；
  - **验收 5**：`busy_evidence`（VS Code 持续进度指示）→ `busy`，即使输入框可见也不判 idle；
  - **RT-102 验收 1**：§6.1 识别表逐项锁定——Cursor 需 `Grok Build` 前缀标题（大小写不敏感）；`CodeBuddy CN.exe`（标题 Agents/空）与 `CodeBuddy.exe`（排除）严格区分，产品名 "WorkBuddy Code CN" 不得误认 WorkBuddy；WorkBuddy/WorkBuddy AI 分立；OpenCode 排除 `Rune Event Target`；Codex 需产品名或路径佐证、普通 ChatGPT 排除；VS Code 仅认 `智能体` 标题（欢迎页/普通编辑器排除）；8 个排除进程全 None；
  - **RT-102 验收 2**：最小化 → `unknown`（非 absent）；AccessDenied 由 `filter_target_windows` 排除（其 unknown 映射属 identity 层，文件头已注明归属）；
  - **RT-102 验收 3**：键鼠空闲 15s 边界（14.9 → `user_active`，15.0 → 放行）；`idle_seconds=None`（读不到）不误报 user_active；`user_on_window` 压过长时间空闲；
  - **RT-102 验收 4**：发送钮出屏不改变观察状态（仍 `idle`，拦截发生在送令门禁——与 test_inject.py 的门禁用例互为印证）；
  - 另锁定：`filter_target_windows` 五类排除 + 面积边界 19200 含等号 + 顺序保持 + 负矩形钳 0；`collect_candidates` 类型过滤/进程名大小写不敏感/标题 hint 子串；`approval_signal`/`block_signal` 词表与 design 原文一致。
  - runtime 套件 159 → **216 全绿**。§一 RT-111/RT-102 行、§二.2、§五.2 的缺口就此闭合。
  - 范围说明：Win32 探针（枚举/前台/剪贴板）为受守卫薄包装，真实行为留待 RT-302 集成验收；`resolve_for_members` 属 RT-101 glue，留待 test_identity_and_matching.py。

- **2026-12-25 ~20:50**：补 `tests/runtime/test_identity_and_matching.py`（RT-101，56 用例，纯规则层 0.016s）。tasks.md 计划内测试位（§一目录清单）：
  - **验收 1**：§6.2 预设名表 11 条逐字锁定；`WorkBuddy` / `WorkBuddy AI` / `CodeBuddy CN` 名字层互斥（标题混淆的窗口层防线由 test_window_state.py 识别表承担）；自定义名/空名/小写 `"pm"` → `none`；`is_pm` 精确匹配（去空白、大小写敏感）；
  - **验收 2**：PM 恒 `unsupported`（client none、不可观察不可送令）；自定义名指定客户端前 `unsupported`（理由"自定义成员尚未指定客户端"），指定后 `unbound` 地板、未确认绑定前 `bindable=False`；显式 `client_type` 覆盖名字预设、空串回退；
  - **验收 3**：同一参与者多个同项目窗口 → `conflict`（理由含"2 个同项目窗口"）；`enforce_unique_hwnd` 团队顺序先到先得、后到者 `conflict`（"已被成员 X 占用"）、`hwnd=None` 直通、三成员同窗两冲突；glue 层两成员共享同一窗口 → 后者 conflict；
  - **验收 4**：完整路径指向其他仓库 → `wrong_project`（理由含路径原文）；大小写/尾分隔符变体仍匹配；工作树路径算匹配；唯一目录名 + 已绑定 → `match`（`folder_matched=True`，**不等于完整路径证明**——另设对照用例锁定基名语义：嵌套工作树 `wt1` 的基名不构成 "App" 歧义）；同名多路径 → `unknown`；他窗同名（`other_open_folders`）→ `unknown`；唯一名未绑定 → `unknown`；match 优先于 wrong 兄弟；wrong + 未确认 → 复合理由；
  - **验收 5**：`observe_codex` / `observe_vscode_agent` 关闭 → `observable=False` 且 baseline 仍 `unbound`；`send_codex` / `send_vscode_agent` 需权限+绑定双条件才 `bindable=True`，拒绝理由含权限键名；`OBSERVATION_GATES` / `SEND_GATES` 字典逐字锁定；
  - **§6.3 路径归一**：绝对化/正斜杠/去尾分隔符、`matches_full_path` 大小写不敏感、`all_paths` 去重主库、`basenames` 分组、`folder_candidates` 大小写不敏感精确基名；
  - **glue（resolve_for_members）**：PM 与不可观察成员短路（不产生枚举工作）；`observable_actors=None` 表示不设门槛；无对应窗口 → `absent`；原始枚举（未读图）→ `unknown`"会话待核对"捕获目标；绑定 `process_name` / `title_hint` 收窄候选（不匹配 → absent）；解析条目携带 `full_path_matched` / `folder_matched` 字段；
  - **绑定契约**：`binding_from_dict` 空 dict 默认值（client none、enter、idle_signature None、InputFocus 默认）、`to_dict`/`from_dict` 往返相等、绑定键用登记名**精确匹配**（大小写/空白敏感，RT-108 验收 3 的引用语义）；
  - runtime 套件 216 → **272 全绿**。§一 RT-101 行、§二.3、§五.3 的缺口就此闭合。
  - 自查记录：初版 `test_ambiguous_folder_is_unconfirmed_unknown` 构造错误——所用路径集里 `D:/a/App/wt1` 的基名是 `wt1`，"App" 本不歧义，代码判 match 是正确行为；修正为真歧义场景（主库 + 同名工作树 `D:/b/app`）并补基名语义对照用例。引擎代码零改动。

- **2026-12-25 ~21:10**：RT-001 收尾（§五.4）：
  1. 补 **`runtime/__main__.py`**——RT-001 文件清单中唯一缺失的计划内文件；3 行 shim → `app.main()`，与 app.py 末尾 `sys.exit(main())` 约定一致。导入验证通过（`python -c "import runtime.__main__"`，guard 不触发提权/UI）。这是并行会话树内**首个新增源文件**：属计划内缺失补齐；若并行会话另有自己的版本，以其为准（内容等价，冲突面为零）。
  2. 补 **`tests/runtime/test_snapshot.py`**（RT-001 验收 1-4，51 用例；计划清单未单列 snapshot 测试文件，属计划外新增）：
     - **验收 1**：仅 `taken_at`、嵌套 `rows[].updated_at`、`ask_user[].created_at` 变化 → 哈希不变；
     - **验收 2**：成员 `window_state` / `schedule_state` / `ready_actions`、任务 `rows` / `next_items`、`ask_user` 增删、视觉字段、**观察来源**（`vision→cached`）、视觉缺失、`window_observation_ready`、`holds` 变化 → 哈希立即翻转；
     - **验收 3**：`PendingConfirmation` 记录 `merge` / `reclaim` + `baseline_in_progress` + `baseline_open_count`，默认 `timeout_sec=180.0`、`sent_at=0.0`，`from_dict({})` 默认 wake_type=claim，全字段往返相等；
     - **验收 4**：快照树递归键扫描（api_key / password / secret / token / clipboard / pixel / screenshot / image / hwnd 九类敏感键零出现）；`hwnd` 仅存内存、`MemberSnapshot.to_dict()` 排除；`VisionReading` 九字段平面契约；
     - **枚举值锁定**：WindowState 10 值、ScheduleState 6 值、WakeType 6 值、ClientType 8 值，与 RT-001 原文逐字一致；
     - **§8.2.1 视觉载荷校验**：置信度下限 0.80（边界 0.80 过、0.79 拒）、越界/缺失拒、证据空/缺失拒、三个布尔字段必须真布尔（字符串与缺失均拒）、非 dict 拒、`source` 缺省 "vision"；
     - **绑定契约**：9 字段表锁定、HWND 永不持久化、`idle_signature` 第一期限 None、`InputFocus` 往返；
     - 另锁定：`LedgerFacts.open_count`/`open_by_status` 派生与拷贝语义、`strip_timestamps` 递归且不误伤 `nested_updated_at` 类同形键、`canonical_json` 键序稳定/非 ASCII 保留/紧凑分隔符、`GlobalSnapshot` 顶层 14 键与 ledger 子字典 18 键、`member()` 查找。
     - runtime 套件 272 → **323 全绿**。§一 RT-001 行、§二.6、§五.4 缺口就此闭合。
  - **观察项（未改代码，供并行会话决策）**：`_TIMESTAMP_FIELDS` 不含 `since`（waits.json 登记时刻）与 `claimed_at`——二者经 watch 载荷进入快照时，"仅时间戳变化"会翻转哈希。是否纳入剥离清单属设计决策（等待重登记可视为实质变化），本文件未对这两种行为写测试锁定，留给规格所有者定夺。

- **2026-12-25 ~21:40**：补 `tests/runtime/test_observe_and_tools.py`（RT-104 + RT-105，66 用例，0.067s）。tasks.md 计划内测试位（§一目录清单）：
  - **RT-104 验收 1**：四块局部图 SHA-256 未变 → `submit` 直接返回 `reused=True` 且携带缓存读数，模型零重复请求；哈希只计 `MAIN_REGIONS` 四块（`chat_tail` 不入哈希；缺键与显式 `None` 等价按 `<missing>` 计）；一块图像素变化即重新请求；
  - **RT-104 验收 2**：模型抛异常（超时/看不清）→ `_read` 吞掉返回 `None`（调用方记 unknown，循环不停）；**失败读数不进缓存**——同画面再次 `submit` 不会走"哈希未变"捷径，而是真正重新请求；全 `None` 裁剪图 → 模型零调用直接 `None`；
  - **RT-104 验收 3**：`submit` 仅入队（gated 模型下实测 <0.5s 返回 pending），读图在后台线程发生（`started` 事件证实）；在途期间重复 `submit` 去重（"读图进行中"，模型不重复调用）；`poll` 未完成返回 `None`（本周期沿用上一结果）、完成后弹出 pending 并入缓存；`latest` 无缓存 `None`、有缓存 `reused=True`；
  - **RT-104 验收 4**：`capture_window` probe 注入四路径——失败 / 输出非图像 / 全黑（含 <8px 与 None 退化）→ `ok=False` + 对应原因；`capture_is_black` 以亮度阈值 12 判定；
  - **RT-104 验收 5**：裁剪几何按 §8.2.1 比例逐值锁定（sidebar 0–28% 宽、header 28–100% 宽 + 12% 高、composer 校准点 ±22% 宽 ±48px、banner 贴 composer 上方 14% 高、chat_tail 会话区底部 35%）；比例常量与 `PW_RENDERFULLCONTENT=2` 锁定；越界焦点 → 零面积盒（composer/banner），其余区域不受影响；标题栏高度钳到 `height-1`；`prepare_and_save` 的 `include_tail` 开关控制 chat_tail 去留、`save_crops` 回调收到 (actor, crops)、`OSError` 吞掉继续观察；
  - **RT-105 验收 1**：13 工具权限表逐字锁定；`NEVER_PROVIDED`（click/type/send/run_pool_write）与 `SCHEDULER_SWITCHES`（auto_send/wake_architect_batch/send_codex/send_vscode_agent）既不在工具表也被执行入口拒绝；未开权限的工具拒绝且理由含权限键名；权限中途关闭 → 下一调用即拒；未知工具拒绝；**所有工具（含 restore_view）缺 reason 一律拒绝**（8.2.2 rule 7）；
  - **RT-105 验收 2**：补滚/展开共享 3 次预算（scroll+expand+scroll 用尽后第 4 次拒绝"已达 3 次上限"）；失败/异常不消耗预算；非补看工具（switch_session、click_retry）不占预算；
  - **RT-105 验收 3**：restore_view 三路径——无执行器 → `restored=True` + 记录"视图恢复完成"；执行 `False` → `restore_failed` + 「观察后侧栏位置可能已变化」提示（失败不入 calls 记录，锁定现状）；执行抛异常 → 同失败路径不崩；
  - **RT-105 验收 4**：已看清（非 unknown）或无 visibility_gap → 补看工具不出现在模型工具面；键鼠 <15s（14.9 拒 / 15.0 过）或用户正在操作窗口 → 不滚不展开；`idle_seconds=None` 不误拦；
  - **RT-105 验收 6**：观察记录条目键集 `{actor, hwnd, tool, reason, ok, detail, seq}`（画面内容零出现），拒绝同样入记录；sink 异常吞掉不影响工具结果；
  - **click_retry 专项**：成功后 `triggers_confirmation=True`（进入 180s 确认）+ `last_click_retry_at` 经注入时钟写入；同窗 29.9s 内拒绝（"至少间隔 30 秒"）、30.0s 放行；
  - **ledger_snapshot_for_model**：只读切片——project/open_count/done_count、next/skipped 截断 20、成员仅 4 键（hwnd/wait 等敏感键零出现）、接受 `to_dict` 对象、None 输入全默认；
  - runtime 套件 323 → **389 全绿**。§一 RT-104/RT-105 行、§五.5 缺口就此闭合（RT-104 验收 5 的 `observe/` 落盘策略属 store/app 接线，本文件锁定回调契约；§8.2.3 默认权限由 test_store_and_projects.PermissionDefaultsTest 覆盖，未重复）；
  - 自查记录（全部为测试侧缺陷，引擎零改动）：首跑前修 5 处——复用记录误断言 `reading is None`（源码实际携带缓存读数）、去重测试一行无意义表达式、`ToolGateway` 构造复制 actions 字典导致两处测试注入失效（改为直连 `gateway.actions` 内部表）、一个死 helper；首跑后修 2 处——失败读测试与后台执行器竞态（改为 poll 到第二个 future 完成再断言）、Stub 闭包误引测试类方法。

- **2026-12-25 ~22:20**：补 `tests/runtime/test_analyst_fallback.py`（RT-103/RT-301）与 `tests/runtime/test_schedule_observe.py`（RT-110），共 133 用例（0.008s）。与 `test_scheduler_and_holds.py`（RT-204 唤醒梯队/确认/holds/门/应用层）互补，零重叠：
  - **test_analyst_fallback.py**（RT-103 验收 1-5 + RT-301 验收 1-3）：
    - 验收 1：空密钥**不发** Authorization 头、带密钥发 `Bearer`，本地/远程两条链路都用注入传输层跑通；
    - 验收 2：读图超时/接口报错 → `None`（调用方记 unknown），说明超时/报错/空回复 → 事实摘要回退，`read_vision` / `explain` / `supports_tool_calls` 三条路径全部不向上抛（`ModelUnavailable` 仅限未配置）；
    - 验收 3：工具探测被拒（`ToolCallRejected`）→ 缓存为不支持，`read_vision_with_tools` 回退纯读图且回退请求不带 tools；探测成功只发一次（缓存）；探测用观察模型名、带 `probe_capability`；
    - 验收 4：`sanitize_snapshot` 递归剥离 8 类密钥键（大小写/空白不敏感），`explain` 发往模型的 user 消息经实文验证不含 API Key、剪贴板原文、误接线进 summary 的密钥；事实摘要含 `当前文件夹=`、`阻断=` 文字且无 base64/像素通道；
    - 验收 5：说明模型名为空 → 与观察模型共用（同址同模型名，payload 实文验证）；
    - RT-301：四节固定结构 + System Prompt 硬约束（不得输出可复制执行的终端修改命令、不得把"窗口开始生成"等同于"已完成/已复核通过"）逐字锁定；`snapshot_changed` 按 content_hash 判定（首周期 True、同内容 False、实质变化 True、仅 `taken_at` 变化 False）；
    - 另锁定：读图 20s / 说明 15s 超时值、chat payload 契约（stream=False、temperature=0.2、ensure_ascii=False 中文原样）、`tool_calls` 只认首个元素、`_extract_json_object` 的 ``` 围栏/无花括号/非法 JSON/非对象四路径、`_urllib_transport` 错误分类（4xx+tool 字样 → `ToolCallRejected`；500 带 tool 字样仍是普通错；URLError → unreachable；非 JSON/非对象 → RuntimeError）——用 `mock.patch urllib.request.urlopen` 全路径覆盖，不发真实网络请求。
  - **test_schedule_observe.py**（RT-110 验收 1-5，`Scheduler.align` 全分支）：
    - 验收 1：PM 豁免观察与 watch；不可送令成员账本状态（watch/wait/allowed/ready_actions）照常展示、schedule_reason=bindable_reason；可观察成员窗口状态并存；`in_progress` 任务与 busy 窗口同时展示（HOLD）；
    - 验收 2：成员级 7 类待用户处理（window_anomaly 五异常态逐一、blocked、task_blocked、fix_notes、fix_notes_unknown 截断不可知、wait_user、vision_blocked、unknown_action）+ 全局 6 类（pool_not_initialized、no_initial_commit 双来源、next_to_pm、next_to_unbindable、no_independent_reviewer、phase_close）全部命中并锁定 kind/text/task_id；健康项目 ask_user 为空；
    - 验收 3：所有 WAKE_*/HOLD/ASK_USER 态 schedule_reason 非空（展示原因；align 零副作用，送令属 select_wake/app）；
    - 验收 4：空队列 + 编排者 add_batch → phase_close「阶段关闭仍由用户决定」；非空队列不提示；
    - 验收 5：租约提示原样进快照、调度器 holds 不变（不代调 reclaim）；
    - 判定表全分支：fix_notes > until=user > 截断 > 未知动作 > blocked 的覆盖顺序、busy 三态 hold、idle+bindable+三开工动作 wake_work、全 holds 过滤落 observe、部分 holds 仍醒、编排者 add_batch 独立 wake_architect（权限关/批次 hold 两道门槛）、`add_batch+claim` **仍独立**（tasks.md 原文「即使同时还有 claim」）、`add_batch+resume` 不独立先开工、--next 点名 merge/review 的 wake_review 与 owner 豁免、仅 review 不触发开工、observe 兜底四理由逐字；
    - `build_snapshot` 装配（holds 拷贝语义、ledger_error、开关位）与 `snapshot_changed` 闭环。
  - runtime 套件 389 → **522 全绿**；引擎套件 133 复跑全绿（无交叉影响）。§一 RT-103/RT-110/RT-301 行、§五.6 缺口就此闭合。
  - 自查记录（4 处全部为测试侧缺陷，引擎零改动）：① sanitize 断言在去空格文本里找带空格子串；② `_extract_tool_call` 契约是只认首个元素，测试把合法项放在非 dict 之后；③ change-detection 的"仅时间戳"样本忘了继承前一拍的 BUSY 状态；④ **误读规格**——`add_batch+claim` 按 tasks.md 原文仍属独立补队列（WAKE_ARCHITECT），初版测试反向断言 WAKE_WORK，已按规格改为双用例（+claim 仍独立 / +resume 不独立）。

- **2026-12-25 ~22:50**：RT-302 **自动化半闭合**（§五.6 收尾 + §五.7 前置核对；`test_analyst_fallback.py` 77 用例 + `test_schedule_observe.py` 56 用例，见上条）。两项矩阵核对结果：
  - **§13 第二期「规则测试至少覆盖」14 项——全部有测试位**：成员分类 / `observable` / `bindable` / 项目匹配 → test_identity_and_matching；技能目录查找 / `watch.ready` / CLI 15s / 租约 12h → test_ledger_protocol；`snapshot_changed` → test_schedule_observe + test_snapshot（content_hash）；叫醒优先级 / 确认结果 / `holds.json` → test_scheduler_and_holds；用户活动 / **模型无依据不得判 idle** → test_window_state（RT-111 验收 4/5 busy 证据链）；权限默认值 / 辅助权限默认 → test_store_and_projects；未打开工具被拒绝 / 补看次数上限 → test_observe_and_tools。
  - **§16 锁定值——全部有测试锁定**：CYCLE_SECONDS=5（test_app）、CLI_TIMEOUT_SEC=15（test_ledger_protocol）、键鼠避让 15（test_window_state）、确认窗口 180（test_app）、置信度下限 0.80（test_snapshot）、读图 20s / 说明 15s（test_analyst_fallback）、发送键默认 enter（test_snapshot）、补看 3 次×3 格 / click_retry 间隔 30s（test_observe_and_tools）、叫醒四梯队顺序（test_scheduler_and_holds）。
  - **RT-302 验收 1（全部单元测试通过）达成**：runtime 522 + 引擎 133 全绿。
  - **剩余仅手工半**：design.md §13 第二期原文明示「窗口枚举、截图读图、补滚恢复和前台送令用手工验收」；§五.7 的端到端演练需真实 IDE 窗口环境与操作者（含管理员提权、绑定校准点击、真实模型地址），本会话无法替代执行。执行时按 §13 第一期 1-7 / 第二期 1-8 / 第三期 1-3 逐条核对；第三期三条已有单元级契约锁定（脱敏输入、降级不触发送令、观察送令不受说明失败影响），但真实窗口演练仍是验收前提。§一 RT-302 行的 ❌ 就此改为「自动化半闭合，手工集成验收待做」。

- **2026-12-25 ~23:20**：补 `tests/runtime/test_binding_flow.py`（RT-108 headless 持久化链，19 用例，0.087s；计划外新增——tasks.md RT-108 文件清单本无测试位）。闭合 §一 RT-108 行的可自动化部分：
  - **验收 2（bindings.json 字段表）**：按 `CalibrationDialog._save_binding` 的装配形状落盘——9 字段表逐字锁定、`offset_x_ratio=0.62` / `offset_y_from_bottom=48.0` 浮点保留、`confirmed_project_path` 完整路径、`idle_signature` 为 null、`enter`/`ctrl+enter` 两种提交快捷键、中文 title_hint/session_hint 经 JSON 往返无损、原始文件递归扫描零 hwnd 键、`binding_from_dict` 磁盘往返相等、同键 upsert 覆盖；
  - **验收 3（键大小写）**："Cursor" 与 "cursor" 磁盘共存为两个独立键互不覆盖；键与 `team.participants` 登记名逐字一致（含 "CodeBuddy CN" 空格形态）；`binding_key_matches_participant` 大小写敏感磁盘级复核；
  - **验收 4（重启找回）**：全新 `RuntimeStore` 实例（模拟重启）→ 项目注册表存活、同 dir 重开 → 磁盘绑定重解析与重启前**逐字段相等**（state/hwnd/candidates/理由）；`process_name` 不匹配 → absent 不崩溃；`title_hint` 排除同客户端异标题窗口（candidates 精确到 [100]）；remove 后重启 → 无幽灵绑定；
  - **验收 5 数据面**：校准未完成 → 向导拒绝落盘（UI 层）→ 数据面表现为空 dict + bindings.json 不存在；无绑定成员的解析永不携带 `full_path_matched`/`folder_matched` 证明；跨项目绑定互不可见；`remove_binding` 不存在的键不改写磁盘文件；
  - **范围说明**：校准点击钩子（`_poll_tick`/`_in_client_area`）、客户区内校验提示与偏移量现场计算（`(click_x-left)/width`、`bottom-click_y`）属真实窗口行为，按 RT-109「窗口枚举、截图读图……用手工验收」口径留待 RT-302；本文件不导入 PySide6，无 Qt 环境可运行。§一 RT-108 行就此从「无测试」改为「headless 链闭合，对话框 Win32 半留手工」；
  - 自查记录（1 处，测试侧）：初版用 `assertIsNone(remove_binding("nobody"))` 锁语义，但 `remove_binding` 恒返回 None——断言空转；改为锁定"删除不存在键时磁盘文件零改写"。引擎代码零改动。
  - runtime 套件 522 → **541 全绿**。至此 §五施工顺序 #1-#6 与其波及的全部 headless 缺口闭合，仅剩 #7（RT-302 手工集成验收，需真实窗口环境与操作者）。

- **2026-12-25 ~23:55**：补 `tests/runtime/test_dispatch_flow.py`（RT-201/RT-202/RT-203 应用层送令分发与用户控制，48 用例，0.377s；计划外新增——与 test_app.py 的周期骨架/阻断路径、test_scheduler_and_holds.py 的调度规则互补零重叠）。**并借此发现并修复一个真引擎缺陷**：
  - **引擎缺陷修复（`runtime/app.py` `_explain_phase`，ride 未跟踪树，同 ledger.py 先例）**：快照落盘原为 `save_snapshot(dataclasses.asdict(snapshot))`——`save_snapshot` 对入参调 `.to_dict()`，收到纯 dict 必抛 AttributeError，被外层 except 静默吞掉 → **`last-snapshot.json` 从未写出过**（RT-106/§11 持久化链断裂且无感知，每周期日志刷「保存快照失败」）。修复为传对象本体 `save_snapshot(snapshot)`（store.py 契约不动，已还原试探性改动）。顺带钉住 §6.2 规则 7 隐私契约：`asdict` 展开会把 `MemberSnapshot.hwnd` 写盘，`to_dict()` 才会剥离——新测试在磁盘 JSON 上递归扫描零 hwnd 键。
  - **§6.4 坐标换算**：绑定只存相对量，发送时按当前矩形换算——rect (100,50,1100,650) + offsets (0.25, 60px) → click (350, 590) 实测锁定；零偏移 → 矩形左下/底边；提交快捷键取自绑定（ctrl+enter）。
  - **门控构造与拦截**：InjectionGate 14 字段全表锁定（auto_send/paused/idle/bindable/window_state/project_matched/calibration/send_button/minimized/pending/ledger/observation_ready）；13 类拦截全部先于引擎且带对应通知——auto_send 关、用户暂停、最小化无还原权限、出屏、rect 不可读、无绑定、无发送钮、不可送令、busy 窗口、idle<15s、前台同窗+低 idle、存在未完成确认；最小化+还原权限放行。
  - **引擎三结果**：blocked → 通知「送令被拦截」不送；aborted_by_user → app+scheduler 双暂停 + on_pause + 通知；成功 → begin_confirmation（基线 in_progress 行、32-hex 回执号与引擎一致、180s 确认通知）。engine 缺失/无 actor/无 hwnd → 静默。
  - **_dispatch_phase**：键鼠探针异常 → idle None 仍过门（gate.idle_seconds None 锁定）；auto_send 关/无候选/idle 不足 → 不送。
  - **RT-203 验收 2 headless 面**：hold 挡候选（select_wake 过滤）→ `clear_hold` 双清（scheduler 内存 + holds.json）→ 下一周期重评估送出；返回值语义（含仅存储层有 hold 的情况）。
  - **_check_pending**：effective → 清确认 + 「已确认生效」；timeout → hold 写 scheduler **并落盘**（ledger_status_at_hold 快照值）+ 「允许再试」通知；pending → 静默续等；none → 静默。
  - **用户控制面**：`set_auto_send` 默认关→打开→持久化 project.json→关闭（先复位 setUp 污染再验默认）；`reload_bindings` 磁盘→ParticipantBinding 对象、坏数据按空处理不崩；`_capabilities` 绑定 client_type 覆盖名字预设、无绑定 unbound 地板（理由非空）、PM 豁免。
  - **§4.1 human 指纹**：want_human 实参序列 [True, True, False, False] 锁定（摘要变化/refresh_human 才重取）；账本客户端不可用 → error 事实非崩溃；`_rebuild_ledger` 尊重 override、构建失败降级 None（§12 兜底）。
  - **_explain_phase**：新增待用户处理 → 逐条托盘气泡「[actor] text」；模型未配置 → 事实摘要 + 「模型分析暂不可用：模型未配置」；模型就绪 → model 来源；模型抛异常 → 回退事实摘要；哈希与 ask 键双预置 → 早退（零模型调用、零气泡）；同键次轮不重复气泡。
  - Win32 探针（get_window_rect/is_minimized/get_foreground_hwnd/rect_on_screen/last_input_idle_seconds）经 `mock.patch.object` 注入确定值，真实窗口行为留 RT-302。
  - runtime 套件 541 → **589 全绿**；引擎套件 133 复跑全绿（app.py 改动无回归）。§一 RT-201/RT-203 的应用层 glue 缺口就此闭合。
  - 自查记录：首跑 2 失败——① 测试自相矛盾（pending 哨兵与 assert_blocked 的 `_pending is None` 断言冲突，改内联断言）；② **即上述真缺陷**（快照落盘 AttributeError 被吞），引擎修复为 app.py 调用点一行。

- **2026-12-26 ~00:30**：补 `tests/runtime/test_cycle_integration.py`（RT-106/RT-110 全链路周期集成，12 用例，0.144s；计划外新增）。**并借此发现并修复第三个真引擎缺陷**：
  - **引擎缺陷修复（`runtime/app.py` `_observe` 路径集类型错误，ride 未跟踪树）**：`paths = normalize_repo_with_git(...)` 返回 **str**，却被传入 `resolve_member_windows`/`match_folder_only`（需要 `ProjectPaths` 的 `.folder_candidates()`/`.matches_full_path()`）。后果分两层：① 视觉读出目录名后的**二次解析一触即 AttributeError**——第一遍带 prev 读数时（app.py:790，无 try 包裹）**整个周期崩**（cycle() 吞住刷「主循环异常」通知，§6.3 文件夹匹配永远无法落地）；第二遍（app.py:827，有 try）**静默失败**刷「二次窗口解析失败」。直接证据：`match_folder_only('D:/a/App', 'App', bound=True)` → `AttributeError: 'str' object has no attribute 'folder_candidates'`；ProjectPaths 形态 → `match`。修复：`_observe` 内构造 `ProjectPaths(repo_path=normalize_repo_with_git(...), worktrees=list_worktrees(...))`（§6.3 规则 1 主库+工作树路径集，RT-003 list_worktrees 正是为此而备），imports 补 `ProjectPaths`/`list_worktrees`。
  - **观察项（未改，供并行会话决策）**：修复后每周期跑 2 个 git 子进程（rev-parse + worktree list）——§14 风险 16 警示循环内 CLI 开销；git 本地命令轻量但可按项目缓存路径集（repo 变更时失效），属优化决策。
  - **场景 A（无视觉完整周期）**：facts→caps→观察（UNKNOWN 待核对）→对齐（window_anomaly + 托盘气泡「窗口状态 unknown」）→门控不送（窗口非 idle）→事实摘要降级→**last-snapshot.json 落盘且递归扫描零 hwnd 键**（§6.2 规则 7 端到端回归锁，覆盖上一条缺陷的修复路径）；holds 剪枝接线（过期 hold 同周期 scheduler+holds.json 双清，步骤 7）；账本读取抛错 → cycle() 容纳 + 通知 + 锁释放 + 下周期恢复（§12）。
  - **场景 B（视觉两遍解析）**：第一周期 UNKNOWN + 截图提交失败静默；视觉读数落地（current_folder="App"）后第二周期 → 文件夹匹配 → **IDLE + folder_matched** → 对齐 WAKE_WORK → 门控 14 条件全过 → FakeEngine 收令（actor/hwnd/wake_type/坐标）→ begin_confirmation + 180s 通知；**歧义目录名（主库+同基名工作树）→ 保持 UNKNOWN 永不送令**（§6.3 规则 4 的端到端验证——修复前此场景第二周期必崩）。
  - **落盘/回执/控制面**：`_save_crops` 写 observe/{actor}_{region}.png、None 跳过、无 pstore 静默；`_persist_receipt` dict 与 dataclass 双形态各写一行 receipts.jsonl、None 无操作；`manual_refresh` 置 human_wanted；`set_task_pool_path` 更新状态且不动 ledger override。
  - runtime 套件 589 → **601 全绿**；引擎套件 133 复跑全绿。§一 RT-106 的全链路接线验证就此闭合（周期骨架 test_app + 分发链 test_dispatch_flow + 端到端 test_cycle_integration 三层互补）。
  - 自查记录：首跑即绿（修复先行，缺陷证据以直接片段固化）；测试侧清理 4 处——setUp 参数残留、死占位行、条件断言 ugly、helper 重命名遗漏。



- **2026-12-27**：RT-109/RT-302 收尾——新增 `tests/runtime/test_vision_and_identity.py`（47 用例：Win32 探针、视觉配置缺失降级、`sanitize_snapshot`、`identify_client` 边）与 `tests/runtime/test_e2e_fallback.py`（9 用例：§12 兜底）。runtime 套件 612 → **659 全绿**。tasks.md 文件列已同步登记 `test_inject.py`（RT-201）、`test_vision_and_identity.py`（RT-109）、`test_e2e_fallback.py`（RT-302），2026-12-25 所留"给 inject 增设测试位"待办就此闭合（并入对应实现任务行，不新增任务）。
