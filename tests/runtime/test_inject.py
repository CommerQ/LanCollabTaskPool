"""RT-201 安全前台送令与现场归还引擎单元测试（design.md §8.3）。

覆盖 tasks.md RT-201 自动验收项：

1. 送令文本与 §8.3 三类固定模板逐字一致，并填入准确登记名；
2. 门禁任一项不满足时不送令（bindable=false、项目不匹配、发送钮出屏等），
   且被拦时对平台零接触；
3. 送令中途用户移动鼠标或抢焦点 → 本周期作废，``aborted_by_user=True``
   （进入用户暂停属应用层职责，见 RT-203）；
4. 失败路径只发一份回执、绝不自动连发（"询问用户"属 RT-203 应用层）；
5. 剪贴板原文不进入回执；非文本剪贴板被覆盖后不恢复。

同时锁定 §8.3 序列：激活 → 前台校验 → 校准点点击 → IME 切英文 →
键鼠复核 → 固定模板粘贴 → 150ms → 提交快捷键 → 200ms → 场景归还。

本文件补齐 tasks.md 计划未给 inject 安排的测试位
（见 docs/monitor/coverage-audit.md §五.1）；只新增测试，不改任何在制品源码。

从仓库根目录运行::

    python -m unittest discover -s tests/runtime -p "test_*.py" -v
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.inject import (  # noqa: E402
    PASTE_SHORTCUT_DELAY_SEC,
    RESTORE_DELAY_SEC,
    TEMPLATE_ARCHITECT_BATCH,
    TEMPLATE_BY_WAKE_TYPE,
    TEMPLATE_WAKE_REVIEW,
    TEMPLATE_WAKE_WORK,
    VK_CONTROL,
    VK_RETURN,
    VK_V,
    InjectionEngine,
    InjectionGate,
    InjectionTarget,
    check_injection_gate,
    render_template,
)
from runtime.snapshot import WindowState  # noqa: E402
from runtime.windows import INPUT_IDLE_AVOID_SEC  # noqa: E402

ACTOR = "Cursor"
TARGET_HWND = 200
PREV_HWND = 999
THIEF_HWND = 777

# —— design.md §8.3 模板原文（741/745/750 行），<参与者> 以登记名 Cursor 代入 ——
# 期望值按设计文档独立转录，不从 runtime/inject.py 反推：模板一旦漂移即失败。

EXPECTED_WORK = "使用 lan-collab-task-pool。你的登记名是 Cursor。先看 team，再用 status --actor Cursor --watch。返回 continue 就以自己的身份领取或续做：若 ready 含 reclaim，先 release 再重新领取；否则执行者用 claim-next 领取已就绪任务，打开 docs/queue 里的说明做完并 submit。一项在等时，其它已就绪任务继续做。必须等待时用 wait 登记；返回 waiting 就保持等待。用户决定后用 wait --clear。不要冒用其他成员，不要手改账本。"

EXPECTED_REVIEW = "使用 lan-collab-task-pool。你的登记名是 Cursor。用 status --actor Cursor --watch 看待你复核的任务。若 ready 含 merge，先在获得用户授权后把被审查提交合入主线，再 done 或 reject。不要复核自己提交的任务，不要冒用 PM，不要手改账本。"

EXPECTED_ARCHITECT = "使用 lan-collab-task-pool。你的登记名是 Cursor。先看 team 和 status --actor Cursor --watch。若返回 continue 且 ready 含 add_batch，用 add-batch 排入下一批，写清 depends_on、files_likely_touched、acceptance_criteria 和 implementation。不要冒用其他成员，不要手改账本。"


class FakePlatform:
    """Win32Platform 的脚本化替身；按序记录全部调用，供序列锁定。"""

    def __init__(self, *, foreground=None, cursor=None, clipboard=(False, ""),
                 activate_ok=True, clipboard_set_ok=True, minimized=False,
                 restore_ok=True, foreground_default=TARGET_HWND,
                 clipboard_set_fail_after=None, activate_raises_after=None):
        self._foreground = list(foreground or [])
        self._cursor = list(cursor or [])
        self._foreground_default = foreground_default
        self.clipboard_content = clipboard
        self.activate_ok = activate_ok
        self.clipboard_set_ok = clipboard_set_ok
        self.minimized = minimized
        self.restore_ok = restore_ok
        self._clipboard_set_fail_after = clipboard_set_fail_after
        self._activate_raises_after = activate_raises_after
        self._set_count = 0
        self._activate_count = 0
        self.calls = []
        self.pasted = []
        self.keys = []

    def _take(self, script, default):
        return script.pop(0) if script else default

    def get_foreground_hwnd(self):
        self.calls.append(("foreground",))
        return self._take(self._foreground, self._foreground_default)

    def clipboard_get_text(self):
        self.calls.append(("clipboard_get",))
        return self.clipboard_content

    def is_window_minimized(self, hwnd):
        self.calls.append(("minimized", hwnd))
        return self.minimized

    def restore_window(self, hwnd):
        self.calls.append(("restore", hwnd))
        return self.restore_ok

    def activate_window(self, hwnd):
        self.calls.append(("activate", hwnd))
        self._activate_count += 1
        if self._activate_raises_after is not None and self._activate_count > self._activate_raises_after:
            raise RuntimeError("activate boom")
        return self.activate_ok

    def click(self, x, y):
        self.calls.append(("click", x, y))
        return True

    def send_ime_english(self, hwnd):
        self.calls.append(("ime", hwnd))
        return True

    def get_cursor_pos(self):
        self.calls.append(("cursor",))
        return self._take(self._cursor, (-1, -1))

    def sleep(self, seconds):
        self.calls.append(("sleep", seconds))

    def clipboard_set_text(self, text):
        self.calls.append(("clipboard_set", text))
        self.pasted.append(text)
        self._set_count += 1
        if self._clipboard_set_fail_after is not None and self._set_count > self._clipboard_set_fail_after:
            return False
        return self.clipboard_set_ok

    def send_keys(self, *vk):
        self.calls.append(("keys",) + vk)
        self.keys.append(vk)
        return True


def make_target(**overrides):
    fields = dict(actor=ACTOR, hwnd=TARGET_HWND, wake_type="claim",
                  target_task_ids=["DEV-101"], click_x=30, click_y=40,
                  submit_shortcut="enter", window_rect=(0, 0, 800, 600))
    fields.update(overrides)
    return InjectionTarget(**fields)


def make_gate(**overrides):
    fields = dict(auto_send_enabled=True, user_paused=False, idle_seconds=30.0,
                  user_on_window=False, bindable=True, window_state=WindowState.IDLE,
                  project_matched=True, calibration_on_screen=True,
                  send_button_on_screen=True, window_minimized=False,
                  restore_window_allowed=False, pending_confirmation=False,
                  send_blocked_by_ledger=False, observation_ready=True)
    fields.update(overrides)
    return InjectionGate(**fields)


class TemplateLockTest(unittest.TestCase):
    """验收 1：三类模板与 design.md §8.3 原文逐字一致，只替换登记名。"""

    def test_work_template_verbatim(self):
        self.assertEqual(render_template("claim", ACTOR), EXPECTED_WORK)

    def test_resume_and_reclaim_share_work_template(self):
        for wake in ("resume", "reclaim"):
            with self.subTest(wake=wake):
                self.assertEqual(render_template(wake, ACTOR), EXPECTED_WORK)

    def test_review_templates_verbatim(self):
        for wake in ("merge", "review"):
            with self.subTest(wake=wake):
                self.assertEqual(render_template(wake, ACTOR), EXPECTED_REVIEW)

    def test_architect_template_verbatim(self):
        self.assertEqual(render_template("architect_batch", ACTOR), EXPECTED_ARCHITECT)

    def test_wake_type_mapping_locked(self):
        self.assertEqual(
            TEMPLATE_BY_WAKE_TYPE,
            {"claim": TEMPLATE_WAKE_WORK, "resume": TEMPLATE_WAKE_WORK,
             "reclaim": TEMPLATE_WAKE_WORK, "merge": TEMPLATE_WAKE_REVIEW,
             "review": TEMPLATE_WAKE_REVIEW, "architect_batch": TEMPLATE_ARCHITECT_BATCH},
        )

    def test_only_registered_name_substituted(self):
        for wake in TEMPLATE_BY_WAKE_TYPE:
            with self.subTest(wake=wake):
                rendered = render_template(wake, ACTOR)
                self.assertNotIn("{", rendered)
                self.assertNotIn("}", rendered)
                self.assertNotIn("<参与者>", rendered)
                self.assertIn(ACTOR, rendered)

    def test_unknown_wake_type_raises(self):
        with self.assertRaises(ValueError):
            render_template("self_destruct", ACTOR)


class InjectionGateTest(unittest.TestCase):
    """验收 2：门禁任一项不满足时不送令。"""

    def test_allows_when_every_condition_holds(self):
        allowed, reason = check_injection_gate(make_gate())
        self.assertTrue(allowed, reason)
        self.assertEqual(reason, "")

    def test_each_locked_condition_blocks(self):
        cases = {
            "auto_send_off": dict(auto_send_enabled=False),
            "user_paused": dict(user_paused=True),
            "pending_confirmation": dict(pending_confirmation=True),
            "ledger_blocked": dict(send_blocked_by_ledger=True),
            "not_bindable": dict(bindable=False),
            "window_busy": dict(window_state=WindowState.BUSY),
            "window_unknown": dict(window_state=WindowState.UNKNOWN),
            "project_mismatch": dict(project_matched=False),
            "idle_too_short": dict(idle_seconds=INPUT_IDLE_AVOID_SEC - 0.1),
            "user_on_window": dict(user_on_window=True),
            "minimized_without_permission": dict(window_minimized=True, restore_window_allowed=False),
            "calibration_off_screen": dict(calibration_on_screen=False),
            "send_button_off_screen": dict(send_button_on_screen=False),
        }
        for name, overrides in cases.items():
            with self.subTest(case=name):
                allowed, reason = check_injection_gate(make_gate(**overrides))
                self.assertFalse(allowed)
                self.assertTrue(reason)

    def test_acceptance_named_reasons(self):
        allowed, reason = check_injection_gate(make_gate(bindable=False))
        self.assertFalse(allowed)
        self.assertEqual(reason, "成员当前不可送令")
        allowed, reason = check_injection_gate(make_gate(project_matched=False))
        self.assertFalse(allowed)
        self.assertEqual(reason, "当前会话未确认属于本项目")
        allowed, reason = check_injection_gate(make_gate(send_button_on_screen=False))
        self.assertFalse(allowed)
        self.assertEqual(reason, "校准点或发送钮不在可见屏幕内")

    def test_idle_boundary_and_unknown(self):
        self.assertTrue(check_injection_gate(make_gate(idle_seconds=INPUT_IDLE_AVOID_SEC))[0])
        self.assertTrue(check_injection_gate(make_gate(idle_seconds=None))[0])

    def test_minimized_with_restore_permission_passes(self):
        allowed, _ = check_injection_gate(
            make_gate(window_minimized=True, restore_window_allowed=True))
        self.assertTrue(allowed)


class SendSequenceTest(unittest.TestCase):
    """§8.3 序列与回执契约（成功路径）。"""

    def setUp(self):
        self.emitted = []
        self.platform = FakePlatform(
            foreground=[PREV_HWND],
            cursor=[(10, 10), (10, 10)],
            clipboard=(True, "original"),
        )
        self.engine = InjectionEngine(self.platform, receipt_sink=self.emitted.append)
        self.target = make_target()

    def send(self, **gate_overrides):
        return self.engine.send(self.target, make_gate(**gate_overrides), receipt_id="rcpt-1")

    def test_happy_path_call_sequence(self):
        outcome = self.send()
        template = render_template("claim", ACTOR)
        self.assertEqual(outcome.receipt.outcome, "sent")
        self.assertTrue(outcome.allowed_by_gate)
        self.assertEqual(self.platform.calls, [
            ("foreground",),                        # 备份原前台
            ("clipboard_get",),                     # 备份剪贴板
            ("activate", TARGET_HWND),              # 激活目标窗口
            ("foreground",),                        # 前台复核
            ("click", 30, 40),                      # 校准点点击输入框
            ("ime", TARGET_HWND),                   # 尽量切英文
            ("cursor",),                            # 移动前光标位
            ("sleep", 0.05),
            ("foreground",),                        # 复核前台未被夺走
            ("cursor",),                            # 复核光标未移动
            ("clipboard_set", template),            # 写入固定模板
            ("keys", VK_CONTROL, VK_V),             # Ctrl+V
            ("sleep", PASTE_SHORTCUT_DELAY_SEC),
            ("keys", VK_RETURN),                    # 提交快捷键
            ("sleep", RESTORE_DELAY_SEC),
            ("clipboard_set", "original"),          # 恢复剪贴板原文
            ("activate", PREV_HWND),                # 归还原前台
        ])

    def test_receipt_fields(self):
        outcome = self.send()
        receipt = outcome.receipt
        self.assertEqual(receipt.receipt_id, "rcpt-1")
        self.assertEqual(receipt.actor, ACTOR)
        self.assertEqual(receipt.wake_type, "claim")
        self.assertEqual(receipt.target_task_ids, ["DEV-101"])
        self.assertEqual(receipt.hwnd, TARGET_HWND)
        self.assertEqual(receipt.template, render_template("claim", ACTOR))
        self.assertTrue(receipt.sent_at)
        self.assertEqual(receipt.outcome, "sent")
        self.assertEqual(receipt.detail, "")
        self.assertEqual(len(self.emitted), 1)
        self.assertIs(self.emitted[0], receipt)

    def test_receipt_id_generated_when_absent(self):
        outcome = self.engine.send(make_target(), make_gate())
        self.assertRegex(outcome.receipt.receipt_id, r"^[0-9a-f]{16}$")

    def test_target_task_ids_copied_not_aliased(self):
        ids = ["DEV-101"]
        outcome = self.engine.send(make_target(target_task_ids=ids), make_gate())
        self.assertIsNot(outcome.receipt.target_task_ids, ids)
        self.assertEqual(outcome.receipt.target_task_ids, ["DEV-101"])

    def test_receipt_to_dict_omits_empty_confirmation(self):
        outcome = self.send()
        data = outcome.receipt.to_dict()
        self.assertNotIn("confirmation", data)
        self.assertEqual(data["outcome"], "sent")

    def test_ctrl_enter_shortcut(self):
        self.target = make_target(submit_shortcut="ctrl+enter")
        self.send()
        self.assertEqual(self.platform.keys[1], (VK_CONTROL, VK_RETURN))

    def test_invalid_shortcut_falls_back_to_enter(self):
        self.target = make_target(submit_shortcut="fn+f5")
        self.send()
        self.assertEqual(self.platform.keys[1], (VK_RETURN,))

    def test_cursor_unknown_sentinel_skips_mouse_check(self):
        platform = FakePlatform(foreground=[PREV_HWND], cursor=[], clipboard=(False, ""))
        engine = InjectionEngine(platform, receipt_sink=lambda receipt: None)
        outcome = engine.send(make_target(), make_gate())
        self.assertEqual(outcome.receipt.outcome, "sent")

    def test_minimized_window_actually_minimized_restores_first(self):
        self.platform.minimized = True
        outcome = self.send(window_minimized=True, restore_window_allowed=True)
        self.assertEqual(outcome.receipt.outcome, "sent")
        calls = self.platform.calls
        self.assertIn(("minimized", TARGET_HWND), calls)
        self.assertLess(calls.index(("minimized", TARGET_HWND)),
                        calls.index(("restore", TARGET_HWND)))
        self.assertLess(calls.index(("restore", TARGET_HWND)),
                        calls.index(("activate", TARGET_HWND)))

    def test_minimized_gate_but_window_normal_skips_restore(self):
        self.platform.minimized = False
        outcome = self.send(window_minimized=True, restore_window_allowed=True)
        self.assertEqual(outcome.receipt.outcome, "sent")
        self.assertNotIn(("restore", TARGET_HWND), self.platform.calls)

    def test_blocked_gate_touches_nothing(self):
        platform = FakePlatform()
        emitted = []
        engine = InjectionEngine(platform, receipt_sink=emitted.append)
        outcome = engine.send(make_target(), make_gate(bindable=False), receipt_id="b1")
        self.assertFalse(outcome.allowed_by_gate)
        self.assertEqual(outcome.gate_reason, "成员当前不可送令")
        self.assertEqual(outcome.receipt.outcome, "blocked")
        self.assertEqual(outcome.receipt.detail, "成员当前不可送令")
        self.assertEqual(platform.calls, [])
        self.assertEqual(len(emitted), 1)


class AbortTest(unittest.TestCase):
    """验收 3：送令中途夺前台 / 动鼠标 → 本周期作废 + 用户暂停标志。"""

    def test_focus_stolen_mid_send(self):
        platform = FakePlatform(
            foreground=[PREV_HWND, TARGET_HWND, THIEF_HWND],
            cursor=[],
            clipboard=(True, "original"),
        )
        emitted = []
        engine = InjectionEngine(platform, receipt_sink=emitted.append)
        outcome = engine.send(make_target(), make_gate())
        self.assertEqual(outcome.receipt.outcome, "aborted-focus")
        self.assertTrue(outcome.aborted_by_user)
        self.assertTrue(outcome.allowed_by_gate)
        self.assertIn("作废", outcome.receipt.detail)
        self.assertEqual(platform.keys, [])                # 模板从未送出
        self.assertEqual(platform.pasted, ["original"])    # 只做了场景归还
        self.assertIn(("activate", PREV_HWND), platform.calls)
        self.assertEqual(len(emitted), 1)

    def test_mouse_moved_mid_send(self):
        platform = FakePlatform(
            foreground=[PREV_HWND],
            cursor=[(10, 10), (20, 20)],
            clipboard=(True, "original"),
        )
        emitted = []
        engine = InjectionEngine(platform, receipt_sink=emitted.append)
        outcome = engine.send(make_target(), make_gate())
        self.assertEqual(outcome.receipt.outcome, "aborted-mouse")
        self.assertTrue(outcome.aborted_by_user)
        self.assertEqual(platform.keys, [])
        self.assertEqual(platform.pasted, ["original"])
        self.assertEqual(len(emitted), 1)


class FailurePathTest(unittest.TestCase):
    """验收 4：失败 → 单回执、零按键、绝不自动连发（询问用户属 RT-203）。"""

    def _run(self, platform, **gate_overrides):
        emitted = []
        engine = InjectionEngine(platform, receipt_sink=emitted.append)
        outcome = engine.send(make_target(), make_gate(**gate_overrides))
        return outcome, emitted

    def test_activate_failure(self):
        platform = FakePlatform(foreground=[PREV_HWND], activate_ok=False,
                                clipboard=(False, ""))
        outcome, emitted = self._run(platform)
        self.assertEqual(outcome.receipt.outcome, "failed")
        self.assertEqual(outcome.receipt.detail, "焦点激活失败")
        self.assertEqual(platform.keys, [])
        self.assertIn(("activate", PREV_HWND), platform.calls)  # 场景仍归还
        self.assertEqual(len(emitted), 1)

    def test_foreground_check_failure(self):
        platform = FakePlatform(foreground=[PREV_HWND, THIEF_HWND],
                                clipboard=(False, ""))
        outcome, emitted = self._run(platform)
        self.assertEqual(outcome.receipt.outcome, "failed")
        self.assertEqual(outcome.receipt.detail, "前台窗口校验失败")
        self.assertEqual(platform.keys, [])
        self.assertEqual(len(emitted), 1)

    def test_clipboard_set_failure(self):
        platform = FakePlatform(foreground=[PREV_HWND], clipboard=(False, ""),
                                clipboard_set_ok=False)
        outcome, emitted = self._run(platform)
        self.assertEqual(outcome.receipt.outcome, "failed")
        self.assertEqual(outcome.receipt.detail, "剪贴板写入失败")
        self.assertEqual(platform.keys, [])
        self.assertEqual(len(emitted), 1)

    def test_minimized_restore_failure(self):
        platform = FakePlatform(foreground=[PREV_HWND], minimized=True,
                                restore_ok=False, clipboard=(False, ""))
        outcome, emitted = self._run(platform, window_minimized=True,
                                     restore_window_allowed=True)
        self.assertEqual(outcome.receipt.outcome, "failed")
        self.assertEqual(outcome.receipt.detail, "窗口还原失败")
        self.assertEqual(platform.keys, [])
        self.assertEqual(len(emitted), 1)


class ClipboardSafetyTest(unittest.TestCase):
    """验收 5：剪贴板原文不进回执；非文本不恢复；恢复异常只吞不改结果。"""

    def _engine(self, platform):
        emitted = []
        return InjectionEngine(platform, receipt_sink=emitted.append), emitted

    def test_non_text_clipboard_not_restored(self):
        platform = FakePlatform(foreground=[PREV_HWND], clipboard=(False, ""))
        engine, _ = self._engine(platform)
        outcome = engine.send(make_target(), make_gate())
        self.assertEqual(outcome.receipt.outcome, "sent")
        self.assertEqual(platform.pasted, [render_template("claim", ACTOR)])
        self.assertEqual(sum(1 for c in platform.calls if c[0] == "clipboard_set"), 1)

    def test_text_clipboard_restored_after_send(self):
        platform = FakePlatform(foreground=[PREV_HWND], cursor=[(10, 10), (10, 10)],
                                clipboard=(True, "secret original"))
        engine, _ = self._engine(platform)
        engine.send(make_target(), make_gate())
        self.assertEqual(platform.pasted,
                         [render_template("claim", ACTOR), "secret original"])

    def test_clipboard_original_never_in_receipt(self):
        platform = FakePlatform(foreground=[PREV_HWND], cursor=[(10, 10), (10, 10)],
                                clipboard=(True, "secret original"))
        engine, _ = self._engine(platform)
        outcome = engine.send(make_target(), make_gate())
        self.assertNotIn("secret original", outcome.receipt.template)
        self.assertNotIn("secret original", str(outcome.receipt.to_dict()))

    def test_clipboard_restore_failure_swallowed(self):
        platform = FakePlatform(foreground=[PREV_HWND], cursor=[(10, 10), (10, 10)],
                                clipboard=(True, "original"),
                                clipboard_set_fail_after=1)
        engine, _ = self._engine(platform)
        outcome = engine.send(make_target(), make_gate())
        self.assertEqual(outcome.receipt.outcome, "sent")  # 恢复失败只记错误码

    def test_focus_restore_exception_swallowed(self):
        platform = FakePlatform(foreground=[PREV_HWND], cursor=[(10, 10), (10, 10)],
                                clipboard=(False, ""), activate_raises_after=1)
        engine, _ = self._engine(platform)
        outcome = engine.send(make_target(), make_gate())
        self.assertEqual(outcome.receipt.outcome, "sent")

    def test_receipt_sink_exception_swallowed(self):
        platform = FakePlatform(foreground=[PREV_HWND], clipboard=(False, ""))

        def boom(receipt):
            raise RuntimeError("sink down")

        engine = InjectionEngine(platform, receipt_sink=boom)
        outcome = engine.send(make_target(), make_gate())
        self.assertEqual(outcome.receipt.outcome, "sent")


if __name__ == "__main__":
    unittest.main()
