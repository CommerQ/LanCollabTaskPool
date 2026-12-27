"""Snapshot data contracts (RT-001, design.md sections 5.3 / 7 / 8.4).

Immutable-ish dataclasses shared by the scheduler, observer, store and UI.
Everything persisted to ``last-snapshot.json`` goes through :func:`to_json_obj`
so visual fields and observation sources are kept but never screenshot pixels,
clipboard text or API keys.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, fields
from enum import Enum
from typing import Any, Dict, List, Optional

# --------------------------------------------------------------------------
# Enums (design.md 7.1 / 7.3 / 8.4)
# --------------------------------------------------------------------------


class WindowState(str, Enum):
    """Window-side fact for one member (design.md 7.1)."""

    UNSUPPORTED = "unsupported"      # PM or custom member without a client type
    ABSENT = "absent"                # process gone / no valid bound window
    UNBOUND = "unbound"              # client assigned, window not confirmed yet
    WRONG_PROJECT = "wrong_project"  # window bound but session belongs elsewhere
    CONFLICT = "conflict"            # multiple same-project candidate windows
    USER_ACTIVE = "user_active"      # keyboard/mouse input within 15s
    BUSY = "busy"                    # vision sees generating / stop button
    AWAITING_USER = "awaiting_user"  # vision sees an approval bar
    IDLE = "idle"                    # the only state eligible for injection
    UNKNOWN = "unknown"              # minimized / unreadable / low confidence


class ScheduleState(str, Enum):
    """Aligned scheduling decision for one member (design.md 7.3)."""

    OBSERVE = "observe"
    WAKE_WORK = "wake_work"
    WAKE_REVIEW = "wake_review"
    WAKE_ARCHITECT = "wake_architect"
    HOLD = "hold"
    ASK_USER = "ask_user"


class WakeType(str, Enum):
    """What a wake prompt asks the member to do (design.md 8.4)."""

    CLAIM = "claim"
    RESUME = "resume"
    RECLAIM = "reclaim"
    MERGE = "merge"
    REVIEW = "review"
    ARCHITECT_BATCH = "architect_batch"


class ClientType(str, Enum):
    """Supported desktop clients (design.md 6.1)."""

    NONE = "none"
    CURSOR = "cursor"
    CODEBUDDY = "codebuddy"
    WORKBUDDY = "workbuddy"
    WORKBUDDY_AI = "workbuddy_ai"
    OPENCODE = "opencode"
    CODEX = "codex"
    VSCODE_AGENT = "vscode_agent"


# --------------------------------------------------------------------------
# Helper: timestamp-ignoring canonical hash
# --------------------------------------------------------------------------

#: Field names whose values are wall-clock timestamps and must not change
#: :meth:`Snapshot.content_hash` (design.md RT-001 acceptance 1).
_TIMESTAMP_FIELDS = frozenset(
    {
        "created_at",
        "confirmed_at",
        "sent_at",
        "generated_at",
        "last_opened_at",
        "taken_at",
        "observed_at",
        "resolved_at",
        "updated_at",
    }
)


def strip_timestamps(obj: Any) -> Any:
    """Recursively drop timestamp-valued keys so hashes stay stable."""
    if isinstance(obj, dict):
        return {
            key: strip_timestamps(value)
            for key, value in obj.items()
            if key not in _TIMESTAMP_FIELDS
        }
    if isinstance(obj, (list, tuple)):
        return [strip_timestamps(item) for item in obj]
    return obj


def canonical_json(obj: Any) -> str:
    return json.dumps(
        strip_timestamps(obj), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


# --------------------------------------------------------------------------
# Bindings (design.md 5.3, 6.4)
# --------------------------------------------------------------------------


@dataclass
class InputFocus:
    """Calibrated composer position, stored as window-relative fractions."""

    mode: str = "relative_click"
    offset_x_ratio: float = 0.0
    offset_y_from_bottom: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "offset_x_ratio": self.offset_x_ratio,
            "offset_y_from_bottom": self.offset_y_from_bottom,
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "InputFocus":
        data = data or {}
        return cls(
            mode=str(data.get("mode", "relative_click")),
            offset_x_ratio=float(data.get("offset_x_ratio", 0.0)),
            offset_y_from_bottom=float(data.get("offset_y_from_bottom", 0.0)),
        )


@dataclass
class ParticipantBinding:
    """One member's confirmed window binding (design.md 5.3 / 6.4).

    ``HWND`` is deliberately absent: it only lives in the current cycle's
    memory and is never written to ``bindings.json``. ``idle_signature`` stays
    ``None`` in phase 1 (design.md 6.4 rule 6).
    """

    client_type: str = ClientType.NONE.value
    process_name: str = ""
    confirmed_project_path: str = ""
    title_hint: str = ""
    session_hint: str = ""
    input_focus: InputFocus = field(default_factory=InputFocus)
    idle_signature: Optional[str] = None
    submit_shortcut: str = "enter"  # "enter" | "ctrl+enter"
    confirmed_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "client_type": self.client_type,
            "process_name": self.process_name,
            "confirmed_project_path": self.confirmed_project_path,
            "title_hint": self.title_hint,
            "session_hint": self.session_hint,
            "input_focus": self.input_focus.to_dict(),
            "idle_signature": self.idle_signature,
            "submit_shortcut": self.submit_shortcut,
            "confirmed_at": self.confirmed_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ParticipantBinding":
        return cls(
            client_type=str(data.get("client_type", ClientType.NONE.value)),
            process_name=str(data.get("process_name", "")),
            confirmed_project_path=str(data.get("confirmed_project_path", "")),
            title_hint=str(data.get("title_hint", "")),
            session_hint=str(data.get("session_hint", "")),
            input_focus=InputFocus.from_dict(data.get("input_focus")),
            idle_signature=data.get("idle_signature"),
            submit_shortcut=str(data.get("submit_shortcut", "enter")),
            confirmed_at=str(data.get("confirmed_at", "")),
        )


# --------------------------------------------------------------------------
# Vision reading (design.md 8.2.1)
# --------------------------------------------------------------------------


@dataclass
class VisionReading:
    """Fixed JSON contract returned by the vision model (design.md 8.2.1)."""

    current_folder: str = ""
    session_title: str = ""
    generating: bool = False
    awaiting_user: bool = False
    blocked_reason: str = ""
    composer_visible: bool = False
    evidence: str = ""
    confidence: float = 0.0
    #: Where this reading came from: "vision" | "cached" | "manual-unknown" ...
    source: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "current_folder": self.current_folder,
            "session_title": self.session_title,
            "generating": bool(self.generating),
            "awaiting_user": bool(self.awaiting_user),
            "blocked_reason": self.blocked_reason,
            "composer_visible": bool(self.composer_visible),
            "evidence": self.evidence,
            "confidence": float(self.confidence),
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "VisionReading":
        data = data or {}
        return cls(
            current_folder=str(data.get("current_folder", "")),
            session_title=str(data.get("session_title", "")),
            generating=bool(data.get("generating", False)),
            awaiting_user=bool(data.get("awaiting_user", False)),
            blocked_reason=str(data.get("blocked_reason", "")),
            composer_visible=bool(data.get("composer_visible", False)),
            evidence=str(data.get("evidence", "")),
            confidence=float(data.get("confidence", 0.0)),
            source=str(data.get("source", "")),
        )


#: Confidence floor for accepting a vision reading (design.md 8.2.1 rule 4).
VISION_CONFIDENCE_FLOOR = 0.80


def validate_vision_payload(payload: Any) -> Optional[VisionReading]:
    """Validate a model JSON payload against the fixed field contract.

    Returns ``None`` when the payload is unusable: wrong types, confidence out
    of ``[0, 1]``, ``confidence < 0.80`` or empty ``evidence`` (design.md
    8.2.1 rules 3-4 — low confidence or no on-screen evidence means unknown).
    """
    if not isinstance(payload, dict):
        return None
    bool_fields = ("generating", "awaiting_user", "composer_visible")
    for name in bool_fields:
        value = payload.get(name)
        if not isinstance(value, bool):
            return None
    try:
        confidence = float(payload.get("confidence"))
    except (TypeError, ValueError):
        return None
    if not 0.0 <= confidence <= 1.0:
        return None
    evidence = str(payload.get("evidence") or "").strip()
    if confidence < VISION_CONFIDENCE_FLOOR or not evidence:
        return None
    return VisionReading(
        current_folder=str(payload.get("current_folder") or ""),
        session_title=str(payload.get("session_title") or ""),
        generating=payload["generating"],
        awaiting_user=payload["awaiting_user"],
        blocked_reason=str(payload.get("blocked_reason") or ""),
        composer_visible=payload["composer_visible"],
        evidence=evidence,
        confidence=confidence,
        source=str(payload.get("source") or "vision"),
    )


# --------------------------------------------------------------------------
# Member snapshot (design.md 7)
# --------------------------------------------------------------------------


@dataclass
class MemberSnapshot:
    """One member's dual facts: window state + ledger watch + capabilities."""

    actor: str
    roles: List[str] = field(default_factory=list)
    client_type: str = ClientType.NONE.value
    observable: bool = False
    bindable: bool = False
    bindable_reason: str = ""
    window_state: WindowState = WindowState.UNSUPPORTED
    window_reason: str = ""
    hwnd: Optional[int] = None  # current cycle only, never persisted
    vision: Optional[VisionReading] = None
    watch: Optional[Dict[str, Any]] = None  # raw `status --actor --watch` payload
    schedule_state: ScheduleState = ScheduleState.OBSERVE
    schedule_reason: str = ""
    ready_actions: List[str] = field(default_factory=list)
    ready_count: int = 0
    wait: Optional[Dict[str, Any]] = None
    allowed: List[str] = field(default_factory=list)
    in_progress_task_ids: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "actor": self.actor,
            "roles": list(self.roles),
            "client_type": self.client_type,
            "observable": self.observable,
            "bindable": self.bindable,
            "bindable_reason": self.bindable_reason,
            "window_state": self.window_state.value,
            "window_reason": self.window_reason,
            # hwnd intentionally excluded (design.md 6.2 rule 7)
            "vision": self.vision.to_dict() if self.vision else None,
            "watch": self.watch,
            "schedule_state": self.schedule_state.value,
            "schedule_reason": self.schedule_reason,
            "ready_actions": list(self.ready_actions),
            "ready_count": self.ready_count,
            "wait": self.wait,
            "allowed": list(self.allowed),
            "in_progress_task_ids": list(self.in_progress_task_ids),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MemberSnapshot":
        return cls(
            actor=str(data.get("actor", "")),
            roles=[str(r) for r in data.get("roles", [])],
            client_type=str(data.get("client_type", ClientType.NONE.value)),
            observable=bool(data.get("observable", False)),
            bindable=bool(data.get("bindable", False)),
            bindable_reason=str(data.get("bindable_reason", "")),
            window_state=WindowState(str(data.get("window_state", WindowState.UNSUPPORTED.value))),
            window_reason=str(data.get("window_reason", "")),
            vision=VisionReading.from_dict(data.get("vision")),
            watch=data.get("watch"),
            schedule_state=ScheduleState(str(data.get("schedule_state", ScheduleState.OBSERVE.value))),
            schedule_reason=str(data.get("schedule_reason", "")),
            ready_actions=[str(a) for a in data.get("ready_actions", [])],
            ready_count=int(data.get("ready_count", 0)),
            wait=data.get("wait"),
            allowed=[str(a) for a in data.get("allowed", [])],
            in_progress_task_ids=[str(t) for t in data.get("in_progress_task_ids", [])],
        )


