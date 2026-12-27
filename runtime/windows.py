"""Win32 window enumeration, client identification and the layered window
state machine (RT-102 / RT-111, design.md sections 6.1, 8.1, 8.2).

Split into three layers so the rules stay unit-testable without a real IDE:

* pure data + predicates — :class:`WindowInfo`, :func:`identify_client`,
  :func:`filter_target_windows`, :func:`judge_window_state`;
* Win32 probes — thin ``ctypes`` wrappers, each guarded and individually
  monkeypatchable in tests;
* cycle glue — :func:`resolve_for_members` wires enumeration output through
  the identity rules (design.md 6.2/6.3) for one scheduling cycle.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import sys
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .identity import (
    PM_ACTOR,
    ProjectPaths,
    ResolvedWindow,
    WindowCandidate,
    enforce_unique_hwnd,
    resolve_member_windows,
)
from .snapshot import ClientType, VisionReading, WindowState

#: Keyboard/mouse avoidance window in seconds (design.md 7.1 / 16).
INPUT_IDLE_AVOID_SEC = 15.0

#: Auxiliary windows smaller than this are ignored (design.md 6.2 rule 8).
MIN_WINDOW_AREA = 160 * 120

#: Process names that are never a bindable target (design.md 6.1).
EXCLUDED_PROCESSES = frozenset(
    {
        "cmd.exe",
        "opencode.exe",
        "codebuddy.exe",  # NOT "CodeBuddy CN.exe" — distinct products
        "windowsterminal.exe",
        "pwsh.exe",
        "powershell_ise.exe",
        "opencode-cli.exe",
        "grok bot.exe",
    }
)

#: Approval keywords that mean the agent waits for a human (design.md 8.2 step 7).
APPROVAL_KEYWORDS = (
    "allow",
    "run command",
    "approve",
    "accept",
    "确认执行",
    "帮我批准",
    "允许",
)

#: CodeBuddy's "允许完全访问" toggle is not an approval popup on its own.
NON_APPROVAL_PHRASE = "允许完全访问"

#: Block-bar keywords: quota exhaustion / failed retry (design.md 8.2 step 7).
BLOCK_KEYWORDS = ("额度", "添加额度", "重试", "quota", "retry")


# ---------------------------------------------------------------------------
# Pure window model
# ---------------------------------------------------------------------------


@dataclass
class WindowInfo:
    """One top-level window observed during a cycle."""

    hwnd: int
    title: str = ""
    class_name: str = ""
    pid: int = 0
    process_name: str = ""
    process_path: str = ""
    product_name: str = ""
    left: int = 0
    top: int = 0
    right: int = 0
    bottom: int = 0
    is_visible: bool = False
    is_iconic: bool = False
    #: True when the process image could not be read (UIPI / AccessDenied).
    access_denied: bool = False

    @property
    def area(self) -> int:
        return max(0, self.right - self.left) * max(0, self.bottom - self.top)

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)


def identify_client(window: WindowInfo) -> Optional[str]:
    """Map a window to a ``client_type`` per the design.md 6.1 table.

    Process-name matching is exact (case-insensitive) so ``CodeBuddy.exe`` is
    never confused with ``CodeBuddy CN.exe``; titles/classes only narrow the
    match, and Codex additionally requires the product/path check.
    """
    proc = str(window.process_name or "").strip().casefold()
    if not proc or proc in EXCLUDED_PROCESSES:
        return None
    title = str(window.title or "").strip()
    cls = str(window.class_name or "").strip().casefold()
    title_l = title.casefold()

    if proc == "cursor.exe":
        # Visible main window titled "Grok Build <ver>" (design.md 6.1).
        if title_l.startswith("grok build"):
            return ClientType.CURSOR.value
        return None

    if proc == "codebuddy cn.exe":
        # Win32 title is "Agents"; the product name "WorkBuddy Code CN"
        # painted in the corner must NOT make this WorkBuddy (design.md 6.1).
        if title_l == "agents" or not title:
            return ClientType.CODEBUDDY.value
        return None

    if proc == "workbuddy.exe":
        return ClientType.WORKBUDDY.value

    if proc == "workbuddyai.exe":
        return ClientType.WORKBUDDY_AI.value

    if proc == "opencode-desktop.exe":
        # Only the desktop main window; "Rune Event Target" is ignored and
        # WindowsTerminal/pwsh are never bound (design.md 6.1/6.2 rule 10).
        if title_l == "rune event target":
            return None
        if title_l == "opencode" or cls == "runewindow":
            return ClientType.OPENCODE.value
        return None

    if proc == "chatgpt.exe":
        # System title is "ChatGPT" for both products; require the Codex
        # product name and/or install path (design.md 6.1).
        product = str(window.product_name or "").strip().casefold()
        path = str(window.process_path or "").casefold()
        if product == "codex" or "openai.codex" in path or "\\codex\\" in path:
            return ClientType.CODEX.value
        return None

    if proc == "code.exe":
        # Only the user-confirmed window titled "智能体"; the welcome page
        # and ordinary editors are not agent windows (design.md 6.1).
        if title == "智能体":
            return ClientType.VSCODE_AGENT.value
        return None

    return None


def filter_target_windows(windows: Sequence[WindowInfo]) -> List[WindowInfo]:
    """Apply the design.md 6.2 rule 8 / 8.1 filters to raw enumeration output.

    Keeps only visible windows with a non-empty title, a real area and a
    recognized client process; drops helper windows and AccessDenied probes.
    ``MainWindowTitle`` is never a substitute for this enumeration.
    """
    result: List[WindowInfo] = []
    for window in windows:
        if not window.is_visible:
            continue
        if not str(window.title or "").strip():
            continue
        if window.access_denied:
            continue
        if window.area < MIN_WINDOW_AREA:
            continue
        if identify_client(window) is None:
            continue
        result.append(window)
    return result


def approval_signal(text: str) -> bool:
    """True when ``text`` carries a human-approval bar (design.md 8.2 step 7).

    CodeBuddy's "允许完全访问" toggle alone does not count; it is stripped
    before the keyword scan.
    """
    raw = str(text or "")
    if not raw.strip():
        return False
    scanned = raw.replace(NON_APPROVAL_PHRASE, "")
    lowered = scanned.casefold()
    return any(keyword.casefold() in lowered for keyword in APPROVAL_KEYWORDS)


def block_signal(text: str) -> bool:
    """True when ``text`` shows a quota / failed-retry block bar."""
    lowered = str(text or "").casefold()
    return any(keyword.casefold() in lowered for keyword in BLOCK_KEYWORDS)


# ---------------------------------------------------------------------------
# Layered window-state judgment (design.md 8.2 — RT-111 core, pure)
# ---------------------------------------------------------------------------


@dataclass
class WindowFacts:
    """Everything the layered judge needs for one member/window this cycle."""

    actor: str = ""
    observable: bool = True
    found: bool = False
    minimized: bool = False
    #: System-wide keyboard/mouse idle seconds (None when unreadable).
    idle_seconds: Optional[float] = None
    user_on_window: bool = False
    #: Full-path layer verdict: "match" | "wrong_project" | None (6.3 rule 2).
    path_verdict: Optional[str] = None
    #: Validated vision reading for the current session (None = unread).
    vision: Optional[VisionReading] = None
    #: Vision read failed / low confidence / crop out of bounds.
    vision_unclear: bool = False
    #: Session folder belongs to another project (6.3 rule 3/4).
    session_wrong_project: bool = False
    #: Session folder cannot be confirmed.
    session_unclear: bool = False
    #: Blocked-bar text seen by the vision model ("" when none).
    blocked_reason: str = ""
    #: A re-read confirmed input capability after a block (click_retry flow).
    block_recovered: bool = False
    composer_ready: bool = False
    generating: bool = False
    #: Evidence-backed busy signals (stop button / 思考中 / progress ring).
    busy_evidence: bool = False
    approval_evidence: bool = False
    send_button_on_screen: bool = True
    #: Model claims idle but gave no on-screen evidence (must be unknown).
    idle_without_evidence: bool = False

    @property
    def user_active(self) -> bool:
        if self.user_on_window:
            return True
        if self.idle_seconds is None:
            return False
        return self.idle_seconds < INPUT_IDLE_AVOID_SEC


def judge_window_state(facts: WindowFacts) -> Tuple[WindowState, str]:
    """Run the design.md 8.2 layer order; first hit wins, else ``unknown``.

    Layer order (design.md 8.2):
    1. window survival -> ``absent``
    2. minimized -> ``unknown`` (restore only via ``restore_window``
       permission, handled by the window layer before this judge runs)
    3. keyboard/mouse idle < 15s or user on window -> ``user_active``
    4. full-path layer (6.3) -> ``wrong_project``
    5. screenshot + vision reading (fields validated by observe.py)
    6. session check -> ``wrong_project`` / ``unknown``
    7. approval / block bars -> ``awaiting_user`` / ``unknown`` (+user notice)
    8. generating vs idle; contradictions and no-evidence idle -> ``unknown``

    ``observable=False`` members are fixed to ``unsupported`` (design.md 7).
    """
    if not facts.observable:
        return WindowState.UNSUPPORTED, "成员不可观察"
    if not facts.found:
        return WindowState.ABSENT, "进程不存在或未找到已绑定的有效窗口"
    if facts.minimized:
        return WindowState.UNKNOWN, "窗口最小化，无法读取"
    if facts.user_active:
        return WindowState.USER_ACTIVE, "键鼠未空闲满 {} 秒或用户正在操作窗口".format(
            int(INPUT_IDLE_AVOID_SEC)
        )
    if facts.path_verdict == "wrong_project":
        return WindowState.WRONG_PROJECT, "完整路径不属于本任务池"
    if facts.vision_unclear:
        return WindowState.UNKNOWN, "截图读图失败或看不清"
    if facts.session_wrong_project:
        return WindowState.WRONG_PROJECT, "当前会话不属于本项目"
    if facts.session_unclear:
        return WindowState.UNKNOWN, "看不清当前会话"
    vision = facts.vision
    if vision is None:
        return WindowState.UNKNOWN, "没有可用的视觉读图结果"

    # Step 7 — approval and block bars.
    blocked = str(facts.blocked_reason or vision.blocked_reason or "")
    if not blocked and block_signal(vision.evidence):
        blocked = vision.evidence
    approval_text = " ".join(part for part in (blocked, vision.evidence) if part)
    if facts.approval_evidence or (
        vision.awaiting_user and approval_signal(approval_text)
    ):
        return WindowState.AWAITING_USER, "画面上出现人工审批条"
    if block_signal(blocked):
        if not (facts.block_recovered and facts.composer_ready):
            return WindowState.UNKNOWN, "额度/重试阻断且未确认窗口已恢复可输入"

    # Step 8 — generating vs idle.
    if facts.generating or vision.generating or facts.busy_evidence:
        return WindowState.BUSY, "视觉读图看到生成中信号"
    if facts.idle_without_evidence:
        return WindowState.UNKNOWN, "模型称空闲但给不出画面依据"
    if facts.composer_ready or vision.composer_visible:
        # Send button off screen: observation continues, the injection gate
        # (design.md 8.3) blocks this cycle instead of the state changing.
        return WindowState.IDLE, "输入就绪且会话属于本项目"
    return WindowState.UNKNOWN, "无法确认输入就绪"


# ---------------------------------------------------------------------------
# Win32 probes (ctypes) — thin, guarded, individually patchable
# ---------------------------------------------------------------------------


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wt.LONG),
        ("top", wt.LONG),
        ("right", wt.LONG),
        ("bottom", wt.LONG),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", wt.DWORD),
    ]


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


_user32 = None
_shell32 = None
_version = None


def _load(name: str, loader_name: str):
    global _user32, _shell32, _version
    cache = {"user32": _user32, "shell32": _shell32, "version": _version}
    if cache.get(loader_name) is None and os.name == "nt":
        try:
            lib = ctypes.windll[loader_name]
        except (AttributeError, OSError, KeyError):  # pragma: no cover
            lib = False
        if loader_name == "user32":
            _user32 = lib
        elif loader_name == "shell32":
            _shell32 = lib
        else:
            _version = lib
    value = {"user32": _user32, "shell32": _shell32, "version": _version}.get(loader_name)
    return value or None


def set_process_dpi_awareness() -> bool:
    """``SetProcessDpiAwareness(2)`` — first line of the process (design.md 3.2)."""
    user32 = _load("user32", "user32")
    if user32 is None:
        return False
    try:
        return bool(user32.SetProcessDpiAwareness(2))
    except (OSError, AttributeError):
        try:  # older Windows fallback
            return bool(user32.SetProcessDPIAware())
        except (OSError, AttributeError):
            return False


def is_user_admin() -> bool:
    shell32 = _load("shell32", "shell32")
    if shell32 is None:
        return False
    try:
        return bool(shell32.IsUserAnAdmin())
    except (OSError, AttributeError):
        return False


def relaunch_as_admin(argv: Optional[Sequence[str]] = None) -> bool:
    """Re-exec this program elevated; False when the user declines (design.md 12)."""
    shell32 = _load("shell32", "shell32")
    if shell32 is None:
        return False
    try:
        args = list(sys.argv[1:] if argv is None else argv)
        params = " ".join('"%s"' % str(arg) for arg in args)
        result = int(shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1))
        return result > 32
    except (OSError, AttributeError, ValueError):
        return False


def last_input_idle_seconds() -> Optional[float]:
    """System-wide keyboard/mouse idle seconds via ``GetLastInputInfo``."""
    user32 = _load("user32", "user32")
    if user32 is None:
        return None
    try:
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        millis = int(user32.GetTickCount()) - int(info.dwTime)
        return max(0.0, millis / 1000.0)
    except (OSError, AttributeError):
        return None


def is_minimized(hwnd: int) -> bool:
    user32 = _load("user32", "user32")
    if user32 is None:
        return False
    try:
        return bool(user32.IsIconic(wt.HWND(hwnd)))
    except (OSError, AttributeError):
        return False


def get_window_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    user32 = _load("user32", "user32")
    if user32 is None:
        return None
    try:
        rect = _RECT()
        if not user32.GetWindowRect(wt.HWND(hwnd), ctypes.byref(rect)):
            return None
        return (rect.left, rect.top, rect.right, rect.bottom)
    except (OSError, AttributeError):
        return None


def rect_on_screen(rect: Optional[Tuple[int, int, int, int]]) -> bool:
    """True when the rect intersects any visible monitor (design.md 8.3 gate)."""
    if rect is None:
        return False
    user32 = _load("user32", "user32")
    if user32 is None:
        return True  # non-Windows: cannot check, do not block observation
    left, top, right, bottom = rect
    monitor_rect = _RECT()
    monitor_rect.left, monitor_rect.top = left, top
    monitor_rect.right, monitor_rect.bottom = right, bottom
    try:
        monitor = user32.MonitorFromRect(ctypes.byref(monitor_rect), 1)  # TONEAREST
        if not monitor:
            return False
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if not user32.GetMonitorInfoW(wt.HWND(monitor), ctypes.byref(info)):
            return True
        return not (
            right <= info.rcMonitor.left
            or left >= info.rcMonitor.right
            or bottom <= info.rcMonitor.top
            or top >= info.rcMonitor.bottom
        )
    except (OSError, AttributeError):
        return True


def get_foreground_hwnd() -> Optional[int]:
    user32 = _load("user32", "user32")
    if user32 is None:
        return None
    try:
        hwnd = user32.GetForegroundWindow()
        return int(hwnd) if hwnd else None
    except (OSError, AttributeError):
        return None


def enum_top_windows() -> List[WindowInfo]:
    """Enumerate all top-level windows with process info (design.md 8.1).

    Never raises: any Win32 failure yields what was collected so far so the
    cycle keeps running (design.md 12).
    """
    user32 = _load("user32", "user32")
    if user32 is None:
        return []
    results: List[WindowInfo] = []
    enum_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _callback(hwnd, _lparam):
        try:
            handle = wt.HWND(hwnd)
            if not user32.IsWindowVisible(handle):
                return True
            length = int(user32.GetWindowTextLengthW(handle))
            if length <= 0:
                return True
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(handle, buffer, length + 1)
            title = buffer.value
            if not title.strip():
                return True
            class_buffer = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(handle, class_buffer, 256)
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
            rect = get_window_rect(int(hwnd)) or (0, 0, 0, 0)
            proc_name, proc_path, product, denied = _process_info(int(pid.value))
            results.append(
                WindowInfo(
                    hwnd=int(hwnd),
                    title=title,
                    class_name=class_buffer.value,
                    pid=int(pid.value),
                    process_name=proc_name,
                    process_path=proc_path,
                    product_name=product,
                    left=rect[0],
                    top=rect[1],
                    right=rect[2],
                    bottom=rect[3],
                    is_visible=True,
                    is_iconic=is_minimized(int(hwnd)),
                    access_denied=denied,
                )
            )
        except Exception:  # pragma: no cover - defensive Win32 guard
            pass
        return True

    try:
        user32.EnumWindows(enum_proc(_callback), 0)
    except (OSError, AttributeError):
        pass
    return results


def _process_info(pid: int) -> Tuple[str, str, str, bool]:
    """(process name, full path, product name, access_denied) for a pid."""
    try:
        kernel32 = ctypes.windll.kernel32
    except (AttributeError, OSError):  # pragma: no cover - non-Windows
        return ("", "", "", True)
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    try:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ("", "", "", True)
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            size = wt.DWORD(len(buffer))
            if kernel32.QueryFullProcessImageNameW(wt.HANDLE(handle), 0, buffer, ctypes.byref(size)):
                full = buffer.value
                name = full.rsplit("\\", 1)[-1]
                return (name, full, _file_product_name(full), False)
            return ("", "", "", True)
        finally:
            kernel32.CloseHandle(wt.HANDLE(handle))
    except (OSError, AttributeError):
        return ("", "", "", True)


def _file_product_name(path: str) -> str:
    """Read the version-info ProductName of an executable (Codex check)."""
    version = _load("version", "version")
    if version is None:
        return ""
    try:
        size = int(version.GetFileVersionInfoSizeW(path, None))
        if not size:
            return ""
        buffer = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(path, 0, size, buffer):
            return ""
        ptr = ctypes.c_void_p()
        length = wt.UINT()
        if not version.VerQueryValueW(
            buffer, "\\VarFileInfo\\Translation", ctypes.byref(ptr), ctypes.byref(length)
        ):
            return ""
        words = ctypes.cast(ptr, ctypes.POINTER(wt.WORD))
        lang, codepage = int(words[0]), int(words[1])
        sub = "\\StringFileInfo\\{:04x{:04x}}\\ProductName".format(lang, codepage)
        ptr2 = ctypes.c_void_p()
        length2 = wt.UINT()
        if not version.VerQueryValueW(buffer, sub, ctypes.byref(ptr2), ctypes.byref(length2)):
            return ""
        return ctypes.wstring_at(ptr2, max(0, int(length2) // 2 - 1))
    except (OSError, AttributeError, ValueError, KeyError):
        return ""


# ---------------------------------------------------------------------------
# Cycle glue: per-member resolution using identity rules + these probes
# ---------------------------------------------------------------------------


def collect_candidates(
    windows: Sequence[WindowInfo],
    actor: str,
    client_type: str,
    binding_process: str = "",
    binding_title_hint: str = "",
) -> List[WindowCandidate]:
    """Windows of one client type that may belong to ``actor`` (design.md 6.1).

    When the binding records a process name or title hint, candidates are
    narrowed by it; WorkBuddy / WorkBuddy AI / CodeBuddy CN stay distinct
    because matching is on the exact process file (design.md 6.2 rule 1).
    """
    candidates: List[WindowCandidate] = []
    for window in windows:
        if identify_client(window) != client_type:
            continue
        if binding_process and window.process_name.casefold() != binding_process.casefold():
            continue
        if binding_title_hint and binding_title_hint.casefold() not in window.title.casefold():
            continue
        candidates.append(
            WindowCandidate(
                actor=actor,
                hwnd=window.hwnd,
                title=window.title,
                session_title=window.title,
            )
        )
    return candidates


def resolve_for_members(
    members: Sequence[Tuple[str, str]],  # (actor, client_type) in team order
    bindings: Dict[str, Any],
    windows: Sequence[WindowInfo],
    paths: ProjectPaths,
    *,
    bound_actors: Sequence[str] = (),
    observable_actors: Optional[Sequence[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Resolve every member's window for one cycle (design.md 6.2/6.3 glue).

    Returns ``{actor: {"state", "hwnd", "reason", "candidates", ...}}`` with
    the unique-HWND rule enforced in team order. Members that are PM or not
    observable short-circuit to ``unsupported`` without enumeration work.
    """
    bound_set = {str(a) for a in bound_actors}
    observable_set = set(observable_actors) if observable_actors is not None else None
    detail: Dict[str, Dict[str, Any]] = {}
    resolutions: List[ResolvedWindow] = []

    for actor, client_type in members:
        if actor == PM_ACTOR:
            detail[actor] = {
                "state": WindowState.UNSUPPORTED,
                "hwnd": None,
                "reason": "PM 不参与窗口观察",
                "candidates": [],
            }
            continue
        if observable_set is not None and actor not in observable_set:
            detail[actor] = {
                "state": WindowState.UNSUPPORTED,
                "hwnd": None,
                "reason": "本项目未打开该客户端的观察权限",
                "candidates": [],
            }
            continue
        binding = bindings.get(actor) or {}
        candidates = collect_candidates(
            windows,
            actor,
            client_type,
            binding_process=str(binding.get("process_name", "")),
            binding_title_hint=str(binding.get("title_hint", "")),
        )
        detail[actor] = {"candidates": candidates}
        bound = str(actor) in bound_set or bool(binding.get("confirmed_project_path"))
        other_folders = _other_open_folders(detail, actor)
        resolutions.append(
            resolve_member_windows(
                actor,
                candidates,
                paths,
                bound=bound,
                other_open_folders=other_folders,
            )
        )

    final: Dict[str, Dict[str, Any]] = {}
    for resolution in enforce_unique_hwnd(resolutions):
        entry = dict(detail.get(resolution.actor, {}))
        entry.update(
            {
                "state": resolution.state,
                "hwnd": resolution.hwnd,
                "reason": resolution.reason,
                "full_path_matched": resolution.full_path_matched,
                "folder_matched": resolution.folder_matched,
            }
        )
        final[resolution.actor] = entry
    for actor, entry in detail.items():
        final.setdefault(actor, entry)
    return final


def _other_open_folders(detail: Dict[str, Dict[str, Any]], actor: str) -> List[str]:
    """Folder names shown by *other* members' windows (6.3 rule 4 ambiguity)."""
    folders: List[str] = []
    for other_actor, entry in detail.items():
        if other_actor == actor:
            continue
        for candidate in entry.get("candidates", []) or []:
            if candidate.folder_name:
                folders.append(str(candidate.folder_name))
    return folders
