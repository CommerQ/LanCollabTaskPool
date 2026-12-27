"""Controlled foreground injection with scene backup/restore (RT-201,
design.md section 8.3).

Prompt text is locked: the three fixed templates below are the only wording
the runtime ever sends, with the registered name substituted. The model never
authors injection text and never triggers a send.

All Win32 side effects go through the injected ``platform`` object so the
gate rules and the sequence are unit-testable; the real implementation lives
in :class:`Win32Platform`.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .snapshot import InjectionReceipt, WindowState
from .windows import INPUT_IDLE_AVOID_SEC

# ---------------------------------------------------------------------------
# Fixed templates (design.md 8.3 — verbatim, only <参与者> is substituted)
# ---------------------------------------------------------------------------

TEMPLATE_WAKE_WORK = (
    "使用 lan-collab-task-pool。你的登记名是 {actor}。先看 team，"
    "再用 status --actor {actor} --watch。返回 continue 就以自己的身份领取或续做："
    "若 ready 含 reclaim，先 release 再重新领取；否则执行者用 claim-next 领取已就绪任务，"
    "打开 docs/queue 里的说明做完并 submit。一项在等时，其它已就绪任务继续做。"
    "必须等待时用 wait 登记；返回 waiting 就保持等待。用户决定后用 wait --clear。"
    "不要冒用其他成员，不要手改账本。"
)

TEMPLATE_WAKE_REVIEW = (
    "使用 lan-collab-task-pool。你的登记名是 {actor}。"
    "用 status --actor {actor} --watch 看待你复核的任务。"
    "若 ready 含 merge，先在获得用户授权后把被审查提交合入主线，再 done 或 reject。"
    "不要复核自己提交的任务，不要冒用 PM，不要手改账本。"
)

TEMPLATE_ARCHITECT_BATCH = (
    "使用 lan-collab-task-pool。你的登记名是 {actor}。先看 team 和 "
    "status --actor {actor} --watch。若返回 continue 且 ready 含 add_batch，"
    "用 add-batch 排入下一批，写清 depends_on、files_likely_touched、"
    "acceptance_criteria 和 implementation。不要冒用其他成员，不要手改账本。"
)

#: wake_type -> template (design.md RT-201: work covers claim/resume/reclaim).
TEMPLATE_BY_WAKE_TYPE: Dict[str, str] = {
    "claim": TEMPLATE_WAKE_WORK,
    "resume": TEMPLATE_WAKE_WORK,
    "reclaim": TEMPLATE_WAKE_WORK,
    "merge": TEMPLATE_WAKE_REVIEW,
    "review": TEMPLATE_WAKE_REVIEW,
    "architect_batch": TEMPLATE_ARCHITECT_BATCH,
}

#: Paste delay before the submit shortcut (design.md 8.3 rule 4).
PASTE_SHORTCUT_DELAY_SEC = 0.15

#: Delay before clipboard/focus restore (design.md 8.3 rule 5).
RESTORE_DELAY_SEC = 0.2

VALID_SHORTCUTS = ("enter", "ctrl+enter")


def render_template(wake_type: str, actor: str) -> str:
    """Fixed template with only the registered name substituted (8.3)."""
    template = TEMPLATE_BY_WAKE_TYPE.get(str(wake_type))
    if template is None:
        raise ValueError("Unknown wake_type: {}".format(wake_type))
    return template.replace("{actor}", str(actor))


# ---------------------------------------------------------------------------
# Injection gate (design.md 8.3 rule 1)
# ---------------------------------------------------------------------------


@dataclass
class InjectionGate:
    """The pre-flight state one candidate injection is judged against."""

    auto_send_enabled: bool = False
    user_paused: bool = False
    idle_seconds: Optional[float] = None
    user_on_window: bool = False
    bindable: bool = False
    window_state: WindowState = WindowState.UNKNOWN
    project_matched: bool = False
    calibration_on_screen: bool = True
    send_button_on_screen: bool = True
    window_minimized: bool = False
    restore_window_allowed: bool = False
    pending_confirmation: bool = False
    send_blocked_by_ledger: bool = False
    observation_ready: bool = True


def check_injection_gate(gate: InjectionGate) -> Tuple[bool, str]:
    """Return ``(allowed, reason)`` — every locked condition must hold."""
    if not gate.auto_send_enabled:
        return False, "自动送令未打开"
    if gate.user_paused:
        return False, "用户已暂停"
    if gate.pending_confirmation:
        return False, "存在未完成的 180s 确认"
    if gate.send_blocked_by_ledger:
        return False, "账本门禁未通过（截断或快照变化）"
    if not gate.bindable:
        return False, "成员当前不可送令"
    if gate.window_state != WindowState.IDLE:
        return False, "窗口不是 idle（当前 {}）".format(gate.window_state.value)
    if not gate.project_matched:
        return False, "当前会话未确认属于本项目"
    if gate.idle_seconds is not None and gate.idle_seconds < INPUT_IDLE_AVOID_SEC:
        return False, "键鼠未空闲满 {} 秒".format(int(INPUT_IDLE_AVOID_SEC))
    if gate.user_on_window:
        return False, "用户正在操作该窗口"
    if gate.window_minimized and not gate.restore_window_allowed:
        return False, "窗口最小化且未打开还原权限"
    if not gate.calibration_on_screen or not gate.send_button_on_screen:
        return False, "校准点或发送钮不在可见屏幕内"
    return True, ""


# ---------------------------------------------------------------------------
# The injection sequence
# ---------------------------------------------------------------------------


@dataclass
class InjectionTarget:
    """Everything one send needs, resolved by the scheduler for this cycle."""

    actor: str
    hwnd: int
    wake_type: str
    target_task_ids: List[str] = field(default_factory=list)
    #: Calibrated composer point in screen pixels (design.md 6.4).
    click_x: int = 0
    click_y: int = 0
    submit_shortcut: str = "enter"
    window_rect: Optional[Tuple[int, int, int, int]] = None


@dataclass
class InjectionOutcome:
    receipt: InjectionReceipt
    allowed_by_gate: bool
    gate_reason: str = ""
    #: True when the user grabbed the foreground / moved the mouse mid-send:
    #: this cycle's send is void and the app must enter user pause (8.4).
    aborted_by_user: bool = False


class Win32Platform:
    """Real Win32 side effects behind the injectable interface."""

    def get_foreground_hwnd(self) -> Optional[int]:
        from . import windows as win32

        return win32.get_foreground_hwnd()

    def activate_window(self, hwnd: int) -> bool:
        try:
            import ctypes
            import ctypes.wintypes as wt

            user32 = ctypes.windll.user32
            fg = user32.GetForegroundWindow()
            if int(fg) == int(hwnd):
                return True
            fg_pid = wt.DWORD()
            user32.GetWindowThreadProcessId(wt.HWND(fg), ctypes.byref(fg_pid))
            target_pid = wt.DWORD()
            user32.GetWindowThreadProcessId(wt.HWND(hwnd), ctypes.byref(target_pid))
            current_thread = user32.GetCurrentThreadId()
            attached = False
            if fg_pid.value and int(fg_pid.value) != int(target_pid.value):
                attached = bool(
                    user32.AttachThreadInput(current_thread, int(fg_pid.value), True)
                )
            try:
                user32.BringWindowToTop(wt.HWND(hwnd))
                user32.SetForegroundWindow(wt.HWND(hwnd))
            finally:
                if attached:
                    user32.AttachThreadInput(current_thread, int(fg_pid.value), False)
            return int(user32.GetForegroundWindow()) == int(hwnd)
        except Exception:
            return False

    def click(self, x: int, y: int) -> bool:
        try:
            import ctypes

            user32 = ctypes.windll.user32
            user32.SetCursorPos(int(x), int(y))
            user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
            user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
            return True
        except Exception:
            return False

    def get_cursor_pos(self) -> Tuple[int, int]:
        try:
            import ctypes
            import ctypes.wintypes as wt

            point = wt.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
            return (int(point.x), int(point.y))
        except Exception:
            return (-1, -1)

    def send_ime_english(self, hwnd: int) -> bool:
        try:
            import ctypes
            import ctypes.wintypes as wt

            WM_IME_CONTROL = 0x0283
            IMC_SETCONVERSIONMODE = 0x0004
            ctypes.windll.user32.SendMessageW(
                wt.HWND(hwnd), WM_IME_CONTROL, IMC_SETCONVERSIONMODE, 0x00000001  # IME_CMODE_ALPHANUMERIC
            )
            return True
        except Exception:
            return False  # best effort (8.3 rule 3: "尽量")

    def send_keys(self, *vk_codes: int) -> bool:
        try:
            import ctypes

            user32 = ctypes.windll.user32
            KEYEVENTF_KEYUP = 0x0002
            for vk in vk_codes:
                user32.keybd_event(vk, 0, 0, 0)
            for vk in reversed(vk_codes):
                user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
            return True
        except Exception:
            return False

    def clipboard_get_text(self) -> Tuple[bool, str]:
        """(is_text, text). Non-text formats yield (False, "")."""
        try:
            import ctypes

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            CF_UNICODETEXT = 13
            if not user32.OpenClipboard(None):
                return (False, "")
            try:
                if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                    return (False, "")
                handle = user32.GetClipboardData(CF_UNICODETEXT)
                if not handle:
                    return (False, "")
                kernel32.GlobalLock.restype = ctypes.c_void_p
                pointer = kernel32.GlobalLock(ctypes.c_void_p(handle))
                try:
                    return (True, ctypes.wstring_at(pointer))
                finally:
                    kernel32.GlobalUnlock(ctypes.c_void_p(handle))
            finally:
                user32.CloseClipboard()
        except Exception:
            return (False, "")

    def clipboard_set_text(self, text: str) -> bool:
        try:
            import ctypes

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            CF_UNICODETEXT = 13
            GMEM_MOVEABLE = 0x0002
            if not user32.OpenClipboard(None):
                return False
            try:
                user32.EmptyClipboard()
                size = (len(text) + 1) * 2
                kernel32.GlobalAlloc.restype = ctypes.c_void_p
                handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, size)
                if not handle:
                    return False
                kernel32.GlobalLock.restype = ctypes.c_void_p
                pointer = kernel32.GlobalLock(ctypes.c_void_p(handle))
                try:
                    ctypes.memmove(pointer, text.encode("utf-16-le"), size)
                finally:
                    kernel32.GlobalUnlock(ctypes.c_void_p(handle))
                user32.SetClipboardData(CF_UNICODETEXT, ctypes.c_void_p(handle))
                return True
            finally:
                user32.CloseClipboard()
        except Exception:
            return False

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def is_window_minimized(self, hwnd: int) -> bool:
        from . import windows as win32

        return win32.is_minimized(hwnd)

    def restore_window(self, hwnd: int) -> bool:
        try:
            import ctypes
            import ctypes.wintypes as wt

            user32 = ctypes.windll.user32
            user32.ShowWindow(wt.HWND(hwnd), 9)  # SW_RESTORE
            return True
        except Exception:
            return False


VK_CONTROL = 0x11
VK_V = 0x56
VK_RETURN = 0x0D


class InjectionEngine:
    """Executes the design.md 8.3 sequence against an injected platform."""

    def __init__(
        self,
        platform: Optional[Any] = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        receipt_sink: Optional[Callable[[InjectionReceipt], None]] = None,
    ) -> None:
        self.platform = platform if platform is not None else Win32Platform()
        self._clock = clock
        self._receipt_sink = receipt_sink

    def send(
        self,
        target: InjectionTarget,
        gate: InjectionGate,
        *,
        receipt_id: Optional[str] = None,
    ) -> InjectionOutcome:
        """Run the full 8.3 sequence; never raises, always yields a receipt."""
        receipt_id = receipt_id or uuid.uuid4().hex[:16]
        sent_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        receipt = InjectionReceipt(
            receipt_id=receipt_id,
            actor=target.actor,
            wake_type=target.wake_type,
            target_task_ids=list(target.target_task_ids),
            hwnd=target.hwnd,
            template=render_template(target.wake_type, target.actor)
            if target.wake_type in TEMPLATE_BY_WAKE_TYPE
            else "",
            sent_at=sent_at,
        )

        allowed, reason = check_injection_gate(gate)
        if not allowed:
            receipt.outcome = "blocked"
            receipt.detail = reason
            self._emit(receipt)
            return InjectionOutcome(receipt, False, reason)

        platform = self.platform
        prev_hwnd = platform.get_foreground_hwnd()
        had_text, clipboard_text = platform.clipboard_get_text()

        # 8.3 rule 3 — safe activation with IME防呆.
        if gate.window_minimized:
            if not platform.is_window_minimized(target.hwnd):
                pass
            elif not platform.restore_window(target.hwnd):
                return self._fail(receipt, prev_hwnd, had_text, clipboard_text, "窗口还原失败")
        if not platform.activate_window(target.hwnd):
            return self._fail(receipt, prev_hwnd, had_text, clipboard_text, "焦点激活失败")
        if platform.get_foreground_hwnd() != target.hwnd:
            return self._fail(receipt, prev_hwnd, had_text, clipboard_text, "前台窗口校验失败")

        platform.click(target.click_x, target.click_y)
        platform.send_ime_english(target.hwnd)

        # User grabbed the foreground or moved the mouse mid-send -> void.
        cursor_before = platform.get_cursor_pos()
        platform.sleep(0.05)
        if platform.get_foreground_hwnd() != target.hwnd:
            self._restore_scene(platform, prev_hwnd, had_text, clipboard_text)
            receipt.outcome = "aborted-focus"
            receipt.detail = "送令过程中用户夺回前台，本周期作废"
            self._emit(receipt)
            return InjectionOutcome(receipt, True, "", aborted_by_user=True)
        cursor_after = platform.get_cursor_pos()
        if cursor_before != (-1, -1) and cursor_after != cursor_before:
            self._restore_scene(platform, prev_hwnd, had_text, clipboard_text)
            receipt.outcome = "aborted-mouse"
            receipt.detail = "送令过程中用户移动鼠标，本周期作废"
            self._emit(receipt)
            return InjectionOutcome(receipt, True, "", aborted_by_user=True)

        # 8.3 rule 4 — fixed template paste + submit shortcut.
        if not platform.clipboard_set_text(receipt.template):
            return self._fail(receipt, prev_hwnd, had_text, clipboard_text, "剪贴板写入失败")
        platform.send_keys(VK_CONTROL, VK_V)
        platform.sleep(PASTE_SHORTCUT_DELAY_SEC)
        shortcut = target.submit_shortcut if target.submit_shortcut in VALID_SHORTCUTS else "enter"
        if shortcut == "ctrl+enter":
            platform.send_keys(VK_CONTROL, VK_RETURN)
        else:
            platform.send_keys(VK_RETURN)

        # 8.3 rule 5 — scene restore + receipt.
        platform.sleep(RESTORE_DELAY_SEC)
        self._restore_scene(platform, prev_hwnd, had_text, clipboard_text)
        receipt.outcome = "sent"
        self._emit(receipt)
        return InjectionOutcome(receipt, True, "")

    # -- helpers ---------------------------------------------------------------
    def _fail(
        self,
        receipt: InjectionReceipt,
        prev_hwnd: Optional[int],
        had_text: bool,
        clipboard_text: str,
        detail: str,
    ) -> InjectionOutcome:
        self._restore_scene(self.platform, prev_hwnd, had_text, clipboard_text)
        receipt.outcome = "failed"
        receipt.detail = detail
        self._emit(receipt)
        return InjectionOutcome(receipt, True, detail)

    def _restore_scene(
        self,
        platform: Any,
        prev_hwnd: Optional[int],
        had_text: bool,
        clipboard_text: str,
    ) -> None:
        """Restore clipboard only when it was text; non-text is left alone.

        Restore failures are recorded as error codes only — the clipboard
        original never reaches the log (design.md 8.3 / 12).
        """
        try:
            if had_text:
                platform.clipboard_set_text(clipboard_text)
        except Exception:
            pass  # 剪贴板恢复异常只记错误码，不写原文
        try:
            if prev_hwnd:
                platform.activate_window(int(prev_hwnd))
        except Exception:
            pass

    def _emit(self, receipt: InjectionReceipt) -> None:
        if self._receipt_sink is not None:
            try:
                self._receipt_sink(receipt)
            except Exception:
                pass
