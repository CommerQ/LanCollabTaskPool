"""RT-106/RT-110 全链路周期集成测试：`_cycle_once` 步骤 5-13 端到端接线（design.md §9）。

与 test_app.py（周期骨架/阻断路径）、test_dispatch_flow.py（分发链单元面）互补，
本文件用假账本 + 假观察器 + 注入 Win32 探针跑**完整周期**，专抓「单元测不到、
只有接线才暴露」的缺陷：

- 场景 A（无视觉）：facts → caps → 观察（UNKNOWN 待核对）→ 对齐（ask_user
  window_anomaly + 托盘气泡）→ 快照 → 门控不送 → 事实摘要 → **last-snapshot.json
  落盘且零 hwnd 键**（§6.2 规则 7 的端到端回归锁）；
- 场景 B（视觉两遍解析）：第一周期 UNKNOWN + 截图提交（失败静默）；第二周期
  上一周期读数带目录名 → §6.3 文件夹匹配 → IDLE + folder_matched → 对齐
  WAKE_WORK → 门控全过 → FakeEngine 收令 → begin_confirmation + 180s 通知。
  **本场景曾暴露真缺陷**：`_observe` 把 `normalize_repo_with_git` 的 str 当
  ProjectPaths 传入 `resolve_member_windows`，文件夹匹配一触即 AttributeError；
- 异常容纳：账本读取抛错 → cycle() 吞住 + 通知，锁释放，下周期恢复正常；
- holds 剪枝接线：过期 hold 同周期从 scheduler 与 holds.json 双清（步骤 7）；
- `_save_crops`（RT-104 落盘、None 跳过）、`_persist_receipt`（§5.2 回执
  jsonl、dict/dataclass 双形态）、`manual_refresh`、`set_task_pool_path`。

从仓库根目录运行::

    python -m unittest discover -s tests/runtime -p "test_*.py" -v
"""
import json
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from runtime import app as app_module  # noqa: E402
from runtime import windows as win_module  # noqa: E402
from runtime.app import RuntimeApp  # noqa: E402
from runtime.snapshot import (  # noqa: E402
    HoldRecord,
    InputFocus,
    LedgerFacts,
    ParticipantBinding,
    VisionReading,
    WindowState,
)
from runtime.store import RuntimeStore  # noqa: E402
from runtime.windows import WindowInfo  # noqa: E402

REPO_PATH = "D:/a/App"
RECT = (100, 50, 1100, 650)


# ---------------------------------------------------------------------------
# 替身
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


class BoomLedger:
    def read_cycle(self, *, want_human=False, participants=None):
        raise RuntimeError("ledger exploded")


class FakeEngine:
    def __init__(self):
        self.calls = []

    def send(self, target, gate, *, receipt_id=None):
        self.calls.append(SimpleNamespace(target=target, gate=gate,
                                           receipt_id=receipt_id))
        return SimpleNamespace(allowed_by_gate=True, aborted_by_user=False,
                               gate_reason="")


class FakeObserver:
    """VisionObserver 替身：latest 返回预置读数（None = 尚无结果）。"""

    def __init__(self):
        self.reading = None
        self.submitted = []

    def latest(self, actor, hwnd):
        if self.reading is None:
            return None
        return SimpleNamespace(reading=self.reading, reused=True, reason="cached")

    def poll(self, actor, hwnd):
        return None

    def submit(self, actor, hwnd, crops):
        self.submitted.append((actor, hwnd, crops))

    def prepare_and_save(self, actor, image, *args, **kwargs):
        return {}

    def shutdown(self):
        pass


class FakeVisionAnalyst:
    observation_ready = True

    @property
    def explanation_ready(self):
        return False

    def configuration_hint(self):
        return ""


