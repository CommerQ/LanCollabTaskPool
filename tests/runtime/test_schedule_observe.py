"""RT-110 第一期账本对齐、待用户处理与展示契约单元测试（design.md §7.3）。

与 test_scheduler_and_holds.py（RT-204：唤醒梯队/确认/holds/全局门/应用层）互补，
本文件锁定 :meth:`Scheduler.align` 的双状态对齐与待用户处理收集：

1. RT-110 验收 1：不可送令成员仍显示账本状态（watch/wait/allowed 齐全）；
   可观察成员同时显示窗口状态；PM 豁免观察与 watch；
2. RT-110 验收 2：§7.3 待用户处理事项进入列表——窗口异常+就绪工作、账本
   blocked、任务 blocked、fix_notes（含截断不可知）、until=user 未清、
   读图阻塞条、未知动作、--next 指向 PM/不可送令成员、无独立复核人、
   空队列+add_batch（阶段关闭由用户决定）、仓库未初始化；
3. RT-110 验收 3：具备叫醒条件时 schedule_state + schedule_reason 同时产出
   （展示原因；送令是 select_wake/app 的事，align 本身零副作用）；
4. RT-110 验收 4：空队列且编排者 watch 含 add_batch → phase_close 提示；
5. RT-110 验收 5：租约到期只随快照提示可回收，调度器不代调 reclaim；
6. 调度状态判定表全分支：fix_notes / 截断 / 未知动作 / until=user / blocked
   的 ask_user 覆盖顺序，busy 窗口 hold，idle+bindable+开工动作 wake_work，
   holds 过滤，编排者 add_batch 独立 wake_architect（权限与 hold 门槛），
   --next 点名 merge/review 的 wake_review（owner 豁免），observe 兜底理由。

从仓库根目录运行::

    python -m unittest discover -s tests/runtime -p "test_*.py" -v
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.identity import ActorCapabilities  # noqa: E402
from runtime.ledger import PM_ACTOR  # noqa: E402
from runtime.scheduler import ARCHITECT_BATCH_HOLD_KEY, Scheduler  # noqa: E402
from runtime.snapshot import (  # noqa: E402
    LedgerFacts,
    ScheduleState,
    VisionReading,
    WindowState,
)


# ---------------------------------------------------------------------------
# 构造 helpers
# ---------------------------------------------------------------------------


def make_facts(**kw) -> LedgerFacts:
    base = dict(
        project="P", participants=[], roles={}, summary={"open_count": 0},
        next_items=[], skipped_items=[], next_count=0, skipped_count=0,
        human_text="", watches={}, rows=[], lease_hints=[],
        send_blocked=False, send_block_reason="", initialized=True, error="",
    )
    base.update(kw)
    return LedgerFacts(**base)


def make_caps(bindable=True, observable=True, reason="") -> ActorCapabilities:
    return ActorCapabilities(
        client_type="opencode",
        observable=observable,
        bindable=bindable,
        bindable_reason=reason,
        baseline_state=WindowState.UNBOUND if bindable else WindowState.UNSUPPORTED,
    )


def watch_ready(*pairs, **kw) -> dict:
    """watch_ready(("claim","T-1")) / watch_ready(wait={...}, action="blocked")。"""
    ready = [{"action": a, "task_id": t} for a, t in pairs]
    payload = {
        "action": kw.pop("action", "continue"),
        "ready": ready,
        "ready_count": kw.pop("ready_count", len(ready)),
        "wait": kw.pop("wait", None),
        "allowed": kw.pop("allowed", []),
        "reason": kw.pop("reason", ""),
        "text": kw.pop("text", "阶段：可开工"),
    }
    if kw:
        raise TypeError(f"unexpected watch kwargs: {sorted(kw)}")
    return payload


def resolutions(state=WindowState.IDLE, hwnd=101, reason="输入就绪") -> dict:
    return {"state": state, "hwnd": hwnd, "reason": reason}


class AlignCase(unittest.TestCase):
    """公共装配：单成员项目 + 可选编排者/全局项。"""

    def align(
        self,
        sched=None,
        *,
        actor="Cursor",
        watch=None,
        state=WindowState.IDLE,
        bindable=True,
        bindable_reason="",
        rows=None,
        next_items=None,
        skipped_items=None,
        permissions=None,
        vision=None,
        participants=None,
        roles=None,
        orchestrator=None,
        initialized=True,
        human_text="",
        summary=None,
        holds=None,
        res=None,
    ):
        sched = sched or Scheduler()
        if holds:
            sched.load_holds(holds)
        actor_list = participants if participants is not None else [actor]
        if roles is None:
            roles = {}
            if orchestrator:
                roles["architect"] = {"names": [orchestrator]}
            roles["developer"] = {"names": [a for a in actor_list if a != orchestrator]}
        facts = make_facts(
            participants=actor_list,
            roles=roles,
            summary=summary if summary is not None else {"open_count": len(rows or [])},
            watches={actor: watch} if watch is not None else {},
            rows=rows or [],
            next_items=next_items or [],
            skipped_items=skipped_items or [],
            initialized=initialized,
            human_text=human_text,
        )
        caps = {
            a: make_caps(bindable=bindable, reason=bindable_reason) for a in actor_list
        }
        res_map = {actor: res if res is not None else resolutions(state)}
        if orchestrator and orchestrator not in res_map:
            res_map[orchestrator] = resolutions(state)
        result = sched.align(
            facts,
            caps_by_actor=caps,
            resolutions=res_map,
            vision_by_actor={actor: vision} if vision else {},
            permissions=permissions or {},
        )
        return sched, facts, result

    def member_of(self, result, actor):
        for member in result.members:
            if member.actor == actor:
                return member
        self.fail(f"member {actor} not found in {result.members}")

    def kinds(self, result):
        return [item.kind for item in result.ask_user]


# ---------------------------------------------------------------------------
# 验收 1/2：双状态展示面
# ---------------------------------------------------------------------------


class AlignSurfaceTest(AlignCase):
    def test_pm_is_exempt_from_observation_and_watch(self):
        _sched, _facts, result = self.align(
            participants=[PM_ACTOR, "Cursor"],
            watch=watch_ready(("claim", "T-1")),
        )
        self.assertEqual([m.actor for m in result.members], ["Cursor"])

    def test_dual_state_fields_all_exposed(self):
        # 验收 2：界面同时能展示 watch.text、wait、allowed
        wait = {"waiting_for": "PM", "waiting_on": "T-1", "resume_when": "复核通过"}
        watch = watch_ready(
            ("claim", "T-1"), wait=wait, allowed=["claim", "merge"], reason="等复核"
        )
        _sched, _facts, result = self.align(watch=watch, state=WindowState.IDLE)
        member = self.member_of(result, "Cursor")
        self.assertEqual(member.watch, watch)  # 原始载荷（含 text）整包透传
        self.assertEqual(member.watch["text"], "阶段：可开工")
        self.assertEqual(member.wait, wait)
        self.assertEqual(member.allowed, ["claim", "merge"])
        self.assertEqual(member.ready_actions, ["claim"])
        self.assertEqual(member.ready_count, 1)
        dumped = member.to_dict()
        self.assertEqual(dumped["watch"]["text"], "阶段：可开工")
        self.assertEqual(dumped["wait"], wait)
        self.assertEqual(dumped["allowed"], ["claim", "merge"])

    def test_unbindable_member_still_shows_ledger_state(self):
        # 验收 1：不可送令成员仍显示账本状态
        watch = watch_ready(("claim", "T-1"), allowed=["view"])
        _sched, _facts, result = self.align(
            watch=watch, bindable=False, bindable_reason="未完成绑定校准"
        )
        member = self.member_of(result, "Cursor")
        self.assertFalse(member.bindable)
        self.assertEqual(member.ready_actions, ["claim"])  # 账本事实照常展示
        self.assertEqual(member.wait, None)
        self.assertEqual(member.schedule_state, ScheduleState.OBSERVE)
        self.assertEqual(member.schedule_reason, "未完成绑定校准")

    def test_observable_member_shows_window_state(self):
        # 验收 1：可观察成员同时显示窗口状态
        _sched, _facts, result = self.align(state=WindowState.BUSY)
        member = self.member_of(result, "Cursor")
        self.assertEqual(member.window_state, WindowState.BUSY)
        self.assertEqual(member.window_reason, "输入就绪")

    def test_missing_resolution_defaults_unsupported(self):
        sched = Scheduler()
        facts = make_facts(participants=["Cursor"], roles={"developer": {"names": ["Cursor"]}})
        result = sched.align(
            facts, caps_by_actor={"Cursor": make_caps()}, resolutions={}
        )
        self.assertEqual(result.members[0].window_state, WindowState.UNSUPPORTED)

    def test_roles_inverted_and_in_progress_collected(self):
        roles = {
            "architect": {"names": ["OpenCode"]},
            "developer": {"names": ["Cursor"]},
        }
        rows = [
            {"id": "T-1", "owner": "Cursor", "status": "in_progress"},
            {"id": "T-2", "owner": "Cursor", "status": "in_progress"},
            {"id": "T-3", "owner": "Cursor", "status": "pending"},
        ]
        _sched, _facts, result = self.align(
            participants=["OpenCode", "Cursor"], roles=roles, orchestrator="OpenCode", rows=rows
        )
        cursor = self.member_of(result, "Cursor")
        self.assertEqual(cursor.roles, ["developer"])
        self.assertEqual(cursor.in_progress_task_ids, ["T-1", "T-2"])
        opencode = self.member_of(result, "OpenCode")
        self.assertEqual(opencode.roles, ["architect"])

    def test_ledger_busy_and_window_busy_both_shown(self):
        # 「账本忙碌与窗口忙碌同时展示」：in_progress 任务 + busy 窗口并存
        rows = [{"id": "T-1", "owner": "Cursor", "status": "in_progress"}]
        watch = watch_ready(("resume", "T-1"))
        _sched, _facts, result = self.align(watch=watch, state=WindowState.BUSY, rows=rows)
        member = self.member_of(result, "Cursor")
        self.assertEqual(member.in_progress_task_ids, ["T-1"])
        self.assertEqual(member.window_state, WindowState.BUSY)
        self.assertEqual(member.schedule_state, ScheduleState.HOLD)


# ---------------------------------------------------------------------------
# 调度状态判定表（design.md §7.3 全分支）
# ---------------------------------------------------------------------------


class ScheduleStateTableTest(AlignCase):
    def state_of(self, **kw):
        _sched, _facts, result = self.align(**kw)
        member = self.member_of(result, kw.get("actor", "Cursor"))
        return member.schedule_state, member.schedule_reason

    # -- ask_user 覆盖顺序（fix_notes 优先于一切工作态） --

    def test_fix_notes_forces_ask_user(self):
        state, reason = self.state_of(watch=watch_ready(("fix_notes", "T-1")))
        self.assertEqual(state, ScheduleState.ASK_USER)
        self.assertIn("补充说明", reason)

    def test_fix_notes_wins_over_until_user_wait(self):
        watch = watch_ready(
            ("fix_notes", "T-1"),
            wait={"until": "user", "waiting_for": "用户"},
        )
        state, reason = self.state_of(watch=watch)
        self.assertEqual(state, ScheduleState.ASK_USER)
        self.assertIn("补充说明", reason)  # 不是"等待用户处理"

    def test_truncated_ready_without_visible_fix_notes_is_ask_user(self):
        # ready_count=6 但只可见 5 条且无 fix_notes → 不可知，转待用户处理
        watch = watch_ready(*[("claim", f"T-{i}") for i in range(5)], ready_count=6)
        state, reason = self.state_of(watch=watch)
        self.assertEqual(state, ScheduleState.ASK_USER)
        self.assertIn("截断", reason)

    def test_unknown_action_forces_ask_user(self):
        watch = watch_ready(("claim", "T-1"), ("teleport", "T-2"))
        state, reason = self.state_of(watch=watch)
        self.assertEqual(state, ScheduleState.ASK_USER)
        self.assertIn("teleport", reason)

    def test_until_user_wait_forces_ask_user(self):
        watch = watch_ready(wait={"until": "user", "waiting_for": "用户补材料"})
        state, reason = self.state_of(watch=watch)
        self.assertEqual(state, ScheduleState.ASK_USER)
        self.assertIn("wait --clear", reason)

    def test_blocked_action_forces_ask_user(self):
        watch = watch_ready(action="blocked", reason="等待依赖 T-0 合入")
        state, reason = self.state_of(watch=watch)
        self.assertEqual(state, ScheduleState.ASK_USER)
        self.assertIn("等待依赖 T-0 合入", reason)

    # -- hold --

    def test_ready_work_with_busy_window_holds(self):
        for state in (WindowState.BUSY, WindowState.USER_ACTIVE, WindowState.AWAITING_USER):
            with self.subTest(state=state):
                sched_state, reason = self.state_of(
                    watch=watch_ready(("claim", "T-1")), state=state
                )
                self.assertEqual(sched_state, ScheduleState.HOLD)
                self.assertIn("暂不打扰", reason)

    # -- wake_work --

    def test_idle_bindable_with_work_actions_wakes(self):
        for action in ("claim", "resume", "reclaim"):
            with self.subTest(action=action):
                sched_state, reason = self.state_of(
                    watch=watch_ready((action, "T-1"))
                )
                self.assertEqual(sched_state, ScheduleState.WAKE_WORK)
                self.assertTrue(reason)  # 验收 3：展示原因

    def test_all_ready_tasks_held_falls_to_observe(self):
        sched_state, reason = self.state_of(
            watch=watch_ready(("claim", "T-1")), holds={"T-1": {"actor": "Cursor"}}
        )
        self.assertEqual(sched_state, ScheduleState.OBSERVE)
        self.assertIn("holds.json", reason)

    def test_partially_held_still_wakes(self):
        sched_state, _reason = self.state_of(
            watch=watch_ready(("claim", "T-1"), ("claim", "T-2")),
            holds={"T-1": {"actor": "Cursor"}},
        )
        self.assertEqual(sched_state, ScheduleState.WAKE_WORK)

    # -- wake_architect（编排者补队列） --

    def test_orchestrator_add_batch_standalone_wakes_architect(self):
        state, reason = self.state_of(
            actor="OpenCode",
            participants=["OpenCode", "Cursor"],
            orchestrator="OpenCode",
            watch=watch_ready(("add_batch", "")),
            permissions={"wake_architect_batch": True},
        )
        self.assertEqual(state, ScheduleState.WAKE_ARCHITECT)
        self.assertIn("add_batch", reason)

    def test_orchestrator_add_batch_without_permission_falls_to_observe(self):
        state, _reason = self.state_of(
            actor="OpenCode",
            participants=["OpenCode", "Cursor"],
            orchestrator="OpenCode",
            watch=watch_ready(("add_batch", "")),
            permissions={"wake_architect_batch": False},
        )
        self.assertEqual(state, ScheduleState.OBSERVE)

    def test_orchestrator_batch_hold_blocks_wake(self):
        state, _reason = self.state_of(
            actor="OpenCode",
            participants=["OpenCode", "Cursor"],
            orchestrator="OpenCode",
            watch=watch_ready(("add_batch", "")),
            permissions={"wake_architect_batch": True},
            holds={ARCHITECT_BATCH_HOLD_KEY: {"actor": "OpenCode"}},
        )
        self.assertEqual(state, ScheduleState.OBSERVE)

    def test_add_batch_with_claim_is_still_standalone(self):
        # tasks.md RT-110 原文：含 add_batch 且不含 resume/reclaim/fix_notes 时
        # 编排者先补队列，**即使同时还有 claim** → 仍走 wake_architect
        state, _reason = self.state_of(
            actor="OpenCode",
            participants=["OpenCode", "Cursor"],
            orchestrator="OpenCode",
            watch=watch_ready(("add_batch", ""), ("claim", "T-1")),
            permissions={"wake_architect_batch": True},
        )
        self.assertEqual(state, ScheduleState.WAKE_ARCHITECT)

    def test_add_batch_with_resume_is_not_standalone(self):
        # resume 在排除集里 → add_batch 不独立 → 开工动作优先
        state, _reason = self.state_of(
            actor="OpenCode",
            participants=["OpenCode", "Cursor"],
            orchestrator="OpenCode",
            watch=watch_ready(("add_batch", ""), ("resume", "T-1")),
            permissions={"wake_architect_batch": True},
        )
        self.assertEqual(state, ScheduleState.WAKE_WORK)

    def test_non_orchestrator_add_batch_never_wakes_architect(self):
        state, _reason = self.state_of(
            watch=watch_ready(("add_batch", "")),
            permissions={"wake_architect_batch": True},
        )
        self.assertEqual(state, ScheduleState.OBSERVE)

    # -- wake_review（--next 点名） --

    def test_next_named_merge_wakes_review(self):
        state, reason = self.state_of(
            next_items=[{"task_id": "T-9", "action": "merge", "actor": "Cursor"}],
            rows=[{"id": "T-9", "owner": "OpenCode", "status": "in_review"}],
        )
        self.assertEqual(state, ScheduleState.WAKE_REVIEW)
        self.assertIn("merge", reason)

    def test_next_named_review_wakes_when_not_owner(self):
        state, _reason = self.state_of(
            next_items=[{"task_id": "T-9", "action": "review", "actor": "Cursor"}],
            rows=[{"id": "T-9", "owner": "OpenCode", "status": "in_review"}],
        )
        self.assertEqual(state, ScheduleState.WAKE_REVIEW)

    def test_next_named_owner_is_exempt(self):
        # 复核人不能是任务 owner
        state, _reason = self.state_of(
            next_items=[{"task_id": "T-9", "action": "merge", "actor": "Cursor"}],
            rows=[{"id": "T-9", "owner": "Cursor", "status": "in_review"}],
        )
        self.assertEqual(state, ScheduleState.OBSERVE)

    def test_review_only_watch_does_not_wake_work(self):
        # 仅含 review 不触发开工（开工由 --next 点名驱动）
        state, _reason = self.state_of(
            watch=watch_ready(("review", "T-9")),
        )
        self.assertEqual(state, ScheduleState.OBSERVE)

    # -- observe 兜底理由 --

    def test_waiting_without_user_shows_wait_reason(self):
        watch = watch_ready(wait={"waiting_for": "PM", "waiting_on": "T-1"})
        state, reason = self.state_of(watch=watch)
        self.assertEqual(state, ScheduleState.OBSERVE)
        self.assertIn("处于 waiting：PM", reason)

    def test_window_not_idle_and_not_busy_observe(self):
        state, reason = self.state_of(
            watch=watch_ready(("claim", "T-1")), state=WindowState.UNKNOWN
        )
        self.assertEqual(state, ScheduleState.OBSERVE)
        self.assertEqual(reason, "窗口非 idle")

    def test_no_ready_work_observe(self):
        state, reason = self.state_of(watch=watch_ready())
        self.assertEqual(state, ScheduleState.OBSERVE)
        self.assertEqual(reason, "无就绪工作")

    def test_no_watch_at_all_observe(self):
        state, reason = self.state_of(watch=None)
        self.assertEqual(state, ScheduleState.OBSERVE)
        self.assertEqual(reason, "无就绪工作")


# ---------------------------------------------------------------------------
# 验收 2：成员级待用户处理事项
# ---------------------------------------------------------------------------


class MemberAskUserTest(AlignCase):
    def test_anomaly_window_with_ready_work(self):
        for state in (
            WindowState.CONFLICT, WindowState.UNBOUND, WindowState.WRONG_PROJECT,
            WindowState.UNKNOWN, WindowState.ABSENT,
        ):
            with self.subTest(state=state):
                _sched, _facts, result = self.align(
                    watch=watch_ready(("claim", "T-1")), state=state
                )
                self.assertIn("window_anomaly", self.kinds(result))
                item = next(i for i in result.ask_user if i.kind == "window_anomaly")
                self.assertIn(state.value, item.text)
                self.assertEqual(item.actor, "Cursor")

    def test_anomaly_window_without_ready_work_is_quiet(self):
        _sched, _facts, result = self.align(state=WindowState.CONFLICT)
        self.assertNotIn("window_anomaly", self.kinds(result))

    def test_ledger_blocked_item(self):
        watch = watch_ready(action="blocked", reason="等外部依赖")
        _sched, _facts, result = self.align(watch=watch)
        item = next(i for i in result.ask_user if i.kind == "blocked")
        self.assertIn("等外部依赖", item.text)

    def test_task_row_blocked_item(self):
        rows = [{"id": "T-5", "owner": "Cursor", "status": "blocked"}]
        _sched, _facts, result = self.align(rows=rows)
        item = next(i for i in result.ask_user if i.kind == "task_blocked")
        self.assertEqual(item.task_id, "T-5")
        self.assertIn("T-5", item.text)

    def test_blocked_row_of_other_member_ignored(self):
        rows = [{"id": "T-5", "owner": "OpenCode", "status": "blocked"}]
        _sched, _facts, result = self.align(rows=rows)
        self.assertNotIn("task_blocked", self.kinds(result))

    def test_fix_notes_and_unknown_items(self):
        _sched, _facts, result = self.align(watch=watch_ready(("fix_notes", "T-1")))
        self.assertIn("fix_notes", self.kinds(result))

        truncated = watch_ready(*[("claim", f"T-{i}") for i in range(5)], ready_count=6)
        _sched, _facts, result = self.align(watch=truncated)
        self.assertIn("fix_notes_unknown", self.kinds(result))

    def test_wait_user_item(self):
        watch = watch_ready(wait={"until": "user", "waiting_for": "用户"})
        _sched, _facts, result = self.align(watch=watch)
        self.assertIn("wait_user", self.kinds(result))

    def test_vision_blocked_bar_item(self):
        vision = VisionReading(
            current_folder="proj", session_title="s", generating=False,
            awaiting_user=False, blocked_reason="额度用尽", composer_visible=True,
            evidence="额度错误条", confidence=0.9,
        )
        _sched, _facts, result = self.align(vision=vision)
        item = next(i for i in result.ask_user if i.kind == "vision_blocked")
        self.assertIn("额度用尽", item.text)

    def test_unknown_action_item(self):
        watch = watch_ready(("claim", "T-1"), ("dance", "T-2"))
        _sched, _facts, result = self.align(watch=watch)
        item = next(i for i in result.ask_user if i.kind == "unknown_action")
        self.assertIn("dance", item.text)

    def test_multiple_anomalies_all_collected(self):
        vision = VisionReading(
            current_folder="proj", session_title="s", generating=False,
            awaiting_user=False, blocked_reason="Codex 额度用尽", composer_visible=True,
            evidence="添加额度", confidence=0.9,
        )
        watch = watch_ready(
            ("fix_notes", "T-1"), ("dance", "T-2"), ("claim", "T-3"),
            wait={"until": "user", "waiting_for": "用户"},
        )
        rows = [{"id": "T-7", "owner": "Cursor", "status": "blocked"}]
        _sched, _facts, result = self.align(
            watch=watch, state=WindowState.UNKNOWN, rows=rows, vision=vision
        )
        kinds = set(self.kinds(result))
        self.assertTrue(
            {"window_anomaly", "fix_notes", "unknown_action", "wait_user",
             "task_blocked", "vision_blocked"} <= kinds
        )

    def test_healthy_member_is_quiet(self):
        _sched, _facts, result = self.align(watch=watch_ready(("claim", "T-1")))
        self.assertEqual(result.ask_user, [])


# ---------------------------------------------------------------------------
# 全局待用户处理事项（design.md §7.3 清单）
# ---------------------------------------------------------------------------


class GlobalAskUserTest(AlignCase):
    def test_pool_not_initialized(self):
        _sched, _facts, result = self.align(initialized=False)
        self.assertIn("pool_not_initialized", self.kinds(result))
        item = next(i for i in result.ask_user if i.kind == "pool_not_initialized")
        self.assertIn("尚未初始化任务池", item.text)

    def test_no_initial_commit_from_human_text(self):
        _sched, _facts, result = self.align(human_text="阶段：空闲\n仓库没有初始提交")
        self.assertIn("no_initial_commit", self.kinds(result))

    def test_no_initial_commit_from_summary_text(self):
        summary = {"open_count": 0, "text": "当前仓库没有初始提交，不能进入研发"}
        _sched, _facts, result = self.align(summary=summary)
        self.assertIn("no_initial_commit", self.kinds(result))

    def test_next_pointing_to_pm(self):
        next_items = [{"task_id": "T-1", "action": "merge", "actor": PM_ACTOR}]
        _sched, _facts, result = self.align(next_items=next_items)
        item = next(i for i in result.ask_user if i.kind == "next_to_pm")
        self.assertEqual(item.task_id, "T-1")

    def test_next_pointing_to_unbindable_member(self):
        next_items = [{"task_id": "T-2", "action": "claim", "actor": "Cursor"}]
        _sched, _facts, result = self.align(
            next_items=next_items, bindable=False, bindable_reason="未绑定"
        )
        item = next(i for i in result.ask_user if i.kind == "next_to_unbindable")
        self.assertIn("Cursor", item.text)

    def test_next_pointing_to_bindable_member_is_quiet(self):
        next_items = [{"task_id": "T-2", "action": "claim", "actor": "Cursor"}]
        _sched, _facts, result = self.align(next_items=next_items)
        self.assertNotIn("next_to_unbindable", self.kinds(result))
        self.assertNotIn("next_to_pm", self.kinds(result))

    def test_no_independent_reviewer(self):
        skipped = [{"task_id": "T-3", "reason": "No eligible independent member"}]
        _sched, _facts, result = self.align(skipped_items=skipped)
        item = next(i for i in result.ask_user if i.kind == "no_independent_reviewer")
        self.assertIn("用户亲自复核", item.text)

    def test_empty_queue_with_add_batch_prompts_phase_close(self):
        # 验收 4：空队列且编排者 watch 含 add_batch → 阶段关闭由用户决定
        summary = {"open_count": 0}
        _sched, _facts, result = self.align(
            actor="OpenCode",
            participants=["OpenCode", "Cursor"],
            orchestrator="OpenCode",
            watch=watch_ready(("add_batch", "")),
            summary=summary,
        )
        item = next(i for i in result.ask_user if i.kind == "phase_close")
        self.assertIn("阶段关闭仍由用户决定", item.text)

    def test_nonempty_queue_with_add_batch_is_quiet(self):
        summary = {"open_count": 3}
        _sched, _facts, result = self.align(
            actor="OpenCode",
            participants=["OpenCode", "Cursor"],
            orchestrator="OpenCode",
            watch=watch_ready(("add_batch", "")),
            summary=summary,
        )
        self.assertNotIn("phase_close", self.kinds(result))

    def test_healthy_project_is_quiet(self):
        _sched, _facts, result = self.align(watch=watch_ready(("claim", "T-1")))
        self.assertEqual(result.ask_user, [])


# ---------------------------------------------------------------------------
# 验收 3/5：展示原因、租约提示、快照装配
# ---------------------------------------------------------------------------


class SnapshotAssemblyTest(AlignCase):
    def test_wake_states_always_carry_reason(self):
        # 验收 3：具备叫醒条件时界面展示原因（schedule_reason 非空）
        _sched, _facts, result = self.align(watch=watch_ready(("claim", "T-1")))
        for member in result.members:
            if member.schedule_state in (
                ScheduleState.WAKE_WORK, ScheduleState.WAKE_REVIEW,
                ScheduleState.WAKE_ARCHITECT, ScheduleState.HOLD,
                ScheduleState.ASK_USER,
            ):
                self.assertTrue(member.schedule_reason, member.actor)

    def test_lease_hints_pass_through_without_side_effects(self):
        # 验收 5：租约到期只提示可回收——调度器不代调 reclaim，holds 不变
        hints = [{"task_id": "T-1", "owner": "Cursor", "lease_hours": 12}]
        sched, facts, result = self.align(watch=watch_ready(("claim", "T-1")))
        facts.lease_hints = hints
        snapshot = sched.build_snapshot(
            project_id="p", repo_path="D:/a", taken_at="t",
            facts=facts, members=result.members, ask_user=result.ask_user,
        )
        self.assertEqual(snapshot.ledger.lease_hints, hints)
        self.assertEqual(sched.holds, {})

    def test_build_snapshot_wires_state(self):
        sched, facts, result = self.align(watch=watch_ready(("claim", "T-1")))
        sched.load_holds({"T-1": {"actor": "Cursor"}})
        facts.error = "CLI 超时"
        snapshot = sched.build_snapshot(
            project_id="demo", repo_path="D:/a/App", taken_at="2026-12-25T20:00:00",
            facts=facts, members=result.members, ask_user=result.ask_user,
            auto_send_enabled=True, paused=False, window_observation_ready=True,
            explanation="说明文本", explanation_source="model",
        )
        self.assertEqual(snapshot.project_id, "demo")
        self.assertEqual(snapshot.holds, {"T-1": {"actor": "Cursor"}})
        self.assertTrue(snapshot.auto_send_enabled)
        self.assertTrue(snapshot.window_observation_ready)
        self.assertEqual(snapshot.explanation, "说明文本")
        self.assertEqual(snapshot.explanation_source, "model")
        self.assertEqual(snapshot.ledger_error, "CLI 超时")
        # holds 是拷贝：改快照不动调度器状态
        snapshot.holds["T-1"] = {"mutated": True}
        self.assertEqual(sched.holds["T-1"], {"actor": "Cursor"})

    def test_snapshot_changed_tracks_content_hash(self):
        sched, facts, result = self.align(watch=watch_ready(("claim", "T-1")))
        first = sched.build_snapshot(
            project_id="p", repo_path="D:/a", taken_at="t1",
            facts=facts, members=result.members, ask_user=result.ask_user,
        )
        self.assertTrue(sched.snapshot_changed(first))
        same = sched.build_snapshot(
            project_id="p", repo_path="D:/a", taken_at="t2",  # 仅时间戳
            facts=facts, members=result.members, ask_user=result.ask_user,
        )
        self.assertFalse(sched.snapshot_changed(same))


if __name__ == "__main__":
    unittest.main()