# --------------------------------------------------------------------------
# Ask-user items and holds (design.md 7.3, 5.3)
# --------------------------------------------------------------------------


@dataclass
class AskUserItem:
    """One item on the "waiting for the user" list (design.md 7.3)."""

    kind: str  # e.g. "window_conflict", "fix_notes", "wake_timeout", ...
    text: str
    actor: str = ""
    task_id: str = ""
    hold_key: str = ""  # holds.json key this item can release ("已处理，允许再试")
    created_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "text": self.text,
            "actor": self.actor,
            "task_id": self.task_id,
            "hold_key": self.hold_key,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AskUserItem":
        return cls(
            kind=str(data.get("kind", "")),
            text=str(data.get("text", "")),
            actor=str(data.get("actor", "")),
            task_id=str(data.get("task_id", "")),
            hold_key=str(data.get("hold_key", "")),
            created_at=str(data.get("created_at", "")),
        )


#: Fixed holds key used when an orchestrator batch wake times out and there is
#: no task id to hang the hold on (design.md 8.4).
ARCHITECT_BATCH_HOLD_KEY = "architect-batch"


@dataclass
class HoldRecord:
    """One entry of ``holds.json`` (design.md 5.3)."""

    actor: str = ""
    action: str = ""
    reason: str = ""
    ledger_status_at_hold: str = ""
    created_at: str = ""
    task_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "actor": self.actor,
            "action": self.action,
            "reason": self.reason,
            "ledger_status_at_hold": self.ledger_status_at_hold,
            "created_at": self.created_at,
            "task_id": self.task_id,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HoldRecord":
        return cls(
            actor=str(data.get("actor", "")),
            action=str(data.get("action", "")),
            reason=str(data.get("reason", "")),
            ledger_status_at_hold=str(data.get("ledger_status_at_hold", "")),
            created_at=str(data.get("created_at", "")),
            task_id=str(data.get("task_id", "")),
        )


