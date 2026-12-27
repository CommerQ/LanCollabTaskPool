"""RT-302 端到端与 §12 兜底单测（design.md §12）。

覆盖 tasks.md RT-302 自动验收项：账本 CLI 报错 → 本周期停止送令且错误文本
原样进通知；任务池未初始化 → 只读展示不送令；store 写失败 → 非致命；
主循环兜底守卫任何异常不崩进程；多周期连续运行稳定。

前景送令与视觉截图读解为手动验收项，不写单测。
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.app import RuntimeApp
from runtime.snapshot import LedgerFacts
from runtime.store import RuntimeStore


def make_facts(**kw):
    base = dict(
        project="P", participants=[], roles={}, summary={"open_count": 0},
        next_items=[], skipped_items=[], next_count=0, skipped_count=0,
        human_text="", watches={}, rows=[], lease_hints=[],
        send_blocked=False, send_block_reason="", initialized=True, error="",
    )
    base.update(kw)
    return LedgerFacts(**base)


class FakeLedger:
    def __init__(self, facts):
        self.facts = facts
        self.calls = []

    def read_cycle(self, *, want_human=False, participants=None):
        self.calls.append((want_human, participants))
        return self.facts


class AltLedger(FakeLedger):
    """健康/报错事实交替，验证连续周期稳定。"""

    def __init__(self, ok, bad):
        super().__init__(ok)
        self.ok = ok
        self.bad = bad
        self.n = 0

    def read_cycle(self, *, want_human=False, participants=None):
        self.n += 1
        return self.bad if self.n % 2 == 0 else self.ok


class FakeUI:
    def __init__(self):
        self.notices = []
        self.cycles = []
        self.pauses = []

    def on_cycle(self, snapshot, facts, *, list_only=False):
        self.cycles.append((snapshot, facts, list_only))

    def on_notice(self, text):
        self.notices.append(text)

    def on_pause(self, paused):
        self.pauses.append(paused)


class FallbackTestBase(unittest.TestCase):
    def _make_app(self, facts, ledger=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RuntimeStore(Path(tmp.name) / "rr")
        repo = Path(tmp.name) / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        entry = store.register_project(str(repo), "test-project")
        pid = str(entry["project_id"])
        ui = FakeUI()
        app = RuntimeApp(store=store, ui=ui, ledger=ledger or FakeLedger(facts))
        self.assertTrue(app.open_project(pid))
        return app, ui, pid, store


class LedgerErrorFallbackTest(FallbackTestBase):
    def test_cli_error_text_verbatim_in_notice(self):
        # §12：CLI 报错 → 停止本周期送令并提示，错误文本原样（不改写不推测）
        err = "task pool CLI timed out after 15.0s"
        facts = make_facts(initialized=True, error=err)
        app, ui, _, _ = self._make_app(facts)
        app.cycle()
        self.assertIsNone(app._pending)  # 未送令
        self.assertTrue(any(err in n for n in ui.notices))
        snap = ui.cycles[-1][0]
        self.assertEqual(getattr(snap, "ledger_error", err), err)

    def test_send_blocked_reason_verbatim_in_notice(self):
        # §12：截断熔断 → 提示原文含熔断原因
        facts = make_facts(send_blocked=True, send_block_reason="输出被截断")
        app, ui, _, _ = self._make_app(facts)
        app.cycle()
        self.assertIsNone(app._pending)
        self.assertTrue(any("输出被截断" in n for n in ui.notices))

    def test_generic_fallback_notice_when_no_reason(self):
        facts = make_facts(send_blocked=True, send_block_reason="")
        app, ui, _, _ = self._make_app(facts)
        app.cycle()
        self.assertTrue(any("不送令" in n for n in ui.notices))


class UninitializedPoolTest(FallbackTestBase):
    def test_uninitialized_read_only_notice(self):
        # §12：任务池未初始化 → 仅显示登记信息，不送令
        facts = make_facts(initialized=False)
        app, ui, _, _ = self._make_app(facts)
        app.cycle()
        self.assertIsNone(app._pending)
        self.assertTrue(any("任务池未初始化" in n for n in ui.notices))

    def test_uninitialized_with_error_text_wins(self):
        # 未初始化但账本给了错误文本 → 通知用原文
        facts = make_facts(initialized=False, error="找不到 task_pool.py")
        app, ui, _, _ = self._make_app(facts)
        app.cycle()
        self.assertTrue(any("找不到 task_pool.py" in n for n in ui.notices))


class ObserverAndStoreFallbackTest(FallbackTestBase):
    def test_observer_without_bindings_is_skipped_safely(self):
        # 无绑定的成员完全跳过窗口工作（cheap path），周期照常完成
        facts = make_facts(participants=["A"], summary={"open_count": 1})
        app, ui, _, _ = self._make_app(facts)

        class BoomObserver:
            def latest(self, *a, **k):
                raise AssertionError("无绑定成员不应触发 observer")

        app._observer = BoomObserver()
        app.cycle()  # 不应抛
        self.assertTrue(len(ui.cycles) >= 1)

    def test_store_write_failure_not_fatal(self):
        # open_project 的持久化失败被吞掉，仍返回 True 且周期可继续
        facts = make_facts(summary={"open_count": 1})
        app, ui, pid, store = self._make_app(facts)

        def boom(*a, **k):
            raise OSError("disk full")

        store.save_current_project = boom
        if hasattr(store, "touch_project"):
            store.touch_project = boom
        self.assertTrue(app.open_project(pid))
        app.cycle()
        self.assertTrue(len(ui.cycles) >= 1)

    def test_cycle_guard_catches_any_internal_exception(self):
        # §12 最后兜底：_cycle_once 内部任何异常 → 通知 + 进程不崩
        facts = make_facts(summary={"open_count": 1})
        app, ui, _, _ = self._make_app(facts)

        def boom(*a, **k):
            raise RuntimeError("simulated internal error")

        app._read_ledger = boom
        app.cycle()  # 不应抛
        self.assertTrue(any("主循环异常" in n for n in ui.notices))


class MultiCycleStabilityTest(FallbackTestBase):
    def test_ten_consecutive_cycles_stable(self):
        facts = make_facts(summary={"open_count": 1})
        app, ui, _, _ = self._make_app(facts)
        for _ in range(10):
            app.cycle()
        self.assertEqual(len(ui.cycles), 10)
        self.assertIsNone(app._pending)

    def test_alternating_error_cycles_stable(self):
        ok = make_facts(summary={"open_count": 1})
        bad = make_facts(error="watch Cursor: CLI 失败", summary={"open_count": 1})
        app, ui, _, _ = self._make_app(ok, ledger=AltLedger(ok, bad))
        for _ in range(6):
            app.cycle()
        self.assertEqual(len(ui.cycles), 6)
        self.assertTrue(any("CLI 失败" in n for n in ui.notices))


class NoProjectTest(unittest.TestCase):
    def test_no_project_emits_list_only_cycle(self):
        # 未打开任何项目：周期发布 list_only 空快照，不崩
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RuntimeStore(Path(tmp.name) / "rr")
        ui = FakeUI()
        app = RuntimeApp(store=store, ui=ui, ledger=FakeLedger(make_facts()))
        app.cycle()
        self.assertEqual(len(ui.cycles), 1)
        snap, facts, list_only = ui.cycles[0]
        self.assertTrue(list_only)
        self.assertIsNone(snap)
        self.assertIsNone(facts)


if __name__ == "__main__":
    unittest.main()