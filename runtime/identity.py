"""Participant identity, binding classification and project matching
(RT-101, design.md sections 6.1–6.3).

Pure rules only — no Win32 calls here. Window enumeration and the layered
state machine live in ``windows.py``; this module decides *who* a member is,
what they may be observed / injected through, and whether a window belongs to
the current project.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .snapshot import ClientType, ParticipantBinding, WindowState

#: Registered-name presets, matched case-insensitively (design.md 6.2 rule 2).
NAME_PRESETS: Dict[str, str] = {
    "cursor": ClientType.CURSOR.value,
    "codebuddy": ClientType.CODEBUDDY.value,
    "codebuddy cn": ClientType.CODEBUDDY.value,
    "workbuddy": ClientType.WORKBUDDY.value,
    "workbuddy ai": ClientType.WORKBUDDY_AI.value,
    "workbuddyai": ClientType.WORKBUDDY_AI.value,
    "opencode": ClientType.OPENCODE.value,
    "codex": ClientType.CODEX.value,
    "vs code": ClientType.VSCODE_AGENT.value,
    "vscode": ClientType.VSCODE_AGENT.value,
    "vs code agent": ClientType.VSCODE_AGENT.value,
}

#: The member that is never observed or injected (design.md 4.2 rule 3, 6.2 rule 6).
PM_ACTOR = "PM"

#: Clients whose observation is gated by a per-project permission (design.md 6.1).
OBSERVATION_GATES: Dict[str, str] = {
    ClientType.CODEX.value: "observe_codex",
    ClientType.VSCODE_AGENT.value: "observe_vscode_agent",
}

#: Clients whose injection is gated by a per-project permission (design.md 6.1).
SEND_GATES: Dict[str, str] = {
    ClientType.CODEX.value: "send_codex",
    ClientType.VSCODE_AGENT.value: "send_vscode_agent",
}


def classify_actor(name: str) -> str:
    """Map a registered name to a ``client_type`` (design.md 6.2 rule 2).

    Case-insensitive; names outside the preset table yield ``"none"`` until
    the user explicitly assigns a client.
    """
    return NAME_PRESETS.get(str(name or "").strip().casefold(), ClientType.NONE.value)


def is_pm(name: str) -> bool:
    return str(name or "").strip() == PM_ACTOR


@dataclass
class ActorCapabilities:
    """What the current project allows for one member (design.md 6.2)."""

    client_type: str = ClientType.NONE.value
    observable: bool = False
    bindable: bool = False
    bindable_reason: str = ""
    #: Window-state floor before any window is found (6.2 rule 2 / RT-101 acc 2).
    baseline_state: WindowState = WindowState.UNSUPPORTED


def actor_capabilities(
    name: str,
    *,
    client_type: Optional[str] = None,
    permissions: Optional[Dict[str, bool]] = None,
    has_binding: bool = False,
) -> ActorCapabilities:
    """Classify one member against the current project's permissions.

    ``client_type`` overrides the name preset when the user explicitly assigned
    a client to a custom name (design.md 6.2 rule 2). ``has_binding`` means the
    member has a confirmed window binding for this project.
    """
    permissions = permissions or {}
    if is_pm(name):
        return ActorCapabilities(
            client_type=ClientType.NONE.value,
            observable=False,
            bindable=False,
            bindable_reason="PM 不参与窗口观察与送令",
            baseline_state=WindowState.UNSUPPORTED,
        )

    resolved = str(client_type or classify_actor(name) or ClientType.NONE.value)
    if resolved == ClientType.NONE.value:
        # Custom name, no client assigned yet: unsupported until assigned.
        return ActorCapabilities(
            client_type=ClientType.NONE.value,
            observable=False,
            bindable=False,
            bindable_reason="自定义成员尚未指定客户端",
            baseline_state=WindowState.UNSUPPORTED,
        )

    # Client assigned; window not confirmed yet -> unbound floor (6.2 rule 2).
    observable = True
    gate = OBSERVATION_GATES.get(resolved)
    if gate and not permissions.get(gate, False):
        observable = False

    bindable = False
    bindable_reason = ""
    send_gate = SEND_GATES.get(resolved)
    if not has_binding:
        bindable_reason = "尚未确认绑定窗口"
    elif send_gate and not permissions.get(send_gate, False):
        bindable_reason = "本项目未打开 {} 送令权限".format(send_gate)
    else:
        bindable = True

    # With a client assigned the state floor is ``unbound`` until the window
    # is confirmed; without a client the member stays ``unsupported``.
    baseline = WindowState.UNBOUND
    return ActorCapabilities(
        client_type=resolved,
        observable=observable,
        bindable=bindable,
        bindable_reason=bindable_reason,
        baseline_state=baseline,
    )


# ---------------------------------------------------------------------------
# Project path matching (design.md 6.3)
# ---------------------------------------------------------------------------


def _norm(path: Any) -> str:
    from .store import normalize_repo_path

    return normalize_repo_path(path)


@dataclass
class ProjectPaths:
    """Normalized main-repo + worktree path set for one project (6.3 rule 1)."""

    repo_path: str = ""
    worktrees: List[str] = field(default_factory=list)
    _basenames: Dict[str, List[str]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self.repo_path = _norm(self.repo_path)
        self.worktrees = [_norm(w) for w in self.worktrees if _norm(w)]
        self._basenames = {}
        for path in self.all_paths():
            base = path.rstrip("/").rsplit("/", 1)[-1].casefold()
            self._basenames.setdefault(base, []).append(path)

    def all_paths(self) -> List[str]:
        paths = []
        if self.repo_path:
            paths.append(self.repo_path)
        paths.extend(w for w in self.worktrees if w != self.repo_path)
        return paths

    def matches_full_path(self, full_path: Any) -> bool:
        """6.3 rule 2: only the full path counts, compared case-insensitively."""
        candidate = _norm(full_path).casefold()
        if not candidate:
            return False
        return any(candidate == known.casefold() for known in self.all_paths())

    def basenames(self) -> Dict[str, List[str]]:
        return {k: list(v) for k, v in self._basenames.items()}

    def folder_candidates(self, folder_name: Any) -> List[str]:
        """Legit paths whose directory basename equals ``folder_name``."""
        return list(self._basenames.get(str(folder_name or "").strip().casefold(), []))


def match_folder_only(
    paths: ProjectPaths,
    folder_name: Any,
    *,
    bound: bool,
    other_open_folders: Iterable[str] = (),
) -> str:
    """Resolve a window that only exposes a directory *name* (design.md 6.3 rule 4).

    Returns one of:

    - ``"match"``    — the name is unique in the pool path set *and* the user
      confirmed this window for the project; busy/idle observation may continue
      (this is still not a full-path proof).
    - ``"unknown"``  — the name maps to several legit paths, or another window
      with the same folder name is open on this machine; ask the user.
    - ``"wrong_project"`` — the name is not in the pool path set at all.
    """
    name = str(folder_name or "").strip()
    if not name:
        return "unknown"
    candidates = paths.folder_candidates(name)
    if not candidates:
        return "wrong_project"
    lowered = {str(other or "").strip().casefold() for other in other_open_folders}
    if name.casefold() in lowered:
        # Another window on this machine shows the same folder name.
        return "unknown"
    if len(candidates) > 1:
        return "unknown"
    if not bound:
        # Unique name but the user never confirmed this window for the project.
        return "unknown"
    return "match"


# ---------------------------------------------------------------------------
# Window resolution and conflict detection (design.md 6.2 rules 3–4)
# ---------------------------------------------------------------------------


@dataclass
class WindowCandidate:
    """One top-level window matched to a member during a cycle."""

    actor: str
    hwnd: int
    title: str = ""
    full_path: Optional[str] = None  # resolved full path, or None
    folder_name: Optional[str] = None  # directory name only, or None
    session_title: str = ""


@dataclass
class ResolvedWindow:
    """Per-member outcome of window resolution for one cycle."""

    actor: str
    state: WindowState
    hwnd: Optional[int] = None
    reason: str = ""
    full_path_matched: bool = False
    folder_matched: bool = False


def resolve_member_windows(
    actor: str,
    candidates: Sequence[WindowCandidate],
    paths: ProjectPaths,
    *,
    bound: bool,
    other_open_folders: Iterable[str] = (),
) -> ResolvedWindow:
    """Match one member's candidate windows against the project (design.md 6.2/6.3).

    - No candidates -> ``absent`` (the caller decides via the window layer).
    - Several candidates that positively belong to the project -> ``conflict``
      (6.2 rule 3: one participant may match only one working window).
    - A candidate whose full path points at another repo -> ``wrong_project``.
    - Candidates without path/folder info yet (vision not run): the first is
      returned with ``unknown`` and a "会话待核对" reason so the caller can
      capture it and re-resolve with folder information.
    """
    if not candidates:
        return ResolvedWindow(actor=actor, state=WindowState.ABSENT, reason="未找到候选窗口")

    project_matches: List[WindowCandidate] = []
    wrong: List[str] = []
    unconfirmed: List[WindowCandidate] = []
    for candidate in candidates:
        if candidate.full_path:
            if paths.matches_full_path(candidate.full_path):
                project_matches.append(candidate)
            else:
                wrong.append(str(candidate.full_path))
            continue
        if candidate.folder_name:
            verdict = match_folder_only(
                paths,
                candidate.folder_name,
                bound=bound,
                other_open_folders=other_open_folders,
            )
            if verdict == "match":
                project_matches.append(candidate)
            elif verdict == "wrong_project":
                wrong.append(str(candidate.folder_name))
            else:
                # "unknown": ambiguous folder name — keep as pending, never match.
                unconfirmed.append(candidate)
            continue
        # No session evidence yet: viable capture target, unconfirmed state.
        unconfirmed.append(candidate)

    if len(project_matches) > 1:
        return ResolvedWindow(
            actor=actor,
            state=WindowState.CONFLICT,
            reason="同一参与者匹配到 {} 个同项目窗口".format(len(project_matches)),
        )
    if project_matches:
        chosen = project_matches[0]
        return ResolvedWindow(
            actor=actor,
            state=WindowState.IDLE,
            hwnd=chosen.hwnd,
            reason="窗口已解析并匹配本项目",
            full_path_matched=bool(chosen.full_path),
            folder_matched=bool(chosen.folder_name) and not chosen.full_path,
        )
    if wrong and not unconfirmed:
        return ResolvedWindow(
            actor=actor,
            state=WindowState.WRONG_PROJECT,
            reason="窗口指向其他仓库: {}".format(", ".join(wrong[:3])),
        )
    if unconfirmed:
        first = unconfirmed[0]
        reason = "会话待核对（看不清或尚未读图）"
        if wrong:
            reason += "；另有窗口指向其他仓库"
        return ResolvedWindow(
            actor=actor,
            state=WindowState.UNKNOWN,
            hwnd=first.hwnd,
            reason=reason,
        )
    return ResolvedWindow(actor=actor, state=WindowState.UNKNOWN, reason="看不清当前会话")


def enforce_unique_hwnd(
    resolutions: Sequence[ResolvedWindow],
) -> List[ResolvedWindow]:
    """One HWND may serve only one member per cycle (design.md 6.2 rule 4).

    Members are processed in the given (team) order; the first member claiming
    an HWND keeps it, later claimants are turned into ``conflict``.
    """
    taken: Dict[int, str] = {}
    outcome: List[ResolvedWindow] = []
    for resolution in resolutions:
        if resolution.hwnd is None:
            outcome.append(resolution)
            continue
        owner = taken.get(resolution.hwnd)
        if owner is not None and owner != resolution.actor:
            outcome.append(
                ResolvedWindow(
                    actor=resolution.actor,
                    state=WindowState.CONFLICT,
                    hwnd=resolution.hwnd,
                    reason="窗口 HWND 已被成员 {} 占用".format(owner),
                )
            )
            continue
        taken[resolution.hwnd] = resolution.actor
        outcome.append(resolution)
    return outcome


def binding_from_dict(actor: str, data: Dict[str, Any]) -> ParticipantBinding:
    return ParticipantBinding.from_dict(data)


def binding_key_matches_participant(key: str, participants: Sequence[str]) -> bool:
    """Binding keys use the exact registered name (design.md 6.2 / RT-108 acc 3)."""
    return str(key) in {str(p) for p in participants}