# --------------------------------------------------------------------------
# Pending wake confirmation (design.md 8.4)
# --------------------------------------------------------------------------


@dataclass
class PendingConfirmation:
    """Non-blocking 180s wake confirmation tracked across cycles.

    ``sent_at`` uses ``time.monotonic()``; ``baseline_in_progress`` records the
    member's in-progress task ids at send time so a *new* claim can be proven
    by the ledger alone (window going busy is not enough).
    """

    receipt_id: str
    actor: str
    hwnd: int
    wake_type: str  # WakeType value
    target_task_ids: List[str] = field(default_factory=list)
    baseline_in_progress: List[str] = field(default_factory=list)
    baseline_open_count: int = 0
    sent_at: float = 0.0
    timeout_sec: float = 180.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "actor": self.actor,
            "hwnd": self.hwnd,
            "wake_type": self.wake_type,
            "target_task_ids": list(self.target_task_ids),
            "baseline_in_progress": list(self.baseline_in_progress),
            "baseline_open_count": self.baseline_open_count,
            "sent_at": self.sent_at,
            "timeout_sec": self.timeout_sec,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PendingConfirmation":
        return cls(
            receipt_id=str(data.get("receipt_id", "")),
            actor=str(data.get("actor", "")),
            hwnd=int(data.get("hwnd", 0)),
            wake_type=str(data.get("wake_type", WakeType.CLAIM.value)),
            target_task_ids=[str(t) for t in data.get("target_task_ids", [])],
            baseline_in_progress=[str(t) for t in data.get("baseline_in_progress", [])],
            baseline_open_count=int(data.get("baseline_open_count", 0)),
            sent_at=float(data.get("sent_at", 0.0)),
            timeout_sec=float(data.get("timeout_sec", 180.0)),
        )