def cycle_facts(**kw) -> LedgerFacts:
    base = dict(
        project="Demo",
        participants=["Cursor"],
        roles={"developer": {"names": ["Cursor"]}},
        summary={"open_count": 1},
        watches={"Cursor": {
            "action": "continue",
            "ready": [{"action": "claim", "task_id": "T-1"}],
            "ready_count": 1,
            "allowed": ["claim"],
            "text": "阶段：可开工",
        }},
        rows=[{"id": "T-1", "owner": "", "status": "pending"}],
        next_items=[], skipped_items=[],
        initialized=True, human_text="阶段：空闲",
    )
    base.update(kw)
    return LedgerFacts(**base)


def make_binding() -> ParticipantBinding:
    return ParticipantBinding(
        client_type="cursor",
        process_name="Cursor.exe",
        confirmed_project_path=REPO_PATH,
        title_hint="Grok Build 1.0",
        input_focus=InputFocus(mode="relative_click",
                               offset_x_ratio=0.25, offset_y_from_bottom=60.0),
        submit_shortcut="enter",
        confirmed_at="2026-12-25T20:00:00+0800",
    )


def make_window(hwnd=100) -> WindowInfo:
    return WindowInfo(
        hwnd=hwnd, title="Grok Build 1.0", class_name="Chrome_WidgetWin_1",
        pid=1, process_name="Cursor.exe", process_path=r"C:\Cursor\Cursor.exe",
        left=0, top=0, right=800, bottom=600, is_visible=True,
    )


