"""Dual-state alignment, wake arbitration, 180s confirmation, holds (RT-110/RT-202).

Implements design.md sections 7.3 (ScheduleState), 8.4 (PendingConfirmation)
and 9 (arbitration priority).  This module is pure logic plus in-memory
state: it performs no Win32 calls, no subprocess calls and no file I/O.
The app layer (``app.py``) feeds it ledger facts, window resolutions and
observation records, executes any send the scheduler approves, and persists
holds through ``store.ProjectStore``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .identity import ActorCapabilities
from .ledger import PM_ACTOR, classify_watch_ready
from .snapshot import (
    AskUserItem,
    GlobalSnapshot,
    HoldRecord,
    LedgerFacts,
    MemberSnapshot,
    PendingConfirmation,
    ScheduleState,
    VisionReading,
    WakeType,
    WindowState,
)
from .windows import INPUT_IDLE_AVOID_SEC

# ---------------------------------------------------------------------------
# Constants (design.md 7.3 / 8.4 / 9, tasks.md RT-110 / RT-202)
# ---------------------------------------------------------------------------

#: Default confirmation window, design.md 8.4.
CONFIRM_TIMEOUT_SEC = 180.0

#: Fixed holds key for orchestrator pool-entry wakes (design.md 8.4).
ARCHITECT_BATCH_HOLD_KEY = "architect-batch"

#: The role whose member is the orchestrator (design.md 6.2 / team()).
ORCHESTRATOR_ROLE = "architect"

#: Window states that mean "busy, do not disturb" (design.md 7.3 hold row).
_BUSY_WINDOW_STATES = frozenset(
    {WindowState.BUSY, WindowState.USER_ACTIVE, WindowState.AWAITING_USER}
)

#: Window states that count as "anomaly" for the ask_user list (design.md 7.3).
_ANOMALY_WINDOW_STATES = frozenset(
    {
        WindowState.CONFLICT,
        WindowState.UNBOUND,
        WindowState.WRONG_PROJECT,
        WindowState.UNKNOWN,
        WindowState.ABSENT,
    }
)

#: Ledger watch actions that mean "ready to start work" (design.md 7.3).
_WORK_ACTIONS = frozenset({"resume", "reclaim", "claim"})

#: Ledger watch / --next actions that mean "review or merge" (design.md 7.3).
_REVIEW_ACTIONS = frozenset({"merge", "review"})

#: Arbitration tiers, design.md 9 (lower number = higher priority).
_TIER_RESUME_RECLAIM = 1
_TIER_ARCHITECT = 2
_TIER_CLAIM = 3
_TIER_MERGE = 4
_TIER_REVIEW = 5

#: Skipped-reason fragment emitted by the task pool when no independent
#: reviewer exists (single-tool project -> the user must review personally).
_NO_INDEPENDENT_MEMBER = "No eligible independent member"

#: Marker string for "repository has no initial commit" (design.md 7.3).
_NO_INITIAL_COMMIT = "没有初始提交"


# ---------------------------------------------------------------------------
# Result dataclasses
# ---------------------------------------------------------------------------


@dataclass
class AlignResult:
    """Output of :meth:`Scheduler.align`."""

    members: List[MemberSnapshot] = field(default_factory=list)
    ask_user: List[AskUserItem] = field(default_factory=list)


@dataclass
class WakeCandidate:
    """The single window the scheduler approves for waking this cycle."""

    actor: str
    hwnd: int
    wake_type: str  # WakeType value
    schedule_state: ScheduleState
    target_task_ids: List[str] = field(default_factory=list)
    tier: int = 0
    next_rank: int = 0
    participant_index: int = 0
    reason: str = ""


@dataclass
class ConfirmationCheck:
    """Outcome of :meth:`Scheduler.check_confirmation`."""

    status: str  # "none" | "pending" | "effective" | "timeout"
    detail: str = ""


@dataclass
class GlobalGate:
    """Result of the pre-arbitration global gate (design.md 9 step 11)."""

    allowed: bool
    reason: str = ""


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------


class Scheduler:
    """Cross-cycle scheduling state and pure decision logic.

    The scheduler owns:

    * the in-memory :class:`PendingConfirmation` (design.md 8.4),
    * the user-pause flag and the lock-resume skip flag (design.md 9),
    * the current holds map (design.md 7.3 / 8.4),
    * per-cycle alignment, arbitration and confirmation checks.

    It never touches Win32, the filesystem or the task-pool CLI directly.
    """

    def __init__(
        self,
        *,
        confirm_timeout_sec: float = CONFIRM_TIMEOUT_SEC,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.confirm_timeout_sec = float(confirm_timeout_sec)
        self._clock = clock
        #: In-memory confirmation tracker (design.md 8.4).
        self.pending: Optional[PendingConfirmation] = None
        #: User pressed "pause" (design.md 9 step 2).
        self.user_paused: bool = False
        #: First cycle after a lock/sleep resume: observe only (design.md 9 step 3).
        self.lock_resume_skip: bool = False
        #: Current holds map, keyed by task_id or :data:`ARCHITECT_BATCH_HOLD_KEY`.
        self.holds: Dict[str, Dict[str, Any]] = {}
        #: Hash of the last snapshot, for change detection (design.md 9 step 12).
        self._last_snapshot_hash: str = ""

    # -- state helpers ------------------------------------------------------

    def note_lock_resume(self) -> None:
        """Mark that the system just resumed from lock/sleep (design.md 9 step 3)."""
        self.lock_resume_skip = True

    def set_paused(self, paused: bool) -> None:
        """User pressed pause / resume (design.md 9 step 2)."""
        self.user_paused = bool(paused)

    def on_send_aborted(self) -> None:
        """User grabbed the foreground mid-send: void this cycle, pause (8.4)."""
        self.user_paused = True
        self.pending = None

    def load_holds(self, holds: Dict[str, Dict[str, Any]]) -> None:
        """Replace the in-memory holds map (called by app.py from the store)."""
        self.holds = dict(holds or {})

    def clear_hold(self, key: str) -> bool:
        """User clicked "handled, allow retry": drop the hold (RT-203)."""
        return self.holds.pop(str(key), None) is not None

    # -- holds pruning (design.md 9 step 7, RT-202) -------------------------

    def prune_holds(self, facts: LedgerFacts) -> List[str]:
        """Drop holds whose trigger condition no longer holds.

        Returns the list of cleared keys so the app can persist the change.

        * ``architect-batch`` clears once ``open_count > 0`` (RT-202 #5).
        * a task hold clears once the task's current status differs from
          ``ledger_status_at_hold`` (RT-202 #5), or the task vanished from
          the open list (which also means its status changed).
        """
        cleared: List[str] = []
        if not facts.initialized:
            return cleared
        # Architect-batch: auto-clear when open tasks appear.
        if ARCHITECT_BATCH_HOLD_KEY in self.holds:
            if facts.open_count > 0:
                self.holds.pop(ARCHITECT_BATCH_HOLD_KEY, None)
                cleared.append(ARCHITECT_BATCH_HOLD_KEY)
        # Task holds: auto-clear when status changed.
        status_by_id: Dict[str, str] = {}
        for row in facts.rows:
            tid = str(row.get("id", ""))
            if tid:
                status_by_id[tid] = str(row.get("status", ""))
        for key in list(self.holds.keys()):
            if key == ARCHITECT_BATCH_HOLD_KEY:
                continue
            record = self.holds.get(key) or {}
            expected = str(record.get("ledger_status_at_hold", ""))
            current = status_by_id.get(key)
            # Task gone from the open list -> status definitely changed.
            if current is None or current != expected:
                self.holds.pop(key, None)
                cleared.append(key)
        return cleared

    # -- alignment (RT-110, design.md 7.3) ----------------------------------

    def align(
        self,
        facts: LedgerFacts,
        *,
        caps_by_actor: Dict[str, ActorCapabilities],
        resolutions: Dict[str, Dict[str, Any]],
        vision_by_actor: Optional[Dict[str, Optional[VisionReading]]] = None,
        permissions: Optional[Dict[str, bool]] = None,
    ) -> AlignResult:
        """Build per-member snapshots and the ask-user list for one cycle.

        ``resolutions`` is the ``{actor: {state, hwnd, reason, ...}}`` mapping
        returned by :func:`windows.resolve_for_members`.
        """
        permissions = permissions or {}
        vision_by_actor = vision_by_actor or {}
        members: List[MemberSnapshot] = []
        ask_user: List[AskUserItem] = []

        roles_by_actor = self._invert_roles(facts.roles)
        in_progress_by_actor = self._in_progress_by_actor(facts)

        # Index --next items by task for review/merge detection.
        next_by_task: Dict[str, Dict[str, Any]] = {}
        for item in facts.next_items:
            tid = str(item.get("task_id", ""))
            if tid:
                next_by_task.setdefault(tid, item)

        orchestrator = self._find_orchestrator(facts, roles_by_actor)

        for actor in facts.participants:
            actor = str(actor)
            if not actor or actor == PM_ACTOR:
                continue  # PM is exempt from window observation and watch.
            caps = caps_by_actor.get(actor)
            resolution = resolutions.get(actor) or {}
            watch_payload = facts.watches.get(actor)
            classified = classify_watch_ready(watch_payload) if watch_payload else None

            member = MemberSnapshot(
                actor=actor,
                roles=list(roles_by_actor.get(actor, [])),
                client_type=caps.client_type if caps else "",
                observable=caps.observable if caps else False,
                bindable=caps.bindable if caps else False,
                bindable_reason=caps.bindable_reason if caps else "",
                window_state=resolution.get("state", WindowState.UNSUPPORTED),
                window_reason=str(resolution.get("reason", "")),
                hwnd=resolution.get("hwnd"),
                vision=vision_by_actor.get(actor),
                watch=watch_payload,
                schedule_state=ScheduleState.OBSERVE,
                schedule_reason="",
                ready_actions=list(classified["actions"]) if classified else [],
                ready_count=int(classified["ready_count"]) if classified else 0,
                wait=classified["wait"] if classified else None,
                allowed=list(classified["allowed"]) if classified else [],
                in_progress_task_ids=list(in_progress_by_actor.get(actor, [])),
            )
            self._assign_schedule_state(
                member,
                facts,
                classified,
                roles_by_actor,
                orchestrator,
                next_by_task,
                permissions,
            )
            members.append(member)
            ask_user.extend(self._member_ask_user_items(member, facts, classified, permissions))

        # Global ask-user items (not tied to a single member's window).
        ask_user.extend(self._global_ask_user_items(facts, orchestrator, roles_by_actor, caps_by_actor, next_by_task))
        return AlignResult(members=members, ask_user=ask_user)

    # -- schedule state (design.md 7.3) -------------------------------------

    def _assign_schedule_state(
        self,
        member: MemberSnapshot,
        facts: LedgerFacts,
        classified: Optional[Dict[str, Any]],
        roles_by_actor: Dict[str, List[str]],
        orchestrator: str,
        next_by_task: Dict[str, Dict[str, Any]],
        permissions: Dict[str, bool],
    ) -> None:
        """Compute ``member.schedule_state`` and ``member.schedule_reason``."""
        actions = set(member.ready_actions)
        is_idle = member.window_state == WindowState.IDLE
        is_bindable = member.bindable
        has_work = bool(actions & _WORK_ACTIONS)
        has_review = bool(actions & _REVIEW_ACTIONS)
        is_orchestrator = member.actor == orchestrator
        add_batch_standalone = bool(classified and classified.get("add_batch_standalone"))

        # -- wake_architect (design.md 7.3, RT-202) --
        if (
            is_orchestrator
            and add_batch_standalone
            and is_bindable
            and is_idle
            and permissions.get("wake_architect_batch", False)
            and ARCHITECT_BATCH_HOLD_KEY not in self.holds
        ):
            member.schedule_state = ScheduleState.WAKE_ARCHITECT
            member.schedule_reason = "编排者有待补队列（add_batch），窗口空闲，可叫醒入池"
            return

        # -- ask_user overrides work states when a human item applies --
        # (fix_notes, blocked, until=user wait, anomaly-with-ready-work)
        if classified:
            if classified.get("has_fix_notes"):
                member.schedule_state = ScheduleState.ASK_USER
                member.schedule_reason = "需要补充说明（fix_notes），转入待用户处理"
                return
            if classified.get("fix_notes_unknown"):
                member.schedule_state = ScheduleState.ASK_USER
                member.schedule_reason = "可见就绪列表被截断，无法确认是否含 fix_notes"
                return
            if classified.get("unknown_actions"):
                member.schedule_state = ScheduleState.ASK_USER
                member.schedule_reason = "watch 含未知动作：{}".format(
                    ", ".join(classified["unknown_actions"])
                )
                return

        wait = classified.get("wait") if classified else None
        if wait and str(wait.get("until", "")) == "user":
            member.schedule_state = ScheduleState.ASK_USER
            member.schedule_reason = "等待用户处理（until=user），尚未 wait --clear"
            return

        if classified and str(classified.get("action", "")) == "blocked":
            member.schedule_state = ScheduleState.ASK_USER
            member.schedule_reason = "账本 blocked：{}".format(classified.get("reason", ""))
            return

        # -- hold: ready work but window busy --
        if (has_work or has_review) and member.window_state in _BUSY_WINDOW_STATES:
            member.schedule_state = ScheduleState.HOLD
            member.schedule_reason = "有就绪工作但窗口处于 {}，暂不打扰".format(
                member.window_state.value
            )
            return

        # -- wake_work: resume/reclaim/claim with bindable + idle --
        if is_bindable and is_idle and has_work:
            # Filter out tasks currently in holds.
            ready_tasks = self._ready_task_ids(member, classified)
            unheld = [t for t in ready_tasks if t not in self.holds]
            if unheld or not ready_tasks:
                member.schedule_state = ScheduleState.WAKE_WORK
                member.schedule_reason = "bindable + 窗口 idle + watch 含开工动作，可叫醒"
                return
            member.schedule_state = ScheduleState.OBSERVE
            member.schedule_reason = "就绪任务均在 holds.json 中，暂不叫醒"
            return

        # -- wake_review: --next names this member for merge/review --
        if is_bindable and is_idle:
            review_hit = self._review_next_hit(member, facts, next_by_task)
            if review_hit is not None:
                member.schedule_state = ScheduleState.WAKE_REVIEW
                member.schedule_reason = "--next 点名执行 {}，可叫醒".format(
                    review_hit.get("action", "")
                )
                return

        # -- observe (default) --
        if not facts.participants:
            member.schedule_state = ScheduleState.OBSERVE
            member.schedule_reason = "无账本数据"
        elif wait:
            member.schedule_state = ScheduleState.OBSERVE
            member.schedule_reason = "处于 waiting：{}".format(wait.get("waiting_for", ""))
        elif not is_bindable:
            member.schedule_state = ScheduleState.OBSERVE
            member.schedule_reason = member.bindable_reason or "不可送令"
        else:
            member.schedule_state = ScheduleState.OBSERVE
            member.schedule_reason = "无就绪工作" if not has_work and not has_review else "窗口非 idle"

    # -- ask-user collection (design.md 7.3 list, RT-110) ------------------

    def _member_ask_user_items(
        self,
        member: MemberSnapshot,
        facts: LedgerFacts,
        classified: Optional[Dict[str, Any]],
        permissions: Dict[str, bool],
    ) -> List[AskUserItem]:
        """Collect per-member ask-user items (design.md 7.3 bullet list)."""
        items: List[AskUserItem] = []
        actions = set(member.ready_actions)
        has_work = bool(actions & _WORK_ACTIONS)

        # 1. Window anomaly + ready work.
        if member.window_state in _ANOMALY_WINDOW_STATES and has_work:
            items.append(
                AskUserItem(
                    kind="window_anomaly",
                    text="成员 {} 窗口状态 {}，且有就绪工作".format(
                        member.actor, member.window_state.value
                    ),
                    actor=member.actor,
                )
            )

        # 2. Ledger blocked or task status blocked.
        if classified and str(classified.get("action", "")) == "blocked":
            items.append(
                AskUserItem(
                    kind="blocked",
                    text="成员 {} 账本 blocked：{}".format(
                        member.actor, classified.get("reason", "")
                    ),
                    actor=member.actor,
                )
            )
        for row in facts.rows:
            if str(row.get("owner", "")) == member.actor and str(row.get("status", "")) == "blocked":
                items.append(
                    AskUserItem(
                        kind="task_blocked",
                        text="任务 {} 状态 blocked（owner {}）".format(
                            row.get("id", ""), member.actor
                        ),
                        actor=member.actor,
                        task_id=str(row.get("id", "")),
                    )
                )

        # 3. fix_notes needed.
        if classified and classified.get("has_fix_notes"):
            items.append(
                AskUserItem(
                    kind="fix_notes",
                    text="成员 {} 需要补充说明（fix_notes）".format(member.actor),
                    actor=member.actor,
                )
            )
        elif classified and classified.get("fix_notes_unknown"):
            items.append(
                AskUserItem(
                    kind="fix_notes_unknown",
                    text="成员 {} 可见就绪列表被截断，无法确认是否含 fix_notes".format(
                        member.actor
                    ),
                    actor=member.actor,
                )
            )

        # 4. until=user wait not yet cleared.
        wait = classified.get("wait") if classified else None
        if wait and str(wait.get("until", "")) == "user":
            items.append(
                AskUserItem(
                    kind="wait_user",
                    text="成员 {} 等待用户处理（until=user），尚未 wait --clear".format(
                        member.actor
                    ),
                    actor=member.actor,
                )
            )

        # 12. Vision-read blocked bar (quota failure, etc.).
        vision = member.vision
        if vision and vision.blocked_reason:
            items.append(
                AskUserItem(
                    kind="vision_blocked",
                    text="成员 {} 窗口读图发现阻塞：{}".format(member.actor, vision.blocked_reason),
                    actor=member.actor,
                )
            )

        # Unknown actions in watch.
        if classified and classified.get("unknown_actions"):
            items.append(
                AskUserItem(
                    kind="unknown_action",
                    text="成员 {} watch 含未知动作：{}".format(
                        member.actor, ", ".join(classified["unknown_actions"])
                    ),
                    actor=member.actor,
                )
            )

        return items

    def _global_ask_user_items(
        self,
        facts: LedgerFacts,
        orchestrator: str,
        roles_by_actor: Dict[str, List[str]],
        caps_by_actor: Dict[str, ActorCapabilities],
        next_by_task: Dict[str, Dict[str, Any]],
    ) -> List[AskUserItem]:
        """Collect project-level ask-user items (design.md 7.3, RT-110)."""
        items: List[AskUserItem] = []

        # 11. Pool not initialized.
        if not facts.initialized:
            items.append(
                AskUserItem(
                    kind="pool_not_initialized",
                    text="仓库尚未初始化任务池",
                )
            )

        # 9. No initial commit.
        human = facts.human_text or ""
        summary_text = str(facts.summary.get("text", "")) if isinstance(facts.summary, dict) else ""
        if _NO_INITIAL_COMMIT in human or _NO_INITIAL_COMMIT in summary_text:
            items.append(
                AskUserItem(
                    kind="no_initial_commit",
                    text="仓库还没有初始提交，不能进入研发",
                )
            )

        # 6. --next points to PM or a member that cannot be sent to.
        for item in facts.next_items:
            actor = str(item.get("actor", ""))
            action = str(item.get("action", ""))
            tid = str(item.get("task_id", ""))
            if actor == PM_ACTOR:
                items.append(
                    AskUserItem(
                        kind="next_to_pm",
                        text="--next 指向 PM（任务 {}，动作 {}），需要用户处理".format(tid, action),
                        task_id=tid,
                    )
                )
            elif actor and actor != PM_ACTOR:
                caps = caps_by_actor.get(actor)
                if caps and not caps.bindable:
                    items.append(
                        AskUserItem(
                            kind="next_to_unbindable",
                            text="--next 指向不可送令成员 {}（任务 {}，动作 {}）".format(
                                actor, tid, action
                            ),
                            actor=actor,
                            task_id=tid,
                        )
                    )

        # 7. Single-tool project: no eligible independent reviewer.
        for item in facts.skipped_items:
            reason = str(item.get("reason", ""))
            if _NO_INDEPENDENT_MEMBER in reason:
                items.append(
                    AskUserItem(
                        kind="no_independent_reviewer",
                        text="任务 {} 无独立复核人（单工具项目），需要用户亲自复核".format(
                            item.get("task_id", "")
                        ),
                        task_id=str(item.get("item", {}).get("task_id", "") if isinstance(item.get("item"), dict) else item.get("task_id", "")),
                    )
                )

        # 10. Empty queue + orchestrator add_batch: phase close is user's call.
        if facts.open_count == 0 and orchestrator:
            watch = facts.watches.get(orchestrator)
            if watch:
                classified = classify_watch_ready(watch)
                if classified.get("add_batch_standalone"):
                    items.append(
                        AskUserItem(
                            kind="phase_close",
                            text="空队列且编排者 {} ready 含 add_batch：阶段关闭仍由用户决定".format(
                                orchestrator
                            ),
                            actor=orchestrator,
                        )
                    )

        return items

    # -- wake arbitration (design.md 9, RT-202) -----------------------------

    def global_gate(
        self,
        *,
        auto_send_enabled: bool,
        idle_seconds: Optional[float],
    ) -> GlobalGate:
        """Pre-arbitration global gate (design.md 9 step 11).

        Checks: auto_send on, not user-paused, keyboard/mouse idle >= 15s,
        no pending confirmation, ledger gate passed, and not in the
        lock-resume skip cycle.
        """
        if self.user_paused:
            return GlobalGate(False, "用户已暂停")
        if self.lock_resume_skip:
            return GlobalGate(False, "锁屏唤醒首周期，只观察不送令")
        if self.pending is not None:
            return GlobalGate(False, "存在未完成的 180s 确认")
        if not auto_send_enabled:
            return GlobalGate(False, "自动送令未打开")
        if idle_seconds is not None and idle_seconds < INPUT_IDLE_AVOID_SEC:
            return GlobalGate(False, "键鼠未空闲满 {} 秒".format(int(INPUT_IDLE_AVOID_SEC)))
        return GlobalGate(True, "")

    def select_wake(
        self,
        members: Sequence[MemberSnapshot],
        facts: LedgerFacts,
    ) -> Optional[WakeCandidate]:
        """Pick at most one window to wake this cycle (design.md 9).

        Applies the four-tier priority and the same-tier tie-breakers
        (``--next`` rank, then ``participants`` order).  Returns ``None``
        when no member qualifies or the global gate blocks.
        """
        gate = self.global_gate(
            auto_send_enabled=self._auto_send_enabled,
            idle_seconds=self._idle_seconds,
        )
        if not gate.allowed:
            return None

        candidates: List[WakeCandidate] = []
        participant_order = {a: i for i, a in enumerate(facts.participants)}

        # Index --next items by task for rank lookup.
        next_rank_by_task: Dict[str, int] = {}
        for rank, item in enumerate(facts.next_items):
            tid = str(item.get("task_id", ""))
            if tid and tid not in next_rank_by_task:
                next_rank_by_task[tid] = rank

        for member in members:
            if member.schedule_state == ScheduleState.WAKE_WORK:
                classified = self._classify_member_watch(member)
                actions = set(member.ready_actions)
                ready_tasks = self._ready_task_ids(member, classified)
                unheld = [t for t in ready_tasks if t not in self.holds]
                if not unheld:
                    continue
                if actions & {"resume", "reclaim"}:
                    tier = _TIER_RESUME_RECLAIM
                    wake_type = WakeType.RESUME.value
                elif "claim" in actions:
                    tier = _TIER_CLAIM
                    wake_type = WakeType.CLAIM.value
                else:
                    continue
                rank = min((next_rank_by_task.get(t, 999) for t in unheld), default=999)
                candidates.append(
                    WakeCandidate(
                        actor=member.actor,
                        hwnd=member.hwnd or 0,
                        wake_type=wake_type,
                        schedule_state=member.schedule_state,
                        target_task_ids=unheld,
                        tier=tier,
                        next_rank=rank,
                        participant_index=participant_order.get(member.actor, 999),
                        reason=member.schedule_reason,
                    )
                )
            elif member.schedule_state == ScheduleState.WAKE_ARCHITECT:
                if ARCHITECT_BATCH_HOLD_KEY in self.holds:
                    continue
                candidates.append(
                    WakeCandidate(
                        actor=member.actor,
                        hwnd=member.hwnd or 0,
                        wake_type=WakeType.ARCHITECT_BATCH.value,
                        schedule_state=member.schedule_state,
                        target_task_ids=[],
                        tier=_TIER_ARCHITECT,
                        next_rank=999,
                        participant_index=participant_order.get(member.actor, 999),
                        reason=member.schedule_reason,
                    )
                )
            elif member.schedule_state == ScheduleState.WAKE_REVIEW:
                classified = self._classify_member_watch(member)
                hit = self._review_next_hit(member, facts, {})
                if hit is None:
                    continue
                tid = str(hit.get("task_id", ""))
                action = str(hit.get("action", ""))
                if tid in self.holds:
                    continue
                # Verify the member is not the owner of the task.
                if self._is_owner(facts, tid, member.actor):
                    continue
                tier = _TIER_MERGE if action == "merge" else _TIER_REVIEW
                candidates.append(
                    WakeCandidate(
                        actor=member.actor,
                        hwnd=member.hwnd or 0,
                        wake_type=WakeType.MERGE.value if action == "merge" else WakeType.REVIEW.value,
                        schedule_state=member.schedule_state,
                        target_task_ids=[tid] if tid else [],
                        tier=tier,
                        next_rank=next_rank_by_task.get(tid, 999),
                        participant_index=participant_order.get(member.actor, 999),
                        reason=member.schedule_reason,
                    )
                )

        if not candidates:
            return None
        # Sort: tier asc, then merge-before-review within tier 4, then --next
        # rank asc, then participants order asc.
        candidates.sort(key=lambda c: (c.tier, c.next_rank, c.participant_index))
        return candidates[0]

    # -- confirmation tracking (design.md 8.4, RT-202) ---------------------

    def begin_confirmation(
        self,
        candidate: WakeCandidate,
        facts: LedgerFacts,
        receipt_id: str,
    ) -> PendingConfirmation:
        """Create the :class:`PendingConfirmation` after a successful send."""
        in_progress = [
            str(row.get("id", ""))
            for row in facts.rows
            if str(row.get("owner", "")) == candidate.actor
            and str(row.get("status", "")) == "in_progress"
        ]
        self.pending = PendingConfirmation(
            receipt_id=receipt_id,
            actor=candidate.actor,
            hwnd=candidate.hwnd,
            wake_type=candidate.wake_type,
            target_task_ids=list(candidate.target_task_ids),
            baseline_in_progress=in_progress,
            baseline_open_count=facts.open_count,
            sent_at=self._clock(),
            timeout_sec=self.confirm_timeout_sec,
        )
        return self.pending

    def check_confirmation(
        self,
        facts: LedgerFacts,
        *,
        window_states: Optional[Dict[str, WindowState]] = None,
    ) -> ConfirmationCheck:
        """Check whether the pending wake has taken effect or timed out (8.4).

        ``window_states`` maps actor -> current :class:`WindowState` so the
        scheduler can detect "window left idle".  Returns a
        :class:`ConfirmationCheck`; the app acts on ``status``:

        * ``"effective"`` -> clear pending, mark receipt confirmed.
        * ``"timeout"``    -> clear pending, write hold, set ask_user.
        * ``"pending"``    -> keep waiting, skip new sends this cycle.
        * ``"none"``       -> no pending confirmation.
        """
        if self.pending is None:
            return ConfirmationCheck("none")
        pending = self.pending
        window_states = window_states or {}
        now = self._clock()
        elapsed = now - pending.sent_at

        # -- timeout --
        # 不在此处清 pending：app 收到 "timeout" 后调 on_confirmation_timeout(facts)
        # 写 hold 并消费 pending；若这里先清，hold 永远落不了盘。
        if elapsed >= pending.timeout_sec:
            return ConfirmationCheck("timeout", "确认超时（{:.0f}s），未检测到生效".format(elapsed))

        # -- effective checks per wake type (design.md 8.4 table) --
        actor = pending.actor
        current_window = window_states.get(actor, WindowState.UNKNOWN)
        window_left_idle = current_window not in (WindowState.IDLE, WindowState.UNKNOWN)

        in_progress_now = [
            str(row.get("id", ""))
            for row in facts.rows
            if str(row.get("owner", "")) == actor
            and str(row.get("status", "")) == "in_progress"
        ]
        baseline = set(pending.baseline_in_progress)
        new_ids = [t for t in in_progress_now if t not in baseline]

        wake_type = pending.wake_type

        if wake_type == WakeType.CLAIM.value:
            # Must see new in_progress task IDs; window busy alone is not enough.
            if new_ids:
                self.pending = None
                return ConfirmationCheck("effective", "账本新增 in_progress：{}".format(", ".join(new_ids)))

        elif wake_type in (WakeType.RESUME.value, WakeType.RECLAIM.value):
            # Original in_progress tasks show new activity, or window left idle,
            # or the member moved to a wait record.
            if window_left_idle:
                self.pending = None
                return ConfirmationCheck("effective", "窗口离开 idle（{}）".format(current_window.value))
            changed = self._tasks_changed(facts, baseline, in_progress_now)
            if changed:
                self.pending = None
                return ConfirmationCheck("effective", "原有 in_progress 任务状态变化：{}".format(changed))
            watch = facts.watches.get(actor)
            if watch:
                classified = classify_watch_ready(watch)
                wait = classified.get("wait")
                if wait:
                    self.pending = None
                    return ConfirmationCheck("effective", "续做后改去 wait")

        elif wake_type in (WakeType.MERGE.value, WakeType.REVIEW.value):
            # --next action changed from merge to review, task left in_review,
            # or window left idle.
            if window_left_idle:
                self.pending = None
                return ConfirmationCheck("effective", "窗口离开 idle（{}）".format(current_window.value))
            for tid in pending.target_task_ids:
                row_status = self._task_status(facts, tid)
                if row_status and row_status != "in_review":
                    self.pending = None
                    return ConfirmationCheck("effective", "任务 {} 离开 in_review（{}）".format(tid, row_status))
            # Check if --next now shows review instead of merge.
            for tid in pending.target_task_ids:
                next_action = self._next_action(facts, tid)
                if wake_type == WakeType.MERGE.value and next_action == "review":
                    self.pending = None
                    return ConfirmationCheck("effective", "--next 从 merge 变为 review")

        elif wake_type == WakeType.ARCHITECT_BATCH.value:
            # open_count grew, or window left idle.
            if facts.open_count > pending.baseline_open_count:
                self.pending = None
                return ConfirmationCheck(
                    "effective",
                    "open_count {} > baseline {}".format(facts.open_count, pending.baseline_open_count),
                )
            if window_left_idle:
                self.pending = None
                return ConfirmationCheck("effective", "窗口离开 idle（{}）".format(current_window.value))

        # -- still pending --
        return ConfirmationCheck(
            "pending",
            "确认中（{:.0f}/{:.0f}s）".format(elapsed, pending.timeout_sec),
        )

    def on_confirmation_timeout(self, facts: LedgerFacts) -> Optional[HoldRecord]:
        """Write the hold for a timed-out wake (design.md 8.4, RT-202).

        Returns the :class:`HoldRecord` that was written (for persistence),
        or ``None`` if there was nothing to hold.
        """
        if self.pending is None:
            return None
        pending = self.pending
        if pending.target_task_ids:
            key = pending.target_task_ids[0]
            status = self._task_status(facts, key) or ""
        else:
            key = ARCHITECT_BATCH_HOLD_KEY
            status = ""
        record = HoldRecord(
            actor=pending.actor,
            action=pending.wake_type,
            reason="叫醒超时，未检测到生效",
            ledger_status_at_hold=status,
            created_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            task_id=key if key != ARCHITECT_BATCH_HOLD_KEY else "",
        )
        self.holds[key] = record.to_dict()
        self.pending = None  # 消费待确认（app 收到 timeout 调本方法后 pending 已清）
        return record

    # -- snapshot assembly --------------------------------------------------

    def build_snapshot(
        self,
        *,
        project_id: str,
        repo_path: str,
        taken_at: str,
        facts: LedgerFacts,
        members: List[MemberSnapshot],
        ask_user: List[AskUserItem],
        auto_send_enabled: bool = False,
        paused: bool = False,
        window_observation_ready: bool = False,
        explanation: str = "",
        explanation_source: str = "",
    ) -> GlobalSnapshot:
        """Assemble the immutable :class:`GlobalSnapshot` for one cycle."""
        return GlobalSnapshot(
            project_id=project_id,
            repo_path=repo_path,
            taken_at=taken_at,
            initialized=facts.initialized,
            ledger=facts,
            members=members,
            ask_user=ask_user,
            holds=dict(self.holds),
            explanation=explanation,
            explanation_source=explanation_source,
            auto_send_enabled=auto_send_enabled,
            paused=paused,
            window_observation_ready=window_observation_ready,
            ledger_error=facts.error,
        )

    def snapshot_changed(self, snapshot: GlobalSnapshot) -> bool:
        """True when the snapshot's content hash differs from last cycle."""
        h = snapshot.content_hash()
        changed = h != self._last_snapshot_hash
        self._last_snapshot_hash = h
        return changed

    # -- internal helpers ---------------------------------------------------

    # The app sets these before calling select_wake / global_gate.
    _auto_send_enabled: bool = False
    _idle_seconds: Optional[float] = None

    def set_gate_inputs(self, *, auto_send_enabled: bool, idle_seconds: Optional[float]) -> None:
        """Feed the global gate inputs (auto_send permission + keyboard idle)."""
        self._auto_send_enabled = bool(auto_send_enabled)
        self._idle_seconds = idle_seconds

    @staticmethod
    def _invert_roles(roles: Dict[str, Any]) -> Dict[str, List[str]]:
        """Flip ``{role: {names: [...]}}`` into ``{actor: [role, ...]}``."""
        out: Dict[str, List[str]] = {}
        if not isinstance(roles, dict):
            return out
        for role_name, info in roles.items():
            if not isinstance(info, dict):
                continue
            for name in info.get("names") or []:
                out.setdefault(str(name), []).append(str(role_name))
        return out

    @staticmethod
    def _find_orchestrator(
        facts: LedgerFacts, roles_by_actor: Dict[str, List[str]]
    ) -> str:
        """Return the orchestrator's actor name, or ``""``."""
        for actor, roles in roles_by_actor.items():
            if ORCHESTRATOR_ROLE in roles:
                return actor
        return ""

    @staticmethod
    def _in_progress_by_actor(facts: LedgerFacts) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {}
        for row in facts.rows:
            if str(row.get("status", "")) != "in_progress":
                continue
            owner = str(row.get("owner", ""))
            tid = str(row.get("id", ""))
            if owner and tid:
                out.setdefault(owner, []).append(tid)
        return out

    @staticmethod
    def _classify_member_watch(member: MemberSnapshot) -> Optional[Dict[str, Any]]:
        if member.watch is None:
            return None
        return classify_watch_ready(member.watch)

    @staticmethod
    def _ready_task_ids(
        member: MemberSnapshot, classified: Optional[Dict[str, Any]]
    ) -> List[str]:
        """Extract task IDs from the watch ready list for work actions."""
        if member.watch is None:
            return []
        ready = member.watch.get("ready") or []
        ids: List[str] = []
        for item in ready:
            if not isinstance(item, dict):
                continue
            action = str(item.get("action", ""))
            if action in _WORK_ACTIONS:
                tid = str(item.get("task_id", ""))
                if tid:
                    ids.append(tid)
        return ids

    @staticmethod
    def _review_next_hit(
        member: MemberSnapshot,
        facts: LedgerFacts,
        next_by_task: Dict[str, Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """Find a --next item that names this member for merge/review.

        Returns the next item dict, or ``None``.  Skips items where the
        member is the task owner (design.md 7.3 wake_review condition).
        """
        for item in facts.next_items:
            actor = str(item.get("actor", ""))
            action = str(item.get("action", ""))
            if actor != member.actor:
                continue
            if action not in _REVIEW_ACTIONS:
                continue
            tid = str(item.get("task_id", ""))
            # The member must not be the owner of the task.
            if Scheduler._is_owner(facts, tid, member.actor):
                continue
            return item
        return None

    @staticmethod
    def _is_owner(facts: LedgerFacts, task_id: str, actor: str) -> bool:
        for row in facts.rows:
            if str(row.get("id", "")) == task_id:
                return str(row.get("owner", "")) == actor
        return False

    @staticmethod
    def _task_status(facts: LedgerFacts, task_id: str) -> str:
        for row in facts.rows:
            if str(row.get("id", "")) == task_id:
                return str(row.get("status", ""))
        return ""

    @staticmethod
    def _next_action(facts: LedgerFacts, task_id: str) -> str:
        for item in facts.next_items:
            if str(item.get("task_id", "")) == task_id:
                return str(item.get("action", ""))
        return ""

    @staticmethod
    def _tasks_changed(
        facts: LedgerFacts,
        baseline: set,
        current_in_progress: List[str],
    ) -> str:
        """Describe how baseline in_progress tasks changed (for resume check).

        Returns a human-readable description, or ``""`` if nothing changed.
        """
        current_set = set(current_in_progress)
        # Tasks that left in_progress (done, rejected, or moved elsewhere).
        left = [t for t in baseline if t not in current_set]
        if left:
            return "离开 in_progress：{}".format(", ".join(sorted(left)))
        return ""