# --------------------------------------------------------------------------
# Injection receipt (design.md 8.3 rule 5, receipts.jsonl)
# --------------------------------------------------------------------------


@dataclass
class InjectionReceipt:
    """One line appended to ``receipts.jsonl`` per foreground injection."""

    receipt_id: str = ""
    actor: str = ""
    wake_type: str = ""
    target_task_ids: List[str] = field(default_factory=list)
    hwnd: int = 0
    template: str = ""
    sent_at: str = ""
    outcome: str = ""  # "sent" | "aborted-focus" | "aborted-mouse" | "failed"
    detail: str = ""
    confirmation: str = ""  # filled later: "effective" | "timeout" | ""

    def to_dict(self) -> Dict[str, Any]:
        data = {
            "receipt_id": self.receipt_id,
            "actor": self.actor,
            "wake_type": self.wake_type,
            "target_task_ids": list(self.target_task_ids),
            "hwnd": self.hwnd,
            "template": self.template,
            "sent_at": self.sent_at,
            "outcome": self.outcome,
            "detail": self.detail,
        }
        if self.confirmation:
            data["confirmation"] = self.confirmation
        return data


# --------------------------------------------------------------------------
# Global snapshot (design.md 9 step 8, RT-001)
# --------------------------------------------------------------------------


