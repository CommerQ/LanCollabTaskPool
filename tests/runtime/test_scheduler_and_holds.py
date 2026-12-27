"""RT-204 阶段二调度与确认规则单测（design.md §7.3/§8.4/§9）。

覆盖 tasks.md RT-204 自动验收项：四梯队优先级与平局、认领/续跑/收回/合并/复核
唤醒、入池确认、新领取不能仅凭窗口变忙、合并转为复核、180 秒超时 hold、
holds 自动过期、architect-batch 清除、复核人非 owner、待发事项不取消其它唤醒、
截断不送令、锁屏唤醒首周期不送令、未暂停键鼠活跃只挡送令、用户暂停拦截。

「前景送令」与「click_retry 后进入确认」为 tasks.md 明示的手动验收项，不写单测。
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.app import RuntimeApp
from runtime.identity import ActorCapabilities
from runtime.scheduler import ARCHITECT_BATCH_HOLD_KEY, Scheduler, WakeCandidate
from runtime.snapshot import (
    HoldRecord,
    LedgerFacts,
    MemberSnapshot,
    ScheduleState,
    WindowState,
)
from runtime.store import RuntimeStore


# -- 构造助手 ------------------------------------------------------------------


def make_facts(**kw):
    base = dict(
        project="P", participants=[], roles={}, summary={"open_count": 0},
        next_items=[], skipped_items=[], next_count=0, skipped_count=0,
        human_text="", watches={}, rows=[], lease_hints=[],
        send_blocked=False, send_block_reason="", initialized=True, error="",
    )
    base.update(kw)
    return LedgerFacts(**base)


def make_member(actor, state=ScheduleState.OBSERVE, watch=None, hwnd=101,
                bindable=True, roles=None, window_state=WindowState.IDLE):
    """手工 MemberSnapshot；ready_actions/wait 从 watch payload 派生（与 align 一致）。"""
    ready = [it for it in (watch or {}).get("ready", []) if isinstance(it, dict)]
    actions = [str(it.get("action", "")) for it in ready]
    return MemberSnapshot(
        actor=actor,
        roles=roles if roles is not None else ["developer"],
        client_type="opencode",
        observable=True,
        bindable=bindable,
        bindable_reason="",
        window_state=window_state,
        window_reason="",
        hwnd=hwnd,
        vision=None,
        watch=watch,
        schedule_state=state,
        schedule_reason="",
        ready_actions=actions,
        ready_count=len(ready),
        wait=(watch or {}).get("wait"),
        allowed=list((watch or {}).get("allowed", []) or []),
        in_progress_task_ids=[],
    )


def work_watch(*pairs):
    """work_watch(("claim", "T-1"), ("resume", "T-2")) → watch payload。"""
    ready = [{"action": a, "task_id": t} for a, t in pairs]
    return {"ready": ready, "ready_count": len(ready)}


def make_sched(box=None, timeout=180.0, auto_send=True, idle=60.0):
    """注入假时钟的 Scheduler；默认门槛全开（auto_send + idle 60s）。"""
    clock_box = box if box is not None else [0.0]
    sched = Scheduler(confirm_timeout_sec=timeout, clock=lambda: clock_box[0])
    sched.set_gate_inputs(auto_send_enabled=auto_send, idle_seconds=idle)
    return sched, clock_box


def claim_candidate(actor="A", task_ids=("T-1",), hwnd=101):
    return WakeCandidate(
        actor=actor, hwnd=hwnd, wake_type="claim",
        schedule_state=ScheduleState.WAKE_WORK,
        target_task_ids=list(task_ids), tier=3, next_rank=0,
        participant_index=0, reason="test")


def hold_record(actor="A", action="claim", status="pending", task_id="T-1"):
    return HoldRecord(
        actor=actor, action=action, reason="叫醒超时，未检测到生效",
        ledger_status_at_hold=status, created_at="2026-01-01T00:00:00",
        task_id=task_id)


# -- 四梯队优先级与平局 ----------------------------------------------------------


class TierPriorityTest(unittest.TestCase):
    def test_four_tier_priority_resume_beats_claim_and_review(self):
        sched, _ = make_sched()
        facts = make_facts(
            participants=["A", "B", "C"],
            next_items=[{"task_id": "T-C", "action": "review", "actor": "C"}],
            rows=[{"id": "T-C", "status": "in_review", "owner": "B"}])
        members = [
            make_member("A", ScheduleState.WAKE_WORK, work_watch(("resume", "T-A"))),
            make_member("B", ScheduleState.WAKE_WORK, work_watch(("claim", "T-B"))),
            make_member("C", ScheduleState.WAKE_REVIEW),
        ]
        cand = sched.select_wake(members, facts)
        self.assertIsNotNone(cand)
        self.assertEqual(cand.actor, "A")
        self.assertEqual(cand.tier, 1)
        self.assertEqual(cand.wake_type, "resume")

    def test_tie_same_tier_next_rank_wins(self):
        sched, _ = make_sched()
        facts = make_facts(
            participants=["A", "B"],
            next_items=[{"task_id": "T-B", "action": "claim", "actor": "B"},
                        {"task_id": "T-A", "action": "claim", "actor": "A"}])
        members = [
            make_member("A", ScheduleState.WAKE_WORK, work_watch(("claim", "T-A"))),
            make_member("B", ScheduleState.WAKE_WORK, work_watch(("claim", "T-B"))),
        ]
        cand = sched.select_wake(members, facts)
        self.assertEqual(cand.actor, "B")  # --next rank 0 < 1
        self.assertEqual(cand.next_rank, 0)

    def test_tie_same_rank_participant_order_wins(self):
        sched, _ = make_sched()
        facts = make_facts(participants=["A", "B"])  # 两任务都不在 --next
        members = [
            make_member("A", ScheduleState.WAKE_WORK, work_watch(("claim", "T-A"))),
            make_member("B", ScheduleState.WAKE_WORK, work_watch(("claim", "T-B"))),
        ]
        cand = sched.select_wake(members, facts)
        self.assertEqual(cand.actor, "A")  # participants 顺序靠前
        self.assertEqual(cand.participant_index, 0)


# -- 唤醒类型 ------------------------------------------------------------------


class WakeTypeTest(unittest.TestCase):
    def test_claim_wake(self):
        sched, _ = make_sched()
        facts = make_facts(participants=["A"])
        members = [make_member("A", ScheduleState.WAKE_WORK, work_watch(("claim", "T-1")))]
        cand = sched.select_wake(members, facts)
        self.assertEqual((cand.wake_type, cand.tier), ("claim", 3))
        self.assertEqual(cand.target_task_ids, ["T-1"])

    def test_resume_wake_tier1(self):
        sched, _ = make_sched()
        facts = make_facts(participants=["A"])
        members = [make_member("A", ScheduleState.WAKE_WORK, work_watch(("resume", "T-1")))]
        cand = sched.select_wake(members, facts)
        self.assertEqual((cand.wake_type, cand.tier), ("resume", 1))

    def test_reclaim_maps_to_resume_wake_type(self):
        sched, _ = make_sched()
        facts = make_facts(participants=["A"])
        members = [make_member("A", ScheduleState.WAKE_WORK, work_watch(("reclaim", "T-1")))]
        cand = sched.select_wake(members, facts)
        # 源码对 resume/reclaim 统一发 WakeType.RESUME
        self.assertEqual((cand.wake_type, cand.tier), ("resume", 1))

    def test_merge_wake_tier4(self):
        sched, _ = make_sched()
        facts = make_facts(
            participants=["M"],
            next_items=[{"task_id": "T-9", "action": "merge", "actor": "M"}],
            rows=[{"id": "T-9", "status": "in_review", "owner": "N"}])
        members = [make_member("M", ScheduleState.WAKE_REVIEW)]
        cand = sched.select_wake(members, facts)
        self.assertEqual((cand.wake_type, cand.tier), ("merge", 4))
        self.assertEqual(cand.target_task_ids, ["T-9"])

    def test_review_wake_tier5(self):
        sched, _ = make_sched()
        facts = make_facts(
            participants=["M"],
            next_items=[{"task_id": "T-9", "action": "review", "actor": "M"}],
            rows=[{"id": "T-9", "status": "in_review", "owner": "N"}])
        members = [make_member("M", ScheduleState.WAKE_REVIEW)]
        cand = sched.select_wake(members, facts)
        self.assertEqual((cand.wake_type, cand.tier), ("review", 5))

    def test_architect_batch_wake_tier2(self):
        sched, _ = make_sched()
        facts = make_facts(participants=["O"])
        members = [make_member("O", ScheduleState.WAKE_ARCHITECT,
                               work_watch(("add_batch", "")))]
        cand = sched.select_wake(members, facts)
        self.assertEqual((cand.wake_type, cand.tier), ("architect_batch", 2))
        self.assertEqual(cand.target_task_ids, [])

    def test_architect_batch_hold_blocks_candidate(self):
        sched, _ = make_sched()
        sched.holds[ARCHITECT_BATCH_HOLD_KEY] = hold_record(
            actor="O", action="architect_batch", task_id="").to_dict()
        facts = make_facts(participants=["O"])
        members = [make_member("O", ScheduleState.WAKE_ARCHITECT,
                               work_watch(("add_batch", "")))]
        self.assertIsNone(sched.select_wake(members, facts))

    def test_ready_tasks_all_held_no_candidate(self):
        sched, _ = make_sched()
        sched.holds["T-1"] = hold_record().to_dict()
        facts = make_facts(participants=["A"])
        members = [make_member("A", ScheduleState.WAKE_WORK, work_watch(("claim", "T-1")))]
        self.assertIsNone(sched.select_wake(members, facts))


# -- 180s 确认（design.md 8.4） --------------------------------------------------


class ConfirmationTest(unittest.TestCase):
    def test_claim_effective_requires_new_in_progress(self):
        sched, _ = make_sched()
        facts_before = make_facts(rows=[])
        sched.begin_confirmation(claim_candidate(), facts_before, "r-1")
        # 窗口变忙但账本没有任何新增 in_progress → 仍是 pending（不能仅凭窗口）
        facts_busy = make_facts(rows=[])
        check = sched.check_confirmation(
            facts_busy, window_states={"A": WindowState.BUSY})
        self.assertEqual(check.status, "pending")
        # 账本新增 in_progress → effective
        facts_new = make_facts(
            rows=[{"id": "T-1", "status": "in_progress", "owner": "A"}])
        check2 = sched.check_confirmation(facts_new)
        self.assertEqual(check2.status, "effective")
        self.assertIsNone(sched.pending)

    def test_resume_effective_when_window_leaves_idle(self):
        sched, _ = make_sched()
        cand = WakeCandidate(actor="A", hwnd=101, wake_type="resume",
                             schedule_state=ScheduleState.WAKE_WORK,
                             target_task_ids=["T-1"], tier=1)
        sched.begin_confirmation(cand, make_facts(rows=[]), "r-2")
        check = sched.check_confirmation(
            make_facts(rows=[]), window_states={"A": WindowState.BUSY})
        self.assertEqual(check.status, "effective")

    def test_resume_effective_when_member_moves_to_wait(self):
        sched, _ = make_sched()
        cand = WakeCandidate(actor="A", hwnd=101, wake_type="resume",
                             schedule_state=ScheduleState.WAKE_WORK,
                             target_task_ids=["T-1"], tier=1)
        sched.begin_confirmation(cand, make_facts(rows=[]), "r-3")
        facts = make_facts(
            rows=[], watches={"A": {"wait": {"waiting_for": "tool", "until": ""}}})
        check = sched.check_confirmation(facts)
        self.assertEqual(check.status, "effective")

    def test_merge_becomes_review_is_effective(self):
        sched, _ = make_sched()
        rows = [{"id": "T-9", "status": "in_review", "owner": "N"}]
        cand = WakeCandidate(actor="M", hwnd=102, wake_type="merge",
                             schedule_state=ScheduleState.WAKE_REVIEW,
                             target_task_ids=["T-9"], tier=4)
        facts_merge = make_facts(
            rows=rows, next_items=[{"task_id": "T-9", "action": "merge", "actor": "M"}])
        sched.begin_confirmation(cand, facts_merge, "r-4")
        facts_review = make_facts(
            rows=rows, next_items=[{"task_id": "T-9", "action": "review", "actor": "M"}])
        check = sched.check_confirmation(facts_review)
        self.assertEqual(check.status, "effective")

    def test_merge_effective_when_task_leaves_in_review(self):
        sched, _ = make_sched()
        cand = WakeCandidate(actor="M", hwnd=102, wake_type="merge",
                             schedule_state=ScheduleState.WAKE_REVIEW,
                             target_task_ids=["T-9"], tier=4)
        facts_merge = make_facts(
            rows=[{"id": "T-9", "status": "in_review", "owner": "N"}],
            next_items=[{"task_id": "T-9", "action": "merge", "actor": "M"}])
        sched.begin_confirmation(cand, facts_merge, "r-5")
        facts_done = make_facts(
            rows=[{"id": "T-9", "status": "done", "owner": "N"}],
            next_items=[{"task_id": "T-9", "action": "merge", "actor": "M"}])
        check = sched.check_confirmation(facts_done)
        self.assertEqual(check.status, "effective")

    def test_architect_batch_effective_when_open_count_grows(self):
        sched, _ = make_sched()
        cand = WakeCandidate(actor="O", hwnd=103, wake_type="architect_batch",
                             schedule_state=ScheduleState.WAKE_ARCHITECT,
                             target_task_ids=[], tier=2)
        sched.begin_confirmation(
            cand, make_facts(summary={"open_count": 3}, rows=[]), "r-6")
        check = sched.check_confirmation(
            make_facts(summary={"open_count": 4}, rows=[]))
        self.assertEqual(check.status, "effective")

    def test_timeout_writes_task_hold(self):
        sched, box = make_sched()
        facts = make_facts(rows=[{"id": "T-1", "status": "pending", "owner": "A"}])
        sched.begin_confirmation(claim_candidate(), facts, "r-7")
        box[0] = 180.0
        check = sched.check_confirmation(facts)
        self.assertEqual(check.status, "timeout")
        record = sched.on_confirmation_timeout(facts)
        self.assertIsNotNone(record)
        self.assertIn("T-1", sched.holds)
        self.assertEqual(record.action, "claim")
        self.assertEqual(record.ledger_status_at_hold, "pending")
        self.assertEqual(record.task_id, "T-1")
        # 二次检查：pending 已清
        self.assertEqual(sched.check_confirmation(facts).status, "none")
        self.assertIsNone(sched.on_confirmation_timeout(facts))

    def test_timeout_architect_batch_uses_batch_key(self):
        sched, box = make_sched()
        cand = WakeCandidate(actor="O", hwnd=103, wake_type="architect_batch",
                             schedule_state=ScheduleState.WAKE_ARCHITECT,
                             target_task_ids=[], tier=2)
        sched.begin_confirmation(cand, make_facts(rows=[]), "r-8")
        box[0] = 181.0
        self.assertEqual(sched.check_confirmation(make_facts(rows=[])).status, "timeout")
        record = sched.on_confirmation_timeout(make_facts(rows=[]))
        self.assertIn(ARCHITECT_BATCH_HOLD_KEY, sched.holds)
        self.assertEqual(record.task_id, "")


# -- holds 自动过期（RT-202 #5） ---------------------------------------------------


class HoldsPruneTest(unittest.TestCase):
    def test_prune_clears_when_status_changed(self):
        sched, _ = make_sched()
        sched.holds["T-1"] = hold_record(status="pending").to_dict()
        facts = make_facts(rows=[{"id": "T-1", "status": "done", "owner": "A"}])
        cleared = sched.prune_holds(facts)
        self.assertEqual(cleared, ["T-1"])
        self.assertNotIn("T-1", sched.holds)

    def test_prune_clears_when_task_vanished(self):
        sched, _ = make_sched()
        sched.holds["T-1"] = hold_record(status="pending").to_dict()
        cleared = sched.prune_holds(make_facts(rows=[]))
        self.assertEqual(cleared, ["T-1"])

    def test_prune_keeps_unchanged_hold(self):
        sched, _ = make_sched()
        sched.holds["T-1"] = hold_record(status="pending").to_dict()
        facts = make_facts(rows=[{"id": "T-1", "status": "pending", "owner": "A"}])
        self.assertEqual(sched.prune_holds(facts), [])
        self.assertIn("T-1", sched.holds)

    def test_prune_architect_batch_by_open_count(self):
        sched, _ = make_sched()
        sched.holds[ARCHITECT_BATCH_HOLD_KEY] = hold_record(
            actor="O", action="architect_batch", task_id="").to_dict()
        # open_count == 0 → 保留
        self.assertEqual(sched.prune_holds(make_facts(summary={"open_count": 0})), [])
        # open_count > 0 → 清除
        cleared = sched.prune_holds(make_facts(summary={"open_count": 2}))
        self.assertEqual(cleared, [ARCHITECT_BATCH_HOLD_KEY])

    def test_prune_noop_when_uninitialized(self):
        sched, _ = make_sched()
        sched.holds["T-1"] = hold_record().to_dict()
        self.assertEqual(sched.prune_holds(make_facts(initialized=False, rows=[])), [])
        self.assertIn("T-1", sched.holds)

    def test_clear_hold_and_load_holds(self):
        sched, _ = make_sched()
        sched.load_holds({"T-1": hold_record().to_dict()})
        self.assertTrue(sched.clear_hold("T-1"))
        self.assertFalse(sched.clear_hold("T-1"))


# -- 复核人非 owner（design.md 7.3） ------------------------------------------------


class ReviewOwnerTest(unittest.TestCase):
    def _align(self, facts, actor="M"):
        sched, _ = make_sched()
        caps = {"M": ActorCapabilities(client_type="opencode", observable=True,
                                       bindable=True, bindable_reason="",
                                       baseline_state=WindowState.IDLE)}
        resolutions = {"M": {"state": WindowState.IDLE, "hwnd": 101, "reason": ""}}
        return sched.align(facts, caps_by_actor=caps, resolutions=resolutions)

    def test_review_named_owner_falls_to_observe(self):
        facts = make_facts(
            participants=["M"],
            next_items=[{"task_id": "T-9", "action": "review", "actor": "M"}],
            rows=[{"id": "T-9", "status": "in_review", "owner": "M"}])
        result = self._align(facts)
        self.assertEqual(result.members[0].schedule_state, ScheduleState.OBSERVE)

    def test_review_named_non_owner_wakes(self):
        facts = make_facts(
            participants=["M"],
            next_items=[{"task_id": "T-9", "action": "review", "actor": "M"}],
            rows=[{"id": "T-9", "status": "in_review", "owner": "N"}])
        result = self._align(facts)
        self.assertEqual(result.members[0].schedule_state, ScheduleState.WAKE_REVIEW)

    def test_select_skips_review_where_member_is_owner(self):
        sched, _ = make_sched()
        facts = make_facts(
            participants=["M"],
            next_items=[{"task_id": "T-9", "action": "review", "actor": "M"}],
            rows=[{"id": "T-9", "status": "in_review", "owner": "M"}])
        members = [make_member("M", ScheduleState.WAKE_REVIEW)]
        self.assertIsNone(sched.select_wake(members, facts))


# -- 待发事项不取消其它唤醒 -----------------------------------------------------------


class AskUserIsolationTest(unittest.TestCase):
    def test_ask_user_member_does_not_block_others(self):
        sched, _ = make_sched()
        facts = make_facts(participants=["A", "B"])
        members = [
            make_member("A", ScheduleState.ASK_USER,
                        watch={"action": "blocked", "reason": "等待用户"}),
            make_member("B", ScheduleState.WAKE_WORK, work_watch(("claim", "T-B"))),
        ]
        cand = sched.select_wake(members, facts)
        self.assertIsNotNone(cand)
        self.assertEqual(cand.actor, "B")


# -- 全局门槛（design.md 9 step 11） ---------------------------------------------------


class GlobalGateTest(unittest.TestCase):
    def test_gate_reject_order(self):
        # 用户暂停最优先
        sched, _ = make_sched()
        sched.set_paused(True)
        gate = sched.global_gate(auto_send_enabled=True, idle_seconds=60.0)
        self.assertFalse(gate.allowed)
        self.assertIn("暂停", gate.reason)
        # 锁屏唤醒首周期
        sched2, _ = make_sched()
        sched2.note_lock_resume()
        gate2 = sched2.global_gate(auto_send_enabled=True, idle_seconds=60.0)
        self.assertFalse(gate2.allowed)
        self.assertIn("锁屏", gate2.reason)
        # 存在未完成确认
        sched3, _ = make_sched()
        sched3.begin_confirmation(claim_candidate(), make_facts(rows=[]), "r-g")
        gate3 = sched3.global_gate(auto_send_enabled=True, idle_seconds=60.0)
        self.assertFalse(gate3.allowed)
        self.assertIn("确认", gate3.reason)
        # auto_send 未打开
        sched4, _ = make_sched(auto_send=False)
        gate4 = sched4.global_gate(auto_send_enabled=False, idle_seconds=60.0)
        self.assertFalse(gate4.allowed)
        self.assertIn("自动送令", gate4.reason)
        # 键鼠未空闲满 15 秒
        sched5, _ = make_sched(idle=5.0)
        gate5 = sched5.global_gate(auto_send_enabled=True, idle_seconds=5.0)
        self.assertFalse(gate5.allowed)
        self.assertIn("键鼠", gate5.reason)
        # 全过
        sched6, _ = make_sched()
        gate6 = sched6.global_gate(auto_send_enabled=True, idle_seconds=60.0)
        self.assertTrue(gate6.allowed)

    def test_idle_blocks_send_but_not_align(self):
        # 未暂停、键鼠活跃：只挡送令（select_wake 返回 None），对齐照常
        sched, _ = make_sched(idle=5.0)
        facts = make_facts(participants=["A"])
        members = [make_member("A", ScheduleState.WAKE_WORK, work_watch(("claim", "T-1")))]
        self.assertIsNone(sched.select_wake(members, facts))
        self.assertFalse(sched.user_paused)  # 暂停与否与键鼠避让无关

    def test_user_pause_blocks_and_send_abort_pauses(self):
        sched, _ = make_sched()
        sched.begin_confirmation(claim_candidate(), make_facts(rows=[]), "r-p")
        sched.on_send_aborted()  # 用户抢回前台：作废本周期并暂停
        self.assertTrue(sched.user_paused)
        self.assertIsNone(sched.pending)
        gate = sched.global_gate(auto_send_enabled=True, idle_seconds=60.0)
        self.assertFalse(gate.allowed)
        sched.set_paused(False)
        self.assertTrue(sched.global_gate(
            auto_send_enabled=True, idle_seconds=60.0).allowed)


# -- App 层（截断熔断 / 锁屏首周期 / 暂停只读账本） ---------------------------------------


class FakeLedger:
    def __init__(self, facts):
        self.facts = facts
        self.calls = []

    def read_cycle(self, *, want_human=False, participants=None):
        self.calls.append((want_human, participants))
        return self.facts


class FakeUI:
    def __init__(self):
        self.notices = []
        self.cycles = 0
        self.pauses = []

    def on_cycle(self, snapshot, facts, *, list_only=False):
        self.cycles += 1

    def on_notice(self, text):
        self.notices.append(text)

    def on_pause(self, paused):
        self.pauses.append(paused)


class AppLayerTest(unittest.TestCase):
    def _make_app(self, facts):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RuntimeStore(Path(tmp.name) / "rr")
        repo = Path(tmp.name) / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        entry = store.register_project(str(repo), "test-project")
        pid = str(entry["project_id"])
        ui = FakeUI()
        ledger = FakeLedger(facts)
        app = RuntimeApp(store=store, ui=ui, ledger=ledger)
        self.assertTrue(app.open_project(pid))
        return app, ui, ledger

    def test_send_blocked_circuit_breaks_no_send(self):
        # ⑩ 截断 → 熔断不送令
        facts = make_facts(
            participants=["A"], send_blocked=True, send_block_reason="输出被截断",
            summary={"open_count": 1},
            rows=[{"id": "T-1", "status": "pending", "owner": "A"}])
        app, ui, _ = self._make_app(facts)
        app.cycle()
        self.assertIsNone(app._pending)  # 未进入送令/确认
        self.assertTrue(ui.cycles >= 1)  # 快照照常发布
        self.assertTrue(any("截断" in n or "不送令" in n for n in ui.notices))

    def test_lock_resume_first_cycle_skips_send(self):
        # 锁屏唤醒首周期不送令
        facts = make_facts(participants=["A"], summary={"open_count": 1})
        app, ui, _ = self._make_app(facts)
        app.note_session_event("resume")
        self.assertTrue(app._lock_resume or app._scheduler.lock_resume_skip)
        app.cycle()
        self.assertFalse(app._lock_resume)  # 标志已消费
        self.assertIsNone(app._pending)

    def test_paused_cycle_only_reads_ledger(self):
        # 用户暂停：只刷账本，不观察不送令
        facts = make_facts(participants=["A"], summary={"open_count": 1})
        app, ui, ledger = self._make_app(facts)
        app.set_paused(True)
        app.cycle()
        self.assertTrue(len(ledger.calls) >= 1)  # 账本仍被读取
        self.assertIsNone(app._pending)
        self.assertIn(True, ui.pauses)


if __name__ == "__main__":
    unittest.main()