def _all_keys(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield str(key)
            yield from _all_keys(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _all_keys(item)


# ---------------------------------------------------------------------------
# 全链路周期
# ---------------------------------------------------------------------------


class CycleIntegrationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store_root = Path(self._tmp.name) / "root"
        self.store = RuntimeStore(self.store_root)
        self.entry = self.store.register_project(REPO_PATH, display_name="Demo")
        self.pid = self.entry["project_id"]
        self.store.get_project_store(self.pid).upsert_binding(
            "Cursor", make_binding().to_dict()
        )
        self.ui = FakeUI()
        self.facts = cycle_facts()
        self.ledger = FakeLedger(self.facts)
        self.app = RuntimeApp(store=self.store, ui=self.ui, ledger=self.ledger)
        self.addCleanup(self.app.close_project)
        self.assertTrue(self.app.open_project(self.pid))
        self.app.set_auto_send(True)
        self.engine = FakeEngine()
        self.app._engine = self.engine
        self.patch_win()
        # 仓库路径解析：避免真 git 子进程
        patcher = mock.patch.object(app_module, "normalize_repo_with_git",
                                    lambda path: REPO_PATH)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(app_module, "list_worktrees",
                                    lambda path: [])
        patcher.start()
        self.addCleanup(patcher.stop)

    def patch_win(self, *, rect=RECT, minimized=False, foreground=0,
                  on_screen=True, idle=60.0):
        for name, value in (
            ("get_window_rect", lambda hwnd: rect),
            ("is_minimized", lambda hwnd: minimized),
            ("get_foreground_hwnd", lambda: foreground),
            ("rect_on_screen", lambda r: on_screen),
            ("last_input_idle_seconds", lambda: idle),
        ):
            patcher = mock.patch.object(win_module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def arm_windows(self, *windows):
        patcher = mock.patch.object(win_module, "enum_top_windows",
                                    lambda: list(windows))
        patcher.start()
        self.addCleanup(patcher.stop)

    @property
    def pstore(self):
        return self.app._pstore

    # -- 场景 A：无视觉的完整周期 ------------------------------------------

    def test_full_cycle_without_vision(self):
        self.arm_windows(make_window())
        self.app.cycle()
        self.assertEqual(len(self.ui.cycles), 1)
        snapshot, facts, list_only = self.ui.cycles[0]
        self.assertFalse(list_only)
        self.assertEqual(snapshot.member("Cursor").window_state, WindowState.UNKNOWN)
        member = snapshot.member("Cursor")
        self.assertEqual(member.schedule_state.value, "observe")
        self.assertIn("待核对", member.window_reason)
        # §7.3：UNKNOWN 异常态 + 就绪工作 → window_anomaly + 托盘气泡
        kinds = [item.kind for item in snapshot.ask_user]
        self.assertIn("window_anomaly", kinds)
        self.assertTrue(any("窗口状态 unknown" in n for n in self.ui.notices))
        # 窗口非 idle → 不送令
        self.assertEqual(self.engine.calls, [])
        # 说明降级为事实摘要（模型未配置）
        self.assertEqual(snapshot.explanation_source, "fact-summary")
        self.assertIn("模型分析暂不可用", snapshot.explanation)

    def test_cycle_persists_snapshot_without_hwnd(self):
        # §6.2 规则 7 端到端回归锁：last-snapshot.json 落盘且零 hwnd 键
        self.arm_windows(make_window(hwnd=12345))
        self.app.cycle()
        path = self.pstore.dir / "last-snapshot.json"
        self.assertTrue(path.is_file())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["project_id"], self.pid)
        for key in _all_keys(data):
            self.assertNotIn("hwnd", key.casefold())

    def test_stale_hold_pruned_from_scheduler_and_disk(self):
        # 步骤 7：hold 触发条件已变 → 同周期双清
        self.arm_windows(make_window())
        self.app._scheduler.load_holds({"T-1": {
            "actor": "Cursor", "action": "claim",
            "ledger_status_at_hold": "pending", "task_id": "T-1",
        }})
        self.pstore.add_hold("T-1", HoldRecord(
            actor="Cursor", action="claim", reason="叫醒超时",
            ledger_status_at_hold="pending", created_at="2026-12-25T20:00:00",
            task_id="T-1",
        ))
        self.facts.rows = [{"id": "T-1", "owner": "Cursor", "status": "done"}]
        self.app.cycle()
        self.assertEqual(self.app._scheduler.holds, {})
        self.assertEqual(self.pstore.load_holds(), {})

    def test_ledger_exception_is_contained_and_recovers(self):
        # §12：单周期异常不退出进程，锁释放，下周期恢复
        self.arm_windows(make_window())
        self.app._ledger = BoomLedger()
        self.app.cycle()
        self.assertTrue(any("主循环异常" in n for n in self.ui.notices))
        self.assertEqual(self.ui.cycles, [])  # 异常周期不产出快照
        self.app._ledger = FakeLedger(self.facts)
        self.app.cycle()
        self.assertEqual(len(self.ui.cycles), 1)

    # -- 场景 B：视觉两遍解析 → IDLE → 送令 ---------------------------------

    def test_two_pass_vision_resolves_idle_then_sends(self):
        self.arm_windows(make_window())
        # 换装假观察器/分析师：obs.ready = True
        self.app._observer.shutdown()
        self.observer = FakeObserver()
        self.app._observer = self.observer
        self.app._analyst = FakeVisionAnalyst()
        patcher = mock.patch.object(app_module, "capture_window",
                                    lambda hwnd: SimpleNamespace(
                                        ok=False, reason="no capture", image=None))
        patcher.start()
        self.addCleanup(patcher.stop)

        # 第一周期：无目录证据 → UNKNOWN 待核对（截图失败静默）
        self.app.cycle()
        self.assertEqual(len(self.ui.cycles), 1)
        self.assertEqual(
            self.ui.cycles[0][0].member("Cursor").window_state, WindowState.UNKNOWN
        )
        self.assertEqual(self.engine.calls, [])

        # 视觉读数落地（目录名 = 仓库基名 "App"）
        self.observer.reading = VisionReading(
            current_folder="App", session_title="s", generating=False,
            awaiting_user=False, blocked_reason="", composer_visible=True,
            evidence="左侧选中 App", confidence=0.9,
        )

        # 第二周期：文件夹匹配 → IDLE + folder_matched → WAKE_WORK → 送令
        self.app.cycle()
        self.assertEqual(len(self.ui.cycles), 2)
        self.assertFalse(any("主循环异常" in n for n in self.ui.notices))
        snapshot = self.ui.cycles[1][0]
        member = snapshot.member("Cursor")
        self.assertEqual(member.window_state, WindowState.IDLE)
        self.assertEqual(member.schedule_state.value, "wake_work")
        self.assertEqual(len(self.engine.calls), 1)
        target = self.engine.calls[0].target
        self.assertEqual(target.actor, "Cursor")
        self.assertEqual(target.hwnd, 100)
        self.assertEqual(target.wake_type, "claim")
        self.assertIsNotNone(self.app._pending)
        self.assertTrue(any("已向 Cursor 发送唤醒令" in n for n in self.ui.notices))

    def test_ambiguous_folder_stays_unknown_and_never_sends(self):
        # 同名多路径 → 文件夹匹配 unknown → 永不送令
        self.arm_windows(make_window())
        self.app._observer.shutdown()
        self.observer = FakeObserver()
        self.app._observer = self.observer
        self.app._analyst = FakeVisionAnalyst()
        patcher = mock.patch.object(app_module, "capture_window",
                                    lambda hwnd: SimpleNamespace(
                                        ok=False, reason="no", image=None))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app.cycle()  # 第一周期：UNKNOWN + 记录 _last_hwnd
        self.observer.reading = VisionReading(
            current_folder="App", session_title="s", generating=False,
            awaiting_user=False, blocked_reason="", composer_visible=True,
            evidence="e", confidence=0.9,
        )
        # 制造歧义：工作树与主库同基名
        with mock.patch.object(app_module, "list_worktrees",
                               lambda path: ["D:/b/App"]):
            self.app.cycle()
        self.assertEqual(len(self.ui.cycles), 2)
        self.assertFalse(any("主循环异常" in n for n in self.ui.notices))
        self.assertEqual(
            self.ui.cycles[1][0].member("Cursor").window_state, WindowState.UNKNOWN
        )
        self.assertEqual(self.engine.calls, [])


# ---------------------------------------------------------------------------
# 落盘与回执（_save_crops / _persist_receipt）与控制面
# ---------------------------------------------------------------------------


@dataclass
class ReceiptLike:
    receipt_id: str = "r-dataclass"
    actor: str = "Cursor"


class PersistenceAndControlsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = RuntimeStore(Path(self._tmp.name) / "root")
        self.entry = self.store.register_project(REPO_PATH)
        self.pid = self.entry["project_id"]
        self.ui = FakeUI()
        self.app = RuntimeApp(store=self.store, ui=self.ui,
                              ledger=FakeLedger(cycle_facts()))
        self.addCleanup(self.app.close_project)
        self.assertTrue(self.app.open_project(self.pid))

    @property
    def pstore(self):
        return self.app._pstore

    def test_save_crops_writes_png_and_skips_none(self):
        image = Image.new("RGB", (8, 8), (10, 20, 30))
        self.app._save_crops("Cursor", {"sidebar": image, "header": None})
        self.assertTrue((self.pstore.observe_dir / "Cursor_sidebar.png").is_file())
        self.assertFalse((self.pstore.observe_dir / "Cursor_header.png").exists())

    def test_save_crops_without_pstore_is_noop(self):
        self.app._pstore = None
        self.app._save_crops("Cursor", {"sidebar": Image.new("RGB", (4, 4))})

    def test_persist_receipt_dict_and_dataclass(self):
        self.app._persist_receipt({"receipt_id": "r-dict", "actor": "Cursor"})
        self.app._persist_receipt(ReceiptLike())
        lines = (self.pstore.dir / "receipts.jsonl").read_text(
            encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("r-dict", lines[0])
        self.assertIn("r-dataclass", lines[1])

    def test_persist_receipt_none_is_noop(self):
        self.app._persist_receipt(None)
        self.assertFalse((self.pstore.dir / "receipts.jsonl").exists())

    def test_manual_refresh_sets_human_wanted(self):
        self.app._human_wanted = False
        self.app.refresh_human()
        self.assertTrue(self.app._human_wanted)

    def test_set_task_pool_path_updates_state(self):
        self.app.set_task_pool_path("C:/x/task_pool.py")
        self.assertEqual(self.app._task_pool_path, "C:/x/task_pool.py")
        # ledger override 存在 → _rebuild_ledger 不动 override
        self.assertIsNotNone(self.app._ledger)


if __name__ == "__main__":
    unittest.main()