@dataclass
class LedgerFacts:
    """Read-only ledger slice consumed by one scheduling cycle."""

    project: str = ""
    participants: List[str] = field(default_factory=list)
    roles: Dict[str, Any] = field(default_factory=dict)
    pools: Dict[str, Any] = field(default_factory=dict)
    merge_owner: List[str] = field(default_factory=list)
    summary: Dict[str, Any] = field(default_factory=dict)
    next_items: List[Dict[str, Any]] = field(default_factory=list)
    skipped_items: List[Dict[str, Any]] = field(default_factory=list)
    next_count: int = 0
    skipped_count: int = 0
    human_text: str = ""
    #: ``status --actor <member> --watch`` payloads keyed by registered name.
    watches: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    #: Open task rows from ``list --limit 100`` (paged via ``next_offset``).
    rows: List[Dict[str, Any]] = field(default_factory=list)
    #: Expired-lease hints for in-progress tasks (UI-only, design.md 7.2).
    lease_hints: List[Dict[str, Any]] = field(default_factory=list)
    #: True when `--next` was truncated or the ledger changed between locks
    #: (design.md 4.2): this cycle must refresh the UI only, never inject.
    send_blocked: bool = False
    send_block_reason: str = ""
    initialized: bool = False
    error: str = ""

    @property
    def open_count(self) -> int:
        return int(self.summary.get("open_count", 0) or 0)

    @property
    def open_by_status(self) -> Dict[str, int]:
        return dict(self.summary.get("open_by_status", {}) or {})


@dataclass
class GlobalSnapshot:
    """Immutable read-only snapshot of one scheduling cycle (design.md 9)."""

    project_id: str = ""
    repo_path: str = ""
    taken_at: str = ""
    initialized: bool = False
    ledger: LedgerFacts = field(default_factory=LedgerFacts)
    members: List[MemberSnapshot] = field(default_factory=list)
    ask_user: List[AskUserItem] = field(default_factory=list)
    holds: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    explanation: str = ""
    explanation_source: str = ""  # "fact-summary" | "model" | "fallback"
    auto_send_enabled: bool = False
    paused: bool = False
    window_observation_ready: bool = False
    ledger_error: str = ""

    def member(self, actor: str) -> Optional[MemberSnapshot]:
        for item in self.members:
            if item.actor == actor:
                return item
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "project_id": self.project_id,
            "repo_path": self.repo_path,
            "taken_at": self.taken_at,
            "initialized": self.initialized,
            "ledger": {
                "project": self.ledger.project,
                "participants": list(self.ledger.participants),
                "roles": self.ledger.roles,
                "pools": self.ledger.pools,
                "merge_owner": list(self.ledger.merge_owner),
                "summary": self.ledger.summary,
                "next_items": self.ledger.next_items,
                "skipped_items": self.ledger.skipped_items,
                "next_count": self.ledger.next_count,
                "skipped_count": self.ledger.skipped_count,
                "human_text": self.ledger.human_text,
                "watches": self.ledger.watches,
                "rows": self.ledger.rows,
                "lease_hints": self.ledger.lease_hints,
                "send_blocked": self.ledger.send_blocked,
                "send_block_reason": self.ledger.send_block_reason,
                "initialized": self.ledger.initialized,
                "error": self.ledger.error,
            },
            "members": [m.to_dict() for m in self.members],
            "ask_user": [a.to_dict() for a in self.ask_user],
            "holds": self.holds,
            "explanation": self.explanation,
            "explanation_source": self.explanation_source,
            "auto_send_enabled": self.auto_send_enabled,
            "paused": self.paused,
            "window_observation_ready": self.window_observation_ready,
            "ledger_error": self.ledger_error,
        }

    def content_hash(self) -> str:
        """SHA-256 over the snapshot's substantive content.

        Timestamps are stripped first (design.md RT-001): a cycle whose only
        change is ``taken_at`` hashes identically, while any member state,
        task list, ask-user item, vision field or observation source change
        flips the hash.
        """
        return hashlib.sha256(canonical_json(self.to_dict()).encode("utf-8")).hexdigest()
