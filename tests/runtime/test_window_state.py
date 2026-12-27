"""RT-111 分层窗口状态判定 + RT-102 客户端识别/过滤单元测试。

覆盖 tasks.md 自动验收项：

RT-111（design.md §8.2 八步顺序判定）：
1. 八步按顺序判定、命中即返回，矛盾或无法确认时返回 ``unknown``；
2. 审批条集合能判 ``awaiting_user``；CodeBuddy「允许完全访问」单独出现
   不因此判审批；
3. 额度条、重试条且不能确认已恢复输入时返回 ``unknown``；
4. 模型无画面依据（idle_without_evidence）时不能判 ``idle``；
5. 持续进度指示（busy_evidence / generating）时不能判 ``idle``。

RT-102（design.md §6.1/§6.2/§8.1）：
1. 按 §6.1 区分各客户端；Windows Terminal、pwsh.exe、OpenCode 终端
   （opencode.exe / opencode-cli.exe）、CodeBuddy.exe（非 CN）、VS Code
   欢迎页与普通编辑器都排除在目标窗口之外；
2. 最小化窗口判 ``unknown``（AccessDenied 的 unknown 映射属 identity 层，
   见 test_identity_and_matching.py 的范畴）；
3. 键鼠 15 秒内有输入即 ``user_active``（边界 14.9/15.0）；
4. 发送钮出屏不改变观察状态（仍可 ``idle``，拦截发生在送令门禁，
   见 test_inject.py）。

范围说明：本文件只测 windows.py 的纯层（判定、识别、过滤、谓词、候选
收集）。Win32 探针（枚举/前台/光标/剪贴板）是受守卫的薄 ctypes 包装，
其真实行为属 RT-302 全量集成验收；resolve_for_members 属 RT-101 身份
 glue，留待 test_identity_and_matching.py。

从仓库根目录运行::

    python -m unittest discover -s tests/runtime -p "test_*.py" -v
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.snapshot import ClientType, VisionReading, WindowState  # noqa: E402
from runtime.windows import (  # noqa: E402
    APPROVAL_KEYWORDS,
    BLOCK_KEYWORDS,
    EXCLUDED_PROCESSES,
    INPUT_IDLE_AVOID_SEC,
    MIN_WINDOW_AREA,
    NON_APPROVAL_PHRASE,
    WindowFacts,
    WindowInfo,
    approval_signal,
    block_signal,
    collect_candidates,
    filter_target_windows,
    identify_client,
    judge_window_state,
)

# ---------------------------------------------------------------------------
# 构造 helpers
# ---------------------------------------------------------------------------


def make_window(**overrides) -> WindowInfo:
    fields = dict(
        hwnd=100,
        title="Grok Build 1.0",
        class_name="Chrome_WidgetWin_1",
        pid=1,
        process_name="Cursor.exe",
        process_path=r"C:\Cursor\Cursor.exe",
        product_name="",
        left=0,
        top=0,
        right=800,
        bottom=600,
        is_visible=True,
        is_iconic=False,
        access_denied=False,
    )
    fields.update(overrides)
    return WindowInfo(**fields)


def make_vision(**overrides) -> VisionReading:
    fields = dict(
        current_folder="proj",
        session_title="会话",
        generating=False,
        awaiting_user=False,
        blocked_reason="",
        composer_visible=True,
        evidence="输入框可见，无阻断条",
        confidence=0.9,
        source="vision",
    )
    fields.update(overrides)
    return VisionReading(**fields)


def make_facts(**overrides) -> WindowFacts:
    """基线事实：一切正常、视觉就绪 → 应判 IDLE。"""
    fields = dict(
        actor="Cursor",
        observable=True,
        found=True,
        minimized=False,
        idle_seconds=30.0,
        user_on_window=False,
        path_verdict="match",
        vision=make_vision(),
        vision_unclear=False,
        session_wrong_project=False,
        session_unclear=False,
        blocked_reason="",
        block_recovered=False,
        composer_ready=True,
        generating=False,
        busy_evidence=False,
        approval_evidence=False,
        send_button_on_screen=True,
        idle_without_evidence=False,
    )
    fields.update(overrides)
    return WindowFacts(**fields)


# ---------------------------------------------------------------------------
# RT-102：客户端识别（design.md §6.1 表）
# ---------------------------------------------------------------------------


class IdentifyClientTest(unittest.TestCase):
    def test_cursor_requires_grok_build_title(self):
        self.assertEqual(
            identify_client(make_window(title="Grok Build 1.2.3")),
            ClientType.CURSOR.value,
        )
        self.assertIsNone(identify_client(make_window(title="some file - Cursor")))

    def test_cursor_title_match_is_case_insensitive(self):
        self.assertEqual(
            identify_client(make_window(process_name="CURSOR.EXE", title="grok build 9")),
            ClientType.CURSOR.value,
        )

    def test_codebuddy_cn_variants(self):
        win = make_window(process_name="CodeBuddy CN.exe", title="Agents")
        self.assertEqual(identify_client(win), ClientType.CODEBUDDY.value)
        empty_title = make_window(process_name="CodeBuddy CN.exe", title="  ")
        self.assertEqual(identify_client(empty_title), ClientType.CODEBUDDY.value)
        self.assertIsNone(identify_client(make_window(process_name="CodeBuddy CN.exe", title="x")))

    def test_codebuddy_cn_product_name_does_not_make_workbuddy(self):
        # 角落绘制的产品名 "WorkBuddy Code CN" 不得把它认成 WorkBuddy（§6.1）
        win = make_window(
            process_name="CodeBuddy CN.exe",
            title="Agents",
            product_name="WorkBuddy Code CN",
        )
        self.assertEqual(identify_client(win), ClientType.CODEBUDDY.value)

    def test_codebuddy_plain_is_not_a_target(self):
        # CodeBuddy.exe（非 CN）是独立产品，明确排除
        self.assertIsNone(identify_client(make_window(process_name="CodeBuddy.exe", title="Agents")))

    def test_workbuddy_variants_stay_distinct(self):
        self.assertEqual(
            identify_client(make_window(process_name="WorkBuddy.exe", title="x")),
            ClientType.WORKBUDDY.value,
        )
        self.assertEqual(
            identify_client(make_window(process_name="WorkBuddyAI.exe", title="x")),
            ClientType.WORKBUDDY_AI.value,
        )

    def test_opencode_desktop_rules(self):
        self.assertEqual(
            identify_client(make_window(process_name="opencode-desktop.exe", title="OpenCode")),
            ClientType.OPENCODE.value,
        )
        self.assertEqual(
            identify_client(
                make_window(process_name="opencode-desktop.exe", title="zzz", class_name="RuneWindow")
            ),
            ClientType.OPENCODE.value,
        )
        # 不可见的 "Rune Event Target" 辅助窗不是目标
        self.assertIsNone(
            identify_client(make_window(process_name="opencode-desktop.exe", title="Rune Event Target"))
        )
        self.assertIsNone(
            identify_client(make_window(process_name="opencode-desktop.exe", title="other"))
        )

    def test_codex_requires_product_or_path(self):
        base = dict(process_name="ChatGPT.exe", title="ChatGPT")
        self.assertEqual(
            identify_client(make_window(**base, product_name="Codex")), ClientType.CODEX.value
        )
        self.assertEqual(
            identify_client(
                make_window(**base, process_path=r"C:\x\OpenAI.Codex\app\ChatGPT.exe")
            ),
            ClientType.CODEX.value,
        )
        self.assertEqual(
            identify_client(make_window(**base, process_path=r"C:\tools\codex\ChatGPT.exe")),
            ClientType.CODEX.value,
        )
        # 普通 ChatGPT 不按标题认成 Codex
        self.assertIsNone(identify_client(make_window(**base)))

    def test_vscode_only_agent_window(self):
        self.assertEqual(
            identify_client(make_window(process_name="Code.exe", title="智能体")),
            ClientType.VSCODE_AGENT.value,
        )
        # 欢迎页与普通编辑器不是智能体窗口
        self.assertIsNone(identify_client(make_window(process_name="Code.exe", title="Welcome")))
        self.assertIsNone(
            identify_client(make_window(process_name="Code.exe", title="main.py - proj - Visual Studio Code"))
        )

    def test_excluded_processes_never_match(self):
        for proc in sorted(EXCLUDED_PROCESSES):
            with self.subTest(process=proc):
                self.assertIsNone(
                    identify_client(make_window(process_name=proc, title="Agents Grok Build 智能体 OpenCode"))
                )

    def test_empty_or_unknown_process(self):
        self.assertIsNone(identify_client(make_window(process_name="")))
        self.assertIsNone(identify_client(make_window(process_name="notepad.exe", title="x")))


class FilterTargetWindowsTest(unittest.TestCase):
    def test_keeps_only_valid_windows(self):
        windows = [
            make_window(hwnd=1),                                        # 有效
            make_window(hwnd=2, is_visible=False),                      # 不可见
            make_window(hwnd=3, title="   "),                           # 空标题
            make_window(hwnd=4, access_denied=True),                    # AccessDenied
            make_window(hwnd=5, right=100, bottom=100),                 # 面积过小
            make_window(hwnd=6, process_name="notepad.exe", title="x"), # 未识别
        ]
        kept = filter_target_windows(windows)
        self.assertEqual([w.hwnd for w in kept], [1])

    def test_area_boundary_is_inclusive(self):
        # area == MIN_WINDOW_AREA 保留；少一个像素即排除
        exact = make_window(right=MIN_WINDOW_AREA // 10, bottom=10, class_name="Chrome_WidgetWin_1")
        exact.left, exact.top, exact.right, exact.bottom = 0, 0, 192, 100  # 19200 == MIN
        self.assertEqual([w.hwnd for w in filter_target_windows([exact])], [exact.hwnd])
        small = make_window()
        small.left, small.top, small.right, small.bottom = 0, 0, 191, 100  # 19100 < MIN
        self.assertEqual(filter_target_windows([small]), [])

    def test_order_preserved(self):
        windows = [
            make_window(hwnd=10, process_name="CodeBuddy CN.exe", title="Agents"),
            make_window(hwnd=11),
        ]
        self.assertEqual([w.hwnd for w in filter_target_windows(windows)], [10, 11])

    def test_geometry_clamps_negative_rects(self):
        win = make_window(left=100, right=50, top=80, bottom=20)
        self.assertEqual((win.width, win.height, win.area), (0, 0, 0))


class CollectCandidatesTest(unittest.TestCase):
    def test_filters_by_client_type(self):
        windows = [
            make_window(hwnd=1),
            make_window(hwnd=2, process_name="CodeBuddy CN.exe", title="Agents"),
            make_window(hwnd=3, process_name="notepad.exe", title="x"),
        ]
        got = collect_candidates(windows, "Cursor", ClientType.CURSOR.value)
        self.assertEqual([c.hwnd for c in got], [1])
        self.assertEqual(got[0].actor, "Cursor")
        self.assertEqual(got[0].session_title, "Grok Build 1.0")

    def test_binding_process_narrows_case_insensitively(self):
        windows = [make_window(hwnd=1, process_name="Cursor.exe")]
        self.assertEqual(len(collect_candidates(windows, "A", ClientType.CURSOR.value)), 1)
        self.assertEqual(
            collect_candidates(windows, "A", ClientType.CURSOR.value, binding_process="CURSOR.EXE"),
            collect_candidates(windows, "A", ClientType.CURSOR.value),
        )
        self.assertEqual(
            collect_candidates(windows, "A", ClientType.CURSOR.value, binding_process="other.exe"), []
        )

    def test_binding_title_hint_is_substring(self):
        windows = [make_window(hwnd=1, title="Grok Build - 项目A"), make_window(hwnd=2, title="Grok Build - 项目B")]
        got = collect_candidates(windows, "A", ClientType.CURSOR.value, binding_title_hint="项目a")
        self.assertEqual([c.hwnd for c in got], [1])


# ---------------------------------------------------------------------------
# RT-111 前置谓词：审批条 / 阻断条
# ---------------------------------------------------------------------------


class ApprovalSignalTest(unittest.TestCase):
    def test_design_keyword_vocabulary_locked(self):
        self.assertEqual(
            frozenset(APPROVAL_KEYWORDS),
            frozenset({"allow", "run command", "approve", "accept", "确认执行", "帮我批准", "允许"}),
        )
        self.assertEqual(NON_APPROVAL_PHRASE, "允许完全访问")

    def test_each_keyword_hits(self):
        for text in ("Allow", "RUN COMMAND now", "Approve", "Accept", "确认执行", "帮我批准", "允许"):
            with self.subTest(text=text):
                self.assertTrue(approval_signal(text))

    def test_codebuddy_full_access_alone_is_not_approval(self):
        self.assertFalse(approval_signal("允许完全访问"))
        self.assertFalse(approval_signal("是否允许完全访问此目录"))

    def test_full_access_plus_real_approval_still_hits(self):
        self.assertTrue(approval_signal("允许完全访问 确认执行"))

    def test_empty_and_plain_text(self):
        self.assertFalse(approval_signal(""))
        self.assertFalse(approval_signal("   "))
        self.assertFalse(approval_signal("正在生成代码，请稍候"))


class BlockSignalTest(unittest.TestCase):
    def test_keyword_vocabulary_locked(self):
        self.assertEqual(frozenset(BLOCK_KEYWORDS), frozenset({"额度", "添加额度", "重试", "quota", "retry"}))

    def test_hits_and_misses(self):
        for text in ("额度用尽", "添加额度", "请求重试", "QUOTA exceeded", "retry later"):
            with self.subTest(text=text):
                self.assertTrue(block_signal(text))
        for text in ("", "   ", "输入框可见"):
            with self.subTest(text=text):
                self.assertFalse(block_signal(text))


# ---------------------------------------------------------------------------
# RT-111 核心：分层窗口状态判定（design.md §8.2 八步）
# ---------------------------------------------------------------------------


class JudgeLayerOrderTest(unittest.TestCase):
    """验收 1：按顺序判定、命中即返回；上层命中时下层事实不再改变结果。"""

    def test_baseline_is_idle(self):
        state, reason = judge_window_state(make_facts())
        self.assertEqual(state, WindowState.IDLE)
        self.assertEqual(reason, "输入就绪且会话属于本项目")

    def test_unsupported_beats_everything(self):
        state, reason = judge_window_state(
            make_facts(observable=False, found=False, minimized=True, idle_seconds=1.0)
        )
        self.assertEqual(state, WindowState.UNSUPPORTED)
        self.assertIn("不可观察", reason)

    def test_absent_beats_minimized(self):
        state, _ = judge_window_state(make_facts(found=False, minimized=True))
        self.assertEqual(state, WindowState.ABSENT)

    def test_minimized_beats_user_active(self):
        state, reason = judge_window_state(make_facts(minimized=True, idle_seconds=1.0))
        self.assertEqual(state, WindowState.UNKNOWN)
        self.assertIn("最小化", reason)

    def test_minimized_is_unknown_not_absent(self):
        # RT-102 验收 2：最小化 → unknown；是否还原只看 restore_window 权限
        state, reason = judge_window_state(make_facts(minimized=True))
        self.assertEqual(state, WindowState.UNKNOWN)
        self.assertIn("最小化", reason)

    def test_path_layer_beats_vision_and_session_layers(self):
        state, reason = judge_window_state(
            make_facts(path_verdict="wrong_project", vision_unclear=True, session_unclear=True)
        )
        self.assertEqual(state, WindowState.WRONG_PROJECT)
        self.assertIn("完整路径", reason)

    def test_vision_unclear_beats_session_layer(self):
        state, reason = judge_window_state(make_facts(vision_unclear=True, session_unclear=True))
        self.assertEqual(state, WindowState.UNKNOWN)
        self.assertIn("看不清", reason)

    def test_session_wrong_project_beats_session_unclear(self):
        state, reason = judge_window_state(
            make_facts(session_wrong_project=True, session_unclear=True)
        )
        self.assertEqual(state, WindowState.WRONG_PROJECT)
        self.assertIn("当前会话不属于本项目", reason)

    def test_missing_vision_is_unknown(self):
        state, reason = judge_window_state(make_facts(vision=None))
        self.assertEqual(state, WindowState.UNKNOWN)
        self.assertIn("没有可用的视觉读图结果", reason)

    def test_approval_layer_beats_block_and_busy(self):
        state, _ = judge_window_state(
            make_facts(approval_evidence=True, blocked_reason="重试", busy_evidence=True)
        )
        self.assertEqual(state, WindowState.AWAITING_USER)

    def test_block_layer_beats_busy(self):
        state, reason = judge_window_state(make_facts(blocked_reason="额度用尽", busy_evidence=True))
        self.assertEqual(state, WindowState.UNKNOWN)
        self.assertIn("阻断", reason)


class JudgeUserActiveTest(unittest.TestCase):
    """RT-102 验收 3：键鼠 15 秒内有输入即 user_active（边界锁定）。"""

    def test_idle_boundary(self):
        self.assertEqual(INPUT_IDLE_AVOID_SEC, 15.0)
        self.assertEqual(judge_window_state(make_facts(idle_seconds=14.9))[0], WindowState.USER_ACTIVE)
        self.assertEqual(judge_window_state(make_facts(idle_seconds=15.0))[0], WindowState.IDLE)
        self.assertEqual(judge_window_state(make_facts(idle_seconds=60.0))[0], WindowState.IDLE)

    def test_user_on_window_overrides_long_idle(self):
        state, reason = judge_window_state(make_facts(idle_seconds=600.0, user_on_window=True))
        self.assertEqual(state, WindowState.USER_ACTIVE)
        self.assertIn("键鼠未空闲", reason)

    def test_unreadable_idle_seconds_does_not_claim_user_active(self):
        self.assertEqual(judge_window_state(make_facts(idle_seconds=None))[0], WindowState.IDLE)

    def test_facts_property_agrees_with_judge(self):
        self.assertTrue(make_facts(idle_seconds=1.0).user_active)
        self.assertTrue(make_facts(user_on_window=True, idle_seconds=99.0).user_active)
        self.assertFalse(make_facts(idle_seconds=15.0).user_active)
        self.assertFalse(make_facts(idle_seconds=None).user_active)


class JudgeApprovalBlockTest(unittest.TestCase):
    """RT-111 验收 2/3：审批条与额度/重试条。"""

    def test_approval_evidence_flag(self):
        state, reason = judge_window_state(make_facts(approval_evidence=True))
        self.assertEqual(state, WindowState.AWAITING_USER)
        self.assertIn("审批", reason)

    def test_vision_awaiting_with_keyword(self):
        state, _ = judge_window_state(
            make_facts(vision=make_vision(awaiting_user=True, evidence="确认执行?"))
        )
        self.assertEqual(state, WindowState.AWAITING_USER)

    def test_vision_awaiting_full_access_phrase_alone_is_not_approval(self):
        # 验收 2：CodeBuddy「允许完全访问」单独出现不判审批 → 落回 IDLE
        state, _ = judge_window_state(
            make_facts(vision=make_vision(awaiting_user=True, evidence="允许完全访问"))
        )
        self.assertEqual(state, WindowState.IDLE)

    def test_awaiting_flag_false_with_keyword_is_not_approval(self):
        state, _ = judge_window_state(
            make_facts(vision=make_vision(awaiting_user=False, evidence="Accept 确认执行"))
        )
        self.assertEqual(state, WindowState.IDLE)

    def test_blocked_reason_without_recovery_is_unknown(self):
        state, reason = judge_window_state(make_facts(blocked_reason="额度用尽"))
        self.assertEqual(state, WindowState.UNKNOWN)
        self.assertIn("阻断", reason)

    def test_blocked_requires_both_recovery_and_composer_ready(self):
        # 只恢复未就绪 / 只就绪未恢复 → 仍 unknown
        self.assertEqual(
            judge_window_state(
                make_facts(blocked_reason="重试", block_recovered=True, composer_ready=False)
            )[0],
            WindowState.UNKNOWN,
        )
        self.assertEqual(
            judge_window_state(make_facts(blocked_reason="重试", block_recovered=False))[0],
            WindowState.UNKNOWN,
        )

    def test_blocked_with_recovery_and_ready_falls_through(self):
        state, _ = judge_window_state(
            make_facts(blocked_reason="重试", block_recovered=True, composer_ready=True)
        )
        self.assertEqual(state, WindowState.IDLE)

    def test_block_signal_derived_from_vision_evidence(self):
        state, _ = judge_window_state(
            make_facts(vision=make_vision(blocked_reason="", evidence="quota exceeded, 添加额度"))
        )
        self.assertEqual(state, WindowState.UNKNOWN)

    def test_vision_blocked_reason_field(self):
        state, _ = judge_window_state(
            make_facts(vision=make_vision(blocked_reason="请求重试"))
        )
        self.assertEqual(state, WindowState.UNKNOWN)


class JudgeBusyIdleTest(unittest.TestCase):
    """RT-111 验收 4/5：busy 证据链与"无依据不判 idle"。"""

    def test_generating_facts(self):
        state, reason = judge_window_state(make_facts(generating=True))
        self.assertEqual(state, WindowState.BUSY)
        self.assertIn("生成中", reason)

    def test_generating_vision(self):
        self.assertEqual(
            judge_window_state(make_facts(vision=make_vision(generating=True)))[0], WindowState.BUSY
        )

    def test_busy_evidence_beats_composer_ready(self):
        # 验收 5：VS Code 持续进度指示 → busy_evidence，即使输入框可见也不判 idle
        state, _ = judge_window_state(
            make_facts(busy_evidence=True, composer_ready=True, vision=make_vision(composer_visible=True))
        )
        self.assertEqual(state, WindowState.BUSY)

    def test_idle_without_evidence_is_unknown(self):
        # 验收 4：模型称空闲但给不出画面依据 → unknown（即使 composer_ready）
        state, reason = judge_window_state(make_facts(idle_without_evidence=True, composer_ready=True))
        self.assertEqual(state, WindowState.UNKNOWN)
        self.assertIn("画面依据", reason)

    def test_busy_beats_idle_without_evidence(self):
        self.assertEqual(
            judge_window_state(make_facts(busy_evidence=True, idle_without_evidence=True))[0],
            WindowState.BUSY,
        )

    def test_vision_composer_visible_alone_is_idle(self):
        state, _ = judge_window_state(make_facts(composer_ready=False))
        self.assertEqual(state, WindowState.IDLE)

    def test_no_composer_signal_is_unknown(self):
        state, reason = judge_window_state(
            make_facts(composer_ready=False, vision=make_vision(composer_visible=False))
        )
        self.assertEqual(state, WindowState.UNKNOWN)
        self.assertIn("无法确认输入就绪", reason)

    def test_send_button_off_screen_keeps_observation_idle(self):
        # RT-102 验收 4：发送钮出屏不改变状态判定（拦截在送令门禁，见 test_inject）
        state, _ = judge_window_state(make_facts(send_button_on_screen=False))
        self.assertEqual(state, WindowState.IDLE)


if __name__ == "__main__":
    unittest.main()
