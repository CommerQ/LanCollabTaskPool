"""Observation tools and the permission gateway (RT-105, design.md 3.3.3 /
8.2.2 / 8.2.3).

The vision model may only call tools that are open for the current project,
only while the observation is ``unknown`` because the current screen is not
enough, and every call must state what is missing. The gateway enforces all
of that here; the actual Win32 actions are injected callables so the rules
are unit-testable without a real IDE.

Never provided at all: ``click`` / ``type`` / ``send`` / ``run_pool_write``
(design.md 3.3.5). ``auto_send``, ``wake_architect_batch``, ``send_codex``
and ``send_vscode_agent`` are scheduler switches, not model tools.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from .windows import INPUT_IDLE_AVOID_SEC

#: tool name -> permission key (None = always available with observation).
TOOL_PERMISSIONS: Dict[str, Optional[str]] = {
    "capture_window": "observe_capture",
    "crop_region": "observe_capture",
    "read_vision": "vision_assist",
    "scroll_pane": "observe_scroll",
    "expand_folded": "observe_expand",
    "restore_view": None,          # mandatory at round end (8.2.2 rule 5)
    "switch_session": "switch_session",
    "restore_window": "restore_window",
    "move_onscreen": "move_onscreen",
    "click_retry": "click_retry",
    "click_approve": "click_approve",
    "scroll_file_tree": "scroll_file_tree",
    "read_ledger_snapshot": None,  # runtime pre-reads; model sees snapshot only
}

#: Tools that must never be offered or executed (design.md 3.3.5).
NEVER_PROVIDED = frozenset({"click", "type", "send", "run_pool_write"})

#: Scheduler switches — not model tools (design.md 3.3.3 note).
SCHEDULER_SWITCHES = frozenset(
    {"auto_send", "wake_architect_batch", "send_codex", "send_vscode_agent"}
)

#: Fixed scroll amount for ``scroll_pane`` (design.md 8.2.2 rule 3 / 16).
SCROLL_NOTCHES = 3

#: Maximum scroll+expand actions per window per observation round (16).
MAX_RECHECK_ACTIONS = 3

#: Minimum seconds between two ``click_retry`` clicks on one window (8.2.3).
CLICK_RETRY_INTERVAL_SEC = 30.0

#: Tools the model may call while the screen is not enough (8.2.2 table).
RECHECK_TOOLS = frozenset({"scroll_pane", "expand_folded"})


@dataclass
class ToolResult:
    ok: bool
    tool: str
    detail: str = ""
    #: Set when the action changed the screen and a re-read is required.
    requires_reread: bool = False
    #: Set when the action succeeded and the scheduler must start a wake
    #: confirmation (click_retry -> design.md 8.4).
    triggers_confirmation: bool = False
    #: Set when restore_view failed (UI hint: 观察后侧栏位置可能已变化).
    restore_failed: bool = False


@dataclass
class ObservationRound:
    """Per-window state for one observation round (8.2.2 rules 3-5)."""

    actor: str
    hwnd: int
    actions_used: int = 0
    last_click_retry_at: float = 0.0
    restored: bool = False
    restore_failed: bool = False
    calls: List[Dict[str, Any]] = field(default_factory=list)
    #: Why the current screen is not enough — set by the vision layer.
    visibility_gap: str = ""

    @property
    def recheck_budget_left(self) -> int:
        return max(0, MAX_RECHECK_ACTIONS - self.actions_used)


class ToolGateway:
    """Executes model-requested observation tools under the project gateway."""

    def __init__(
        self,
        permissions: Dict[str, bool],
        *,
        actions: Optional[Dict[str, Callable[..., Any]]] = None,
        clock: Callable[[], float] = time.monotonic,
        record_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.permissions = dict(permissions)
        # actions maps tool name -> callable(**args) -> bool/str result.
        self.actions: Dict[str, Callable[..., Any]] = dict(actions or {})
        self._clock = clock
        self._record_sink = record_sink

    # -- what the model may see ---------------------------------------------
    def open_tool_names(self, *, observation_unknown: bool, visibility_gap: str) -> List[str]:
        """Tools offered to the model for this round (design.md 8.2.2 rule 1).

        Recheck tools (scroll/expand) are only offered while the observation
        is ``unknown`` *because the screen is not enough*; once the content is
        clear they are withdrawn ("已经看清就不再滚").
        """
        offered: List[str] = []
        for name, permission in TOOL_PERMISSIONS.items():
            if name in NEVER_PROVIDED:
                continue
            if permission and not self.permissions.get(permission, False):
                continue
            if name in RECHECK_TOOLS:
                if not observation_unknown or not str(visibility_gap or "").strip():
                    continue
            offered.append(name)
        return offered

    def tool_schemas(self, *, observation_unknown: bool, visibility_gap: str) -> List[Dict[str, Any]]:
        schemas: List[Dict[str, Any]] = []
        for name in self.open_tool_names(
            observation_unknown=observation_unknown, visibility_gap=visibility_gap
        ):
            schemas.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": _TOOL_DESCRIPTIONS.get(name, name),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "reason": {
                                    "type": "string",
                                    "description": "当前屏缺什么（必填）",
                                },
                                "target": {"type": "string"},
                            },
                            "required": ["reason"],
                        },
                    },
                }
            )
        return schemas

    # -- execution ------------------------------------------------------------
    def execute(
        self,
        tool_name: str,
        round_state: ObservationRound,
        args: Optional[Dict[str, Any]] = None,
        *,
        idle_seconds: Optional[float] = None,
        user_on_window: bool = False,
    ) -> ToolResult:
        """Run one model-requested tool through every locked rule.

        Rejections are recorded like executions so the observation record shows
        what the model asked for and why it was refused (8.2.2 rule 7).
        """
        args = dict(args or {})
        reason = str(args.get("reason") or "").strip()

        if tool_name in NEVER_PROVIDED or tool_name in SCHEDULER_SWITCHES:
            return self._record(round_state, tool_name, reason, False, "该工具不提供")
        if tool_name not in TOOL_PERMISSIONS:
            return self._record(round_state, tool_name, reason, False, "未知工具")
        # Every call must state what the current screen is missing (8.2.2 rule 7).
        if not reason:
            return self._record(round_state, tool_name, reason, False, "缺少原因说明，拒绝执行")

        permission = TOOL_PERMISSIONS[tool_name]
        if permission and not self.permissions.get(permission, False):
            return self._record(
                round_state, tool_name, reason, False,
                "权限 {} 未打开，拒绝执行".format(permission),
            )

        if tool_name in RECHECK_TOOLS:
            refusal = self._recheck_refusal(round_state, idle_seconds, user_on_window)
            if refusal:
                return self._record(round_state, tool_name, reason, False, refusal)

        if tool_name == "click_retry":
            refusal = self._click_retry_refusal(round_state)
            if refusal:
                return self._record(round_state, tool_name, reason, False, refusal)

        if tool_name == "restore_view":
            return self._run_restore(round_state, args)

        action = self.actions.get(tool_name)
        if action is None:
            # No executor wired (e.g. capture/read handled by the observer):
            # the gateway still validates and records the call.
            return self._record(
                round_state, tool_name, reason, True, "已受理（由观察层执行）", requires_reread=True
            )
        try:
            outcome = action(**{k: v for k, v in args.items() if k != "reason"})
        except Exception as exc:  # pragma: no cover - defensive
            return self._record(round_state, tool_name, reason, False, "动作执行失败: {}".format(exc))
        if outcome is False:
            return self._record(round_state, tool_name, reason, False, "动作执行失败")

        if tool_name in RECHECK_TOOLS:
            round_state.actions_used += 1
        if tool_name == "click_retry":
            round_state.last_click_retry_at = self._clock()
            return self._record(
                round_state, tool_name, reason, True, "已点击重试，进入 180s 确认",
                requires_reread=True, triggers_confirmation=True,
            )
        # 8.2.2 rule 3: every action is followed by a fresh screenshot + read.
        return self._record(
            round_state, tool_name, reason, True, "动作完成，需重新截图读图", requires_reread=True
        )

    # -- rule helpers -------------------------------------------------------------
    def _recheck_refusal(
        self,
        round_state: ObservationRound,
        idle_seconds: Optional[float],
        user_on_window: bool,
    ) -> Optional[str]:
        if round_state.recheck_budget_left <= 0:
            return "本轮补看/展开已达 {} 次上限".format(MAX_RECHECK_ACTIONS)
        # 8.2.2 rule 2: user input or activity on the window -> keep unknown.
        if user_on_window:
            return "用户正在操作该窗口，不滚不展开"
        if idle_seconds is not None and idle_seconds < INPUT_IDLE_AVOID_SEC:
            return "键鼠未空闲满 {} 秒，不滚不展开".format(int(INPUT_IDLE_AVOID_SEC))
        return None

    def _click_retry_refusal(self, round_state: ObservationRound) -> Optional[str]:
        last = round_state.last_click_retry_at
        if last:
            elapsed = self._clock() - last
            if elapsed < CLICK_RETRY_INTERVAL_SEC:
                return "同一窗口两次点击至少间隔 {} 秒".format(int(CLICK_RETRY_INTERVAL_SEC))
        return None

    def _run_restore(self, round_state: ObservationRound, args: Dict[str, Any]) -> ToolResult:
        action = self.actions.get("restore_view")
        if action is None:
            round_state.restored = True
            return self._record(round_state, "restore_view", str(args.get("reason") or "round end"), True, "视图恢复完成")
        try:
            outcome = action(**{k: v for k, v in args.items() if k != "reason"})
        except Exception:
            outcome = False
        if outcome is False:
            # 8.2.2 rule 5: restore failure -> UI hint, observation continues.
            round_state.restore_failed = True
            return ToolResult(
                ok=False, tool="restore_view",
                detail="观察后侧栏位置可能已变化", restore_failed=True,
            )
        round_state.restored = True
        return self._record(round_state, "restore_view", str(args.get("reason") or "round end"), True, "视图恢复完成")

    def _record(
        self,
        round_state: ObservationRound,
        tool_name: str,
        reason: str,
        ok: bool,
        detail: str,
        requires_reread: bool = False,
        triggers_confirmation: bool = False,
    ) -> ToolResult:
        entry = {
            "tool": tool_name,
            "reason": reason,
            "ok": bool(ok),
            "detail": detail,
            "seq": len(round_state.calls),
        }
        round_state.calls.append(entry)
        if self._record_sink is not None:
            try:
                # 画面内容不写入 runtime.log；只记工具名、原因与截图引用 (8.2.2 rule 7)。
                self._record_sink({"actor": round_state.actor, "hwnd": round_state.hwnd, **entry})
            except Exception:
                pass
        return ToolResult(
            ok=ok, tool=tool_name, detail=detail,
            requires_reread=requires_reread, triggers_confirmation=triggers_confirmation,
        )


_TOOL_DESCRIPTIONS = {
    "capture_window": "重新截取当前绑定窗口的画面",
    "crop_region": "按区域重新裁剪局部图",
    "read_vision": "把局部图交给视觉模型读图",
    "scroll_pane": "只滚动左侧栏或会话区固定 {} 格，不点任何一项".format(SCROLL_NOTCHES),
    "expand_folded": "展开 +N more workspaces / 展开显示，不点具体会话",
    "restore_view": "本轮结束时恢复滚动前的视图位置",
    "switch_session": "点回本项目会话（需权限，点完必须再核对）",
    "restore_window": "还原已绑定但最小化的窗口（需权限）",
    "move_onscreen": "把出屏的已绑定窗口移回可见区（需权限）",
    "click_retry": "点击额度/失败后的重试按钮（需权限，30 秒间隔）",
    "click_approve": "点击当前审批条的批准/允许（需权限，不点合并/删除/提交）",
    "scroll_file_tree": "滚动文件树寻找路径线索（仅作旁证）",
    "read_ledger_snapshot": "读取运行时已准备好的当前账本快照（只读）",
}


def ledger_snapshot_for_model(snapshot: Any) -> Dict[str, Any]:
    """Read-only ledger slice the model may see (design.md 3.3.3).

    The runtime pre-reads the ledger; the model never touches task-pool state.
    """
    data = snapshot.to_dict() if hasattr(snapshot, "to_dict") else dict(snapshot or {})
    ledger = dict(data.get("ledger") or {})
    return {
        "project": ledger.get("project", ""),
        "open_count": (ledger.get("summary") or {}).get("open_count", 0),
        "done_count": (ledger.get("summary") or {}).get("done_count", 0),
        "next": ledger.get("next_items", [])[:20],
        "skipped": ledger.get("skipped_items", [])[:20],
        "members": [
            {
                "actor": m.get("actor"),
                "window_state": m.get("window_state"),
                "schedule_state": m.get("schedule_state"),
                "ready_actions": m.get("ready_actions"),
            }
            for m in data.get("members", [])
        ],
    }
