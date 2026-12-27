"""RT-201/RT-202/RT-203 应用层送令分发与用户控制单元测试（design.md §6.4/§8.3/§8.4/§9/§4.1）。

与 test_app.py（RT-106 周期骨架/阻断路径）和 test_scheduler_and_holds.py（RT-204
调度规则）互补，本文件锁定 RuntimeApp 的**送令分发链与用户控制面**：

1. **§6.4 坐标换算**：绑定只存相对量，发送时按当前窗口矩形换算
   ``click_x = left + offset_x_ratio × width``、``click_y = bottom - offset_y_from_bottom``；
2. **_send_wake 门控与引擎三结果**：app 级门控拦截（auto_send 关/最小化/校准点
   出屏/无绑定/无发送钮）先于引擎；引擎 blocked → 通知不送；aborted_by_user →
   用户暂停 + 调度器暂停 + on_pause + 通知；成功 → begin_confirmation（基线
   in_progress、回执号）+ 「进入 180s 确认」通知；engine 缺失/无 hwnd → 静默；
3. **_dispatch_phase**：键鼠信息读取异常 → idle None 仍过门；调度门拦截
   （auto_send 关/存在未完成确认）→ 不送；无候选 → 不送；
4. **_check_pending**：effective → 清确认 + 通知；timeout → 写 hold（scheduler +
   pstore 落盘）+ 通知「允许再试」；pending → 继续等待；none → 静默；
5. **RT-203 验收 2 headless 面**：hold 挡候选 → `clear_hold` 双清
   （scheduler + holds.json）→ 下一周期 `_dispatch_phase` 重新评估并送出；
6. **用户控制**：`set_auto_send` 默认关、打开后持久化 project.json；
   `reload_bindings` 磁盘 → ParticipantBinding（坏数据按空处理）；
   `_capabilities` 绑定接线（绑定 client_type 覆盖名字预设、无绑定 unbound 地板、
   PM 豁免）；`clear_hold` 返回值语义；
7. **§4.1 human 指纹**：`status --human` 只在摘要变化/打开项目/手动刷新时重取；
   账本客户端不可用 → error 事实而非崩溃；`_rebuild_ledger` 尊重 override、
   构建失败降级 None；
8. **_explain_phase**：新增待用户处理 → 逐条气泡「[actor] text」；模型未配置 →
   事实摘要 + 「模型分析暂不可用：模型未配置」；模型就绪 → model 来源；模型
   抛异常 → 回退事实摘要；快照落盘 last-snapshot.json；无变化且无新增 → 早退。

Win32 探针（get_window_rect/is_minimized/get_foreground_hwnd/rect_on_screen/
last_input_idle_seconds）经 mock.patch.object 注入确定值；真实窗口行为留 RT-302。

从仓库根目录运行::

    python -m unittest discover -s tests/runtime -p "test_*.py" -v
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import app as app_module  # noqa: E402
from runtime import windows as win_module  # noqa: E402
from runtime.app import RuntimeApp, _Obs, _ask_key  # noqa: E402
from runtime.scheduler import WakeCandidate  # noqa: E402
from runtime.snapshot import (  # noqa: E402
    AskUserItem,
    GlobalSnapshot,
    HoldRecord,
    InputFocus,
    LedgerFacts,
    MemberSnapshot,
    ParticipantBinding,
    ScheduleState,
    VisionReading,
    WindowState,
)
from runtime.store import DEFAULT_PERMISSIONS, RuntimeStore  # noqa: E402

REPO_PATH = "D:/a/App"
RECT = (100, 50, 1100, 650)  # left, top, right, bottom


# ---------------------------------------------------------------------------
# 替身与构造 helpers
# ---------------------------------------------------------------------------


class FakeUI:
    def __init__(self):
        self.cycles = []
        self.notices = []
        self.pauses = []

    def on_cycle(self, snapshot, facts, *, list_only=False):
        self.cycles.append((snapshot, facts, list_only))

    def on_notice(self, text):
        self.notices.append(text)

    def on_pause(self, paused):
        self.pauses.append(paused)


class FakeLedger:
    def __init__(self, facts):
        self.facts = facts
        self.calls = []

    def read_cycle(self, *, want_human=False, participants=None):
        self.calls.append(want_human)
        return self.facts


class FakeEngine:
    """InjectionEngine 替身：记录调用并返回预设结果。"""

    def __init__(self, outcome=None):
        self.calls = []
        self.outcome = outcome or SimpleNamespace(
            allowed_by_gate=True, aborted_by_user=False, gate_reason=""
        )

    def send(self, target, gate, *, receipt_id=None):
        self.calls.append(
            SimpleNamespace(target=target, gate=gate, receipt_id=receipt_id)
        )
        return self.outcome


class FakeAnalyst:
    def __init__(self, ready=True, text="模型文本", raises=False):
        self._ready = ready
        self._text = text
        self._raises = raises
        self.calls = []

    @property
    def explanation_ready(self):
        return self._ready

    def configuration_hint(self):
        return "" if self._ready else "先完成模型配置"

    def explain(self, snapshot):
        self.calls.append(snapshot)
        if self._raises:
            raise RuntimeError("model timeout")
        return self._text, "model"


def make_facts(**kw) -> LedgerFacts:
    base = dict(
        project="P", participants=[], roles={}, summary={"open_count": 0},
        initialized=True, human_text="阶段：空闲",
    )
    base.update(kw)
    return LedgerFacts(**base)


def make_binding(**overrides) -> ParticipantBinding:
    fields = dict(
        client_type="cursor",
        process_name="Cursor.exe",
        confirmed_project_path=REPO_PATH,
        title_hint="Grok Build 1.0",
        input_focus=InputFocus(
            mode="relative_click", offset_x_ratio=0.25, offset_y_from_bottom=60.0
        ),
        submit_shortcut="ctrl+enter",
        confirmed_at="2026-12-25T20:00:00+0800",
    )
    fields.update(overrides)
    return ParticipantBinding(**fields)


def make_member(actor="Cursor", **overrides) -> MemberSnapshot:
    fields = dict(
        actor=actor,
        roles=["developer"],
        client_type="cursor",
        observable=True,
        bindable=True,
        window_state=WindowState.IDLE,
        hwnd=100,
        vision=VisionReading(
            current_folder="proj", session_title="s", generating=False,
            awaiting_user=False, blocked_reason="", composer_visible=True,
            evidence="输入框可见", confidence=0.9,
        ),
        schedule_state=ScheduleState.WAKE_WORK,
        schedule_reason="test",
        ready_actions=["claim"],
        ready_count=1,
        watch={"action": "continue", "ready": [{"action": "claim", "task_id": "T-1"}],
               "ready_count": 1},
    )
    fields.update(overrides)
    return MemberSnapshot(**fields)


def make_candidate(actor="Cursor", hwnd=100, wake_type="claim", task_ids=("T-1",)):
    return WakeCandidate(
        actor=actor, hwnd=hwnd, wake_type=wake_type,
        schedule_state=ScheduleState.WAKE_WORK,
        target_task_ids=list(task_ids), tier=3, next_rank=0,
        participant_index=0, reason="test",
    )


def make_align(*members):
    return SimpleNamespace(members=list(members))


def _all_keys(obj):
    """递归收集 dict 键名（落盘快照扫描用）。"""
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield str(key)
            yield from _all_keys(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _all_keys(item)


class DispatchCase(unittest.TestCase):
    """公共装配：tmp store + 已打开项目 + 假引擎 + 已开 auto_send + Win32 注入。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = RuntimeStore(Path(self._tmp.name) / "root")
        self.entry = self.store.register_project(REPO_PATH, display_name="Demo")
        self.pid = self.entry["project_id"]
        self.ui = FakeUI()
        self.ledger = FakeLedger(make_facts())
        self.app = RuntimeApp(store=self.store, ui=self.ui, ledger=self.ledger)
        self.addCleanup(self.app.close_project)
        self.assertTrue(self.app.open_project(self.pid))
        self.engine = FakeEngine()
        self.app._engine = self.engine
        self.app.set_auto_send(True)
        self.app._bindings["Cursor"] = make_binding()
        self.patch_win()

    def patch_win(self, *, rect=RECT, minimized=False, foreground=0,
                  on_screen=True, idle=60.0, idle_raises=False):
        def idle_fn():
            if idle_raises:
                raise RuntimeError("no input info")
            return idle

        for name, value in (
            ("get_window_rect", lambda hwnd: rect),
            ("is_minimized", lambda hwnd: minimized),
            ("get_foreground_hwnd", lambda: foreground),
            ("rect_on_screen", lambda r: on_screen),
            ("last_input_idle_seconds", idle_fn),
        ):
            patcher = mock.patch.object(win_module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @property
    def pstore(self):
        return self.app._pstore

    def send(self, *, candidate=None, facts=None, member=None, obs=None, idle=60.0):
        self.app._send_wake(
            candidate if candidate is not None else make_candidate(),
            facts if facts is not None else make_facts(
                rows=[{"id": "T-1", "owner": "Cursor", "status": "pending"},
                      {"id": "T-0", "owner": "Cursor", "status": "in_progress"}],
                summary={"open_count": 2},
            ),
            make_align(member if member is not None else make_member()),
            obs if obs is not None else _Obs(ready=True),
            idle,
        )

    def notices_containing(self, fragment):
        return [n for n in self.ui.notices if fragment in n]


# ---------------------------------------------------------------------------
# §6.4 坐标换算 + 成功路径
# ---------------------------------------------------------------------------


class SendWakeSuccessTest(DispatchCase):
    def test_click_point_from_calibration_offsets_and_rect(self):
        self.send()
        self.assertEqual(len(self.engine.calls), 1)
        target = self.engine.calls[0].target
        # click_x = 100 + 0.25 × (1100-100) = 350；click_y = 650 - 60 = 590
        self.assertEqual(target.click_x, 350)
        self.assertEqual(target.click_y, 590)
        self.assertEqual(target.window_rect, RECT)
        self.assertEqual(target.actor, "Cursor")
        self.assertEqual(target.hwnd, 100)
        self.assertEqual(target.wake_type, "claim")
        self.assertEqual(target.target_task_ids, ["T-1"])
        self.assertEqual(target.submit_shortcut, "ctrl+enter")  # 绑定里的提交键

    def test_gate_built_from_live_state(self):
        self.send()
        gate = self.engine.calls[0].gate
        self.assertTrue(gate.auto_send_enabled)
        self.assertFalse(gate.user_paused)
        self.assertEqual(gate.idle_seconds, 60.0)
        self.assertTrue(gate.bindable)
        self.assertEqual(gate.window_state, WindowState.IDLE)
        self.assertTrue(gate.project_matched)
        self.assertTrue(gate.calibration_on_screen)
        self.assertTrue(gate.send_button_on_screen)
        self.assertFalse(gate.window_minimized)
        self.assertFalse(gate.pending_confirmation)
        self.assertTrue(gate.observation_ready)

    def test_success_starts_confirmation_with_baseline_and_receipt(self):
        self.send()
        pending = self.app._pending
        self.assertIsNotNone(pending)
        self.assertEqual(pending.actor, "Cursor")
        self.assertEqual(pending.wake_type, "claim")
        self.assertEqual(pending.target_task_ids, ["T-1"])
        self.assertEqual(pending.baseline_in_progress, ["T-0"])  # 送令前基线
        self.assertEqual(pending.baseline_open_count, 2)
        self.assertEqual(pending.timeout_sec, 180.0)
        receipt_id = self.engine.calls[0].receipt_id
        self.assertEqual(len(receipt_id), 32)
        int(receipt_id, 16)
        self.assertEqual(pending.receipt_id, receipt_id)
        self.assertTrue(
            self.notices_containing("已向 Cursor 发送唤醒令（claim），进入 180s 确认")
        )

    def test_zero_offsets_click_at_rect_left_bottom(self):
        self.app._bindings["Cursor"] = make_binding(
            input_focus=InputFocus(mode="relative_click",
                                   offset_x_ratio=0.0, offset_y_from_bottom=0.0)
        )
        self.send()
        target = self.engine.calls[0].target
        self.assertEqual(target.click_x, RECT[0])
        self.assertEqual(target.click_y, RECT[3])


# ---------------------------------------------------------------------------
# 门控拦截（先于引擎）与引擎结果三路径
# ---------------------------------------------------------------------------


class SendWakeBlockedTest(DispatchCase):
    def assert_blocked(self, fragment):
        self.assertEqual(len(self.engine.calls), 0)
        self.assertIsNone(self.app._pending)
        self.assertTrue(self.notices_containing(fragment))

    def test_auto_send_off_blocked(self):
        self.app.set_auto_send(False)
        self.send()
        self.assert_blocked("送令被门控拦截：自动送令未打开")

    def test_user_paused_blocked(self):
        self.app.set_paused(True)
        self.send()
        self.assert_blocked("用户已暂停")

    def test_minimized_without_restore_permission_blocked(self):
        self.patch_win(minimized=True)
        self.send()
        self.assert_blocked("窗口最小化且未打开还原权限")

    def test_minimized_with_restore_permission_sends(self):
        perms = dict(self.app._permissions)
        perms["restore_window"] = True
        self.app.set_permissions(perms)
        self.patch_win(minimized=True)
        self.send()
        self.assertEqual(len(self.engine.calls), 1)

    def test_rect_off_screen_blocked(self):
        self.patch_win(on_screen=False)
        self.send()
        self.assert_blocked("校准点或发送钮不在可见屏幕内")

    def test_rect_unreadable_blocked(self):
        self.patch_win(rect=None)
        self.send()
        self.assert_blocked("校准点或发送钮不在可见屏幕内")

    def test_missing_binding_blocked(self):
        self.app._bindings.pop("Cursor")
        self.send()
        self.assert_blocked("校准点或发送钮不在可见屏幕内")

    def test_missing_send_button_blocked(self):
        member = make_member(vision=None)
        self.send(member=member)
        self.assert_blocked("校准点或发送钮不在可见屏幕内")

    def test_unbindable_member_blocked(self):
        self.send(member=make_member(bindable=False))
        self.assert_blocked("成员当前不可送令")

    def test_busy_window_blocked(self):
        self.send(member=make_member(window_state=WindowState.BUSY))
        self.assert_blocked("窗口不是 idle")

    def test_idle_below_threshold_blocked(self):
        self.send(idle=14.9)
        self.assert_blocked("键鼠未空闲满 15 秒")

    def test_user_on_window_with_low_idle_blocked(self):
        # 前台就是目标窗口且键鼠活跃：idle 检查（118 行）先于 user_on_window（120 行）
        self.patch_win(foreground=100, idle=5.0)
        self.send(idle=5.0)
        self.assert_blocked("键鼠未空闲满 15 秒")

    def test_pending_confirmation_blocked(self):
        self.app._pending = SimpleNamespace()  # 存在未完成确认（app 层镜像）
        self.send()
        self.assertEqual(len(self.engine.calls), 0)
        self.assertTrue(self.notices_containing("存在未完成的 180s 确认"))
        self.app._pending = None


class SendWakeOutcomeTest(DispatchCase):
    def test_engine_blocked_yields_notice_no_pending(self):
        self.engine.outcome = SimpleNamespace(
            allowed_by_gate=False, aborted_by_user=False, gate_reason="接口拒绝"
        )
        self.send()
        self.assertEqual(len(self.engine.calls), 1)
        self.assertIsNone(self.app._pending)
        self.assertTrue(self.notices_containing("送令被拦截：接口拒绝"))

    def test_engine_abort_pauses_app_and_scheduler(self):
        self.engine.outcome = SimpleNamespace(
            allowed_by_gate=True, aborted_by_user=True, gate_reason=""
        )
        self.send()
        self.assertTrue(self.app.paused)
        self.assertTrue(self.app._scheduler.user_paused)
        self.assertEqual(self.ui.pauses, [True])
        self.assertIsNone(self.app._pending)
        self.assertTrue(
            self.notices_containing("送令被打断（用户回到窗口），已进入暂停")
        )

    def test_no_engine_silent(self):
        self.app._engine = None
        self.send()
        self.assertEqual(self.ui.notices, [])
        self.assertIsNone(self.app._pending)

    def test_missing_actor_or_hwnd_silent(self):
        self.send(candidate=make_candidate(hwnd=0))
        self.send(candidate=make_candidate(actor=""))
        self.assertEqual(self.engine.calls, [])
        self.assertEqual(self.ui.notices, [])


# ---------------------------------------------------------------------------
# _dispatch_phase：门控输入与候选筛选
# ---------------------------------------------------------------------------


class DispatchPhaseTest(DispatchCase):
    def test_idle_probe_failure_passes_none_to_gate(self):
        self.patch_win(idle_raises=True)
        self.app._dispatch_phase(make_facts(), make_align(make_member()), _Obs(ready=True))
        self.assertEqual(len(self.engine.calls), 1)
        self.assertIsNone(self.engine.calls[0].gate.idle_seconds)

    def test_auto_send_off_no_send(self):
        self.app.set_auto_send(False)
        self.app._dispatch_phase(make_facts(), make_align(make_member()), _Obs(ready=True))
        self.assertEqual(self.engine.calls, [])

    def test_no_candidate_no_send(self):
        member = make_member(schedule_state=ScheduleState.OBSERVE)
        self.app._dispatch_phase(make_facts(), make_align(member), _Obs(ready=True))
        self.assertEqual(self.engine.calls, [])

    def test_idle_below_threshold_blocks_at_gate(self):
        self.patch_win(idle=5.0)
        self.app._dispatch_phase(make_facts(), make_align(make_member()), _Obs(ready=True))
        self.assertEqual(self.engine.calls, [])


# ---------------------------------------------------------------------------
# RT-203 验收 2 headless 面：hold → clear_hold → 下周期重评
# ---------------------------------------------------------------------------


class HoldReevaluationTest(DispatchCase):
    def test_hold_blocks_then_clear_reevaluates(self):
        facts = make_facts(
            participants=["Cursor"],
            watches={"Cursor": make_member().watch},
            rows=[{"id": "T-1", "owner": "Cursor", "status": "pending"}],
            summary={"open_count": 1},
        )
        align = make_align(make_member())
        obs = _Obs(ready=True)
        # 挂起存在 → select_wake 过滤 → 不送
        self.app._scheduler.load_holds({"T-1": {"actor": "Cursor", "action": "claim"}})
        self.pstore.add_hold("T-1", HoldRecord(
            actor="Cursor", action="claim", reason="叫醒超时，未检测到生效",
            ledger_status_at_hold="pending", created_at="2026-12-25T20:00:00",
            task_id="T-1",
        ))
        self.app._dispatch_phase(facts, align, obs)
        self.assertEqual(self.engine.calls, [])

        # 「已处理，允许再试」→ scheduler 与 holds.json 双清
        self.assertTrue(self.app.clear_hold("T-1"))
        self.assertEqual(self.app._scheduler.holds, {})
        self.assertEqual(self.pstore.load_holds(), {})

        # 下一周期重新评估 → 送出
        self.app._dispatch_phase(facts, align, obs)
        self.assertEqual(len(self.engine.calls), 1)
        self.assertIsNotNone(self.app._pending)
        self.assertTrue(
            self.notices_containing("已向 Cursor 发送唤醒令（claim）")
        )

    def test_clear_hold_unknown_key_returns_false(self):
        self.assertFalse(self.app.clear_hold("nope"))

    def test_clear_hold_store_side_only(self):
        # 仅存储层有（scheduler 内存已被重启清掉）→ 仍返回 True 并清存储
        self.pstore.add_hold("T-9", HoldRecord(
            actor="Cursor", action="claim", reason="r", ledger_status_at_hold="pending",
            created_at="2026-12-25T20:00:00", task_id="T-9",
        ))
        self.assertTrue(self.app.clear_hold("T-9"))
        self.assertEqual(self.pstore.load_holds(), {})


# ---------------------------------------------------------------------------
# _check_pending：effective / timeout / pending / none
# ---------------------------------------------------------------------------


class CheckPendingTest(DispatchCase):
    def _start_pending(self, facts=None):
        facts = facts or make_facts(
            rows=[{"id": "T-1", "owner": "Cursor", "status": "pending"}],
            summary={"open_count": 1},
        )
        self.app._pending = self.app._scheduler.begin_confirmation(
            make_candidate(), facts, "receipt-1"
        )
        return facts

    def test_effective_clears_and_notifies(self):
        self._start_pending()
        grew = make_facts(
            rows=[{"id": "T-1", "owner": "Cursor", "status": "in_progress"}],
            summary={"open_count": 1},
        )
        self.app._check_pending(grew, _Obs(states={"Cursor": WindowState.IDLE}))
        self.assertIsNone(self.app._pending)
        self.assertTrue(self.notices_containing("唤醒令已确认生效"))

    def test_timeout_writes_hold_to_scheduler_and_disk(self):
        facts = self._start_pending()
        self.app._pending.sent_at -= 300  # 超过 180s 确认窗
        self.app._check_pending(facts, _Obs(states={"Cursor": WindowState.IDLE}))
        self.assertIsNone(self.app._pending)
        self.assertIn("T-1", self.app._scheduler.holds)
        on_disk = self.pstore.load_holds()
        self.assertIn("T-1", on_disk)
        self.assertEqual(on_disk["T-1"]["ledger_status_at_hold"], "pending")
        self.assertTrue(
            self.notices_containing("Cursor 唤醒超时未生效，已加入等待处理")
        )
        self.assertTrue(self.notices_containing("允许再试"))

    def test_pending_keeps_waiting_silently(self):
        facts = self._start_pending()
        self.app._check_pending(facts, _Obs(states={"Cursor": WindowState.IDLE}))
        self.assertIsNotNone(self.app._pending)
        self.assertEqual(self.ui.notices, [])

    def test_none_is_silent(self):
        self.app._check_pending(make_facts(), _Obs())
        self.assertIsNone(self.app._pending)
        self.assertEqual(self.ui.notices, [])


# ---------------------------------------------------------------------------
# 用户控制面：set_auto_send / reload_bindings / _capabilities
# ---------------------------------------------------------------------------


class UserControlsTest(DispatchCase):
    def test_auto_send_default_off_then_persisted(self):
        # 复位：setUp 已把 auto_send=True 持久化，先写回默认再验证"默认关闭"
        self.pstore.save_permissions(dict(DEFAULT_PERMISSIONS))
        fresh = RuntimeApp(store=self.store)
        self.addCleanup(fresh.close_project)
        self.assertTrue(fresh.open_project(self.pid))
        self.assertFalse(fresh._auto_send())  # 验收 1：默认关闭
        fresh.set_auto_send(True)
        self.assertTrue(fresh._auto_send())
        self.assertTrue(
            self.pstore.load_project()["permissions"]["auto_send"]
        )  # 持久化到 project.json
        fresh.set_auto_send(False)
        self.assertFalse(
            self.pstore.load_project()["permissions"]["auto_send"]
        )

    def test_reload_bindings_from_disk(self):
        self.app._bindings = {}
        self.pstore.upsert_binding("Cursor", make_binding().to_dict())
        self.app.reload_bindings()
        binding = self.app._bindings["Cursor"]
        self.assertIsInstance(binding, ParticipantBinding)
        self.assertEqual(binding.client_type, "cursor")
        self.assertEqual(binding.input_focus.offset_x_ratio, 0.25)
        self.assertEqual(binding.submit_shortcut, "ctrl+enter")

    def test_reload_bindings_corrupt_data_falls_back_to_empty(self):
        self.pstore.save_bindings({"Cursor": "not-a-dict"})
        self.app.reload_bindings()
        self.assertEqual(self.app._bindings, {})  # 加载失败按空处理，不崩

    def test_capabilities_wires_bindings(self):
        all_on = {key: True for key in DEFAULT_PERMISSIONS}
        self.app.set_permissions(all_on)
        self.app._bindings["Cursor"] = make_binding(client_type="opencode")
        facts = make_facts(participants=["Cursor", "OpenCode", "PM"])
        caps = self.app._capabilities(facts)
        # 绑定里的 client_type 覆盖名字预设（RT-108 绑定指定客户端）
        self.assertEqual(caps["Cursor"].client_type, "opencode")
        self.assertTrue(caps["Cursor"].bindable)
        # 无绑定成员：unbound 地板
        self.assertFalse(caps["OpenCode"].bindable)
        # PM 豁免
        self.assertFalse(caps["PM"].observable)
        self.assertFalse(caps["PM"].bindable)

    def test_capabilities_without_binding_is_unbound_floor(self):
        self.app._bindings = {}
        facts = make_facts(participants=["Cursor"])
        caps = self.app._capabilities(facts)
        self.assertFalse(caps["Cursor"].bindable)
        self.assertTrue(caps["Cursor"].bindable_reason)


# ---------------------------------------------------------------------------
# §4.1 账本读取：None 客户端、human 指纹、_rebuild_ledger
# ---------------------------------------------------------------------------


class LedgerReadTest(DispatchCase):
    def test_missing_ledger_client_yields_error_fact(self):
        app = RuntimeApp(store=self.store)
        self.addCleanup(app.close_project)
        app._ledger = None
        facts = app._read_ledger(want_human=False)
        self.assertEqual(facts.error, "账本客户端不可用")
        self.assertFalse(facts.initialized)

    def test_human_refetch_only_on_summary_change_or_refresh(self):
        facts = make_facts(summary={"open_count": 1})
        ledger = FakeLedger(facts)
        app = RuntimeApp(store=self.store, ledger=ledger)
        self.addCleanup(app.close_project)
        self.assertTrue(app._human_wanted)  # 启动/打开项目时重取
        app._read_ledger(want_human=app._human_wanted)
        self.assertTrue(app._human_wanted)  # 首读建立指纹（human_text 在）
        app._read_ledger(want_human=app._human_wanted)
        self.assertFalse(app._human_wanted)  # 摘要未变 → 下周期免取
        app._read_ledger(want_human=app._human_wanted)
        self.assertFalse(app._human_wanted)
        facts.summary = {"open_count": 2}  # 摘要变化 → 重取
        app._read_ledger(want_human=app._human_wanted)
        self.assertTrue(app._human_wanted)
        app.refresh_human()  # 手动刷新 → 下周期重取
        self.assertTrue(app._human_wanted)
        # §4.1：want_human 实参序列——第三次起免取，摘要变化后恢复
        self.assertEqual(ledger.calls, [True, True, False, False])

    def test_rebuild_ledger_respects_override(self):
        app = RuntimeApp(store=self.store, ledger=self.ledger)
        self.addCleanup(app.close_project)
        app._rebuild_ledger()
        self.assertIs(app._ledger, self.ledger)

    def test_rebuild_ledger_failure_degrades_to_none(self):
        app = RuntimeApp(store=self.store)
        self.addCleanup(app.close_project)
        app._task_pool_path = "C:/x/task_pool.py"
        with mock.patch.object(app_module, "LedgerClient", side_effect=RuntimeError("boom")):
            app._rebuild_ledger()
        self.assertIsNone(app._ledger)  # §12 兜底：构建失败不崩


# ---------------------------------------------------------------------------
# _explain_phase：气泡、降级、落盘、早退
# ---------------------------------------------------------------------------


class ExplainPhaseTest(DispatchCase):
    def _snapshot(self):
        return GlobalSnapshot(
            project_id="demo", repo_path=REPO_PATH, taken_at="2026-12-25T20:00:00",
            initialized=True, ledger=make_facts(),
        )

    def _align(self, *items):
        return SimpleNamespace(ask_user=list(items))

    def test_new_ask_user_items_emit_tray_notices(self):
        snap = self._snapshot()
        align = self._align(
            AskUserItem(kind="fix_notes", text="需要补充说明", actor="Cursor"),
            AskUserItem(kind="blocked", text="账本 blocked", actor="OpenCode"),
        )
        self.app._explain_phase(snap, align)
        self.assertIn("待用户处理：[Cursor] 需要补充说明", self.ui.notices)
        self.assertIn("待用户处理：[OpenCode] 账本 blocked", self.ui.notices)

    def test_unconfigured_model_falls_back_to_fact_summary(self):
        snap = self._snapshot()
        self.app._analyst = None
        self.app._explain_phase(snap, self._align())
        self.assertEqual(snap.explanation_source, "fact-summary")
        self.assertIn("项目：demo", snap.explanation)
        self.assertIn("（模型分析暂不可用：模型未配置）", snap.explanation)

    def test_ready_model_used(self):
        snap = self._snapshot()
        analyst = FakeAnalyst()
        self.app._analyst = analyst
        self.app._explain_phase(snap, self._align())
        self.assertEqual(len(analyst.calls), 1)
        self.assertEqual(snap.explanation, "模型文本")
        self.assertEqual(snap.explanation_source, "model")

    def test_model_exception_falls_back(self):
        snap = self._snapshot()
        self.app._analyst = FakeAnalyst(raises=True)
        self.app._explain_phase(snap, self._align())
        self.assertEqual(snap.explanation_source, "fact-summary")
        self.assertIn("项目：demo", snap.explanation)

    def test_snapshot_persisted_to_disk(self):
        snap = self._snapshot()
        snap.members = [MemberSnapshot(actor="Cursor", hwnd=100)]  # 内存带 HWND
        self.app._explain_phase(snap, self._align())
        path = self.pstore.dir / "last-snapshot.json"
        self.assertTrue(path.is_file())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["project_id"], "demo")
        self.assertTrue(data["explanation"])
        # §6.2 规则 7：落盘快照不得携带 HWND（to_dict 剥离，非 asdict 展开）
        self.assertEqual(data["members"][0].get("hwnd"), None)
        for key in _all_keys(data):
            self.assertNotIn("hwnd", key.casefold())

    def test_unchanged_snapshot_and_no_new_items_early_returns(self):
        snap = self._snapshot()
        item = AskUserItem(kind="fix_notes", text="需要补充说明", actor="Cursor")
        align = self._align(item)
        # 预置：哈希与 ask 键都已是"上一周期"状态 → 无实质变化、无新增
        self.app._scheduler._last_snapshot_hash = snap.content_hash()
        self.app._last_ask_keys = {_ask_key(item)}
        analyst = FakeAnalyst()
        self.app._analyst = analyst
        self.app._explain_phase(snap, align)
        self.assertEqual(analyst.calls, [])
        self.assertEqual(snap.explanation, "")
        self.assertEqual(self.ui.notices, [])

    def test_repeated_same_items_emit_no_duplicate_notices(self):
        snap = self._snapshot()
        item = AskUserItem(kind="fix_notes", text="需要补充说明", actor="Cursor")
        align = self._align(item)
        self.app._scheduler._last_snapshot_hash = snap.content_hash()
        self.app._explain_phase(snap, align)  # 第一轮：新增 → 一条气泡
        self.assertEqual(
            len([n for n in self.ui.notices if "需要补充说明" in n]), 1
        )
        # 第二轮：同键 → 不再重复气泡（即便快照因上一轮解释落笔而"变化"）
        self.app._explain_phase(snap, align)
        self.assertEqual(
            len([n for n in self.ui.notices if "需要补充说明" in n]), 1
        )


if __name__ == "__main__":
    unittest.main()
