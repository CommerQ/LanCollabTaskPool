"""RT-106 ``runtime/app.py`` 单元测试（tests/runtime/ 单测种子，RT-004）。

从仓库根目录运行::

    env -u PYTHONPATH .venv/Scripts/python.exe -m unittest discover -s tests/runtime -p "test_*.py" -v
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.app import (  # noqa: E402
    CONFIRM_TIMEOUT_SEC,
    CYCLE_SECONDS,
    IDLE_REQUIRED_SECONDS,
    MUTEX_NAME,
    RuntimeApp,
    Win32Instance,
)
from runtime.snapshot import LedgerFacts  # noqa: E402
from runtime.store import RuntimeStore  # noqa: E402


class FakeUI:
    """RT-107 界面回调的测试替身。"""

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
    """账本只读客户端替身：返回固定 LedgerFacts 并记录调用。"""

    def __init__(self, facts):
        self.facts = facts
        self.calls = []

    def read_cycle(self, *, want_human=False, participants=None):
        self.calls.append(want_human)
        return self.facts


def _register(store, tmp):
    repo = Path(tmp) / "repo"
    repo.mkdir(exist_ok=True)
    entry = store.register_project(repo, "test-project")
    pid = str(entry.get("project_id") or entry.get("id") or "")
    return pid, str(repo)


class ConstantsTest(unittest.TestCase):
    def test_design_constants(self):
        self.assertEqual(CYCLE_SECONDS, 5.0)          # §9 5 秒周期
        self.assertEqual(IDLE_REQUIRED_SECONDS, 15.0)  # §8.2.3 闲置门槛
        self.assertEqual(CONFIRM_TIMEOUT_SEC, 180.0)   # §8.4 确认窗口
        self.assertTrue(MUTEX_NAME.startswith("Global\\"))


class NoProjectTest(unittest.TestCase):
    """§9 步骤 1：未打开项目 → 只显示列表，不读账本、不观察窗口。"""

    def test_list_only_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            ui = FakeUI()
            app = RuntimeApp(store=RuntimeStore(Path(tmp)), ui=ui)
            app.cycle()
            self.assertEqual(len(ui.cycles), 1)
            snapshot, facts, list_only = ui.cycles[0]
            self.assertTrue(list_only)
            self.assertIsNone(snapshot)
            self.assertIsNone(facts)
            self.assertIsNone(app.current_project)


class UninitializedTest(unittest.TestCase):
    """§9 步骤 4：任务池未初始化 → 只显示登记信息，不调用成员 watch。"""

    def test_registration_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RuntimeStore(Path(tmp))
            pid, repo = _register(store, tmp)
            ledger = FakeLedger(LedgerFacts(project=repo, initialized=False))
            ui = FakeUI()
            app = RuntimeApp(store=store, ui=ui, ledger=ledger)
            self.assertTrue(app.open_project(pid))
            app.cycle()
            self.assertEqual(len(ledger.calls), 1)
            snapshot, facts, list_only = ui.cycles[-1]
            self.assertFalse(list_only)
            self.assertIsNotNone(snapshot)
            self.assertFalse(snapshot.initialized)


class PausedTest(unittest.TestCase):
    """§9 步骤 2：用户暂停 → 只刷账本与界面，不观察不送令；恢复照常。"""

    def test_paused_refreshes_ledger_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RuntimeStore(Path(tmp))
            pid, repo = _register(store, tmp)
            facts = LedgerFacts(project=repo, initialized=True,
                                participants=["alice"], summary={"next": 0})
            ledger = FakeLedger(facts)
            ui = FakeUI()
            app = RuntimeApp(store=store, ui=ui, ledger=ledger)
            self.assertTrue(app.open_project(pid))
            app.set_paused(True)
            self.assertTrue(app.paused)
            before = len(ledger.calls)
            app.cycle()
            self.assertEqual(len(ledger.calls), before + 1)  # 账本照常刷新
            snapshot, _facts, _list = ui.cycles[-1]
            self.assertTrue(snapshot.paused)
            self.assertEqual(ui.pauses[-1], True)
            app.set_paused(False)
            self.assertFalse(app.paused)
            self.assertEqual(ui.pauses[-1], False)


class SessionEventTest(unittest.TestCase):
    """§9 步骤 3：锁屏/休眠恢复后的第一个周期完整观察、跳过送令。"""

    def test_resume_flag_consumed_by_first_cycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RuntimeStore(Path(tmp))
            pid, repo = _register(store, tmp)
            facts = LedgerFacts(project=repo, initialized=True,
                                participants=["alice"], summary={"next": 0})
            ledger = FakeLedger(facts)
            app = RuntimeApp(store=store, ledger=ledger)
            self.assertTrue(app.open_project(pid))
            app.note_session_event("suspend")
            self.assertTrue(app._screen_locked)
            app.note_session_event("resume")
            self.assertFalse(app._screen_locked)
            self.assertTrue(app._lock_resume)
            app.cycle()
            self.assertFalse(app._lock_resume)  # 标志被第一周期消费


class OpenProjectTest(unittest.TestCase):
    """§9：打开项目默认继续；切换/关闭丢弃内存确认。"""

    def test_open_resets_pause_and_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RuntimeStore(Path(tmp))
            pid, _repo = _register(store, tmp)
            facts = LedgerFacts(project=_repo, initialized=True, summary={})
            app = RuntimeApp(store=store, ledger=FakeLedger(facts))
            app.set_paused(True)
            self.assertTrue(app.open_project(pid))
            self.assertFalse(app.paused)          # 打开项目默认继续
            self.assertIsNone(app._pending)
            app.close_project()
            self.assertIsNone(app.current_project)
            # 关闭后再 cycle 回到列表分支
            app.cycle()


@unittest.skipUnless(sys.platform == "win32", "Windows only")
class Win32InstanceTest(unittest.TestCase):
    """§9 单实例互斥 + 隐藏消息窗口生命周期。"""

    def test_mutex_single_instance(self):
        first = Win32Instance(on_session_event=lambda kind: None)
        self.assertTrue(first.acquire())
        second = Win32Instance(on_session_event=lambda kind: None)
        self.assertFalse(second.acquire())  # 第二实例拿不到所有权 → 唤起原窗口后退出
        second.release()
        first.release()
        third = Win32Instance(on_session_event=lambda kind: None)
        self.assertTrue(third.acquire())    # 释放后可重新取得
        third.release()

    def test_hidden_window_lifecycle(self):
        events = []
        inst = Win32Instance(on_session_event=events.append)
        self.assertTrue(inst.create_window())
        inst.pump_messages()      # 空消息队列，不应抛错
        inst.activate_existing()  # FindWindow 命中自身隐藏窗口，不应抛错
        inst.release()


if __name__ == "__main__":
    unittest.main()