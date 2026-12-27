"""LanCollab Runtime 进程入口、单实例与 5 秒调度主循环（RT-106）。

实现 design.md：

- §6.4  DPI：启动第一行 ``set_process_dpi_awareness``，窗口矩形与鼠标模拟
  全部走物理像素坐标系。
- §9    主循环与叫醒优先级：13 步按序执行；未打开项目只显示列表；用户暂停
  只刷账本与界面；锁屏/休眠恢复后的第一个周期完整观察但跳过送令；任务池
  未初始化只显示登记信息、不调用成员 watch；账本按 §4.1 只读协议读取；
  §4.2 判定截断或 snapshot_changed 时本周期不送令。
- §12   异常兜底：提权被拒退出；单周期异常不退出进程；送令被打断、用户抢回
  前台进入用户暂停；模型未配置不启动窗口观察。
- §8.4  180 秒确认：送令后进入 PendingConfirmation，只判定不重复送令；超时
  写入 hold（键 = 任务 id 或 ``ARCHITECT_BATCH_HOLD_KEY``），等用户点
  「已处理，允许再试」。

本模块只做编排：调度判定全部委托给纯逻辑模块（scheduler/identity/ledger/
inject），窗口与消息通过 ``windows`` 模块和少量原生 ctypes 完成。UI（RT-107）
通过 ``ui`` 回调挂接：``on_cycle`` / ``on_notice`` / ``on_pause``；headless
模式下回调缺省为日志。
"""
from __future__ import annotations

import ctypes
import dataclasses
import json
import logging
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import windows as win
from .analyst import AnalystClient, fact_summary
from .identity import (
    ProjectPaths,
    ResolvedWindow,
    WindowCandidate,
    actor_capabilities,
    binding_from_dict,
    enforce_unique_hwnd,
    resolve_member_windows,
)
from .inject import (
    InjectionEngine,
    InjectionGate,
    InjectionTarget,
    Win32Platform,
)
from .ledger import LedgerClient, list_worktrees, normalize_repo_with_git
from .observe import VisionObserver, capture_window
from .scheduler import ARCHITECT_BATCH_HOLD_KEY, Scheduler
from .snapshot import GlobalSnapshot, LedgerFacts, VisionReading, WindowState
from .store import RuntimeStore

MUTEX_NAME = r"Global\LanCollabRuntimeMutex"
WINDOW_CLASS = "LanCollabRuntimeHiddenWindow"
CYCLE_SECONDS = 5.0            # §9 主循环周期
IDLE_REQUIRED_SECONDS = 15.0   # §8.2.3 键鼠闲置门槛
CONFIRM_TIMEOUT_SEC = 180.0    # §8.4 送令确认窗口

# 视觉裁剪默认参数（RT-108 绑定校准对话框落地后改由绑定数据驱动）。
DEFAULT_TITLE_BAR_HEIGHT = 32
DEFAULT_FOCUS_X_RATIO = 0.5
DEFAULT_FOCUS_Y_FROM_BOTTOM = 96

WM_WTSSESSION_CHANGE = 0x02B1
WM_POWERBROADCAST = 0x0218
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
WTS_SESSION_LOCK = 0x7
WTS_SESSION_UNLOCK = 0x8
PBT_APMSUSPEND = 0x4
PBT_APMRESUMEAUTOMATIC = 0x12
PBT_APMRESUMESUSPEND = 0x13
PM_REMOVE = 0x1
SW_RESTORE = 9
ERROR_ALREADY_EXISTS = 183

log = logging.getLogger("lancollab.app")


# --------------------------------------------------------------------------
# Win32 原语：命名互斥 + 隐藏消息窗口（§9 单实例、锁屏/电源事件）
# --------------------------------------------------------------------------

_WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint,
    ctypes.c_void_p, ctypes.c_ssize_t,
)


class _WNDCLASS(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("style", ctypes.c_uint),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", ctypes.c_void_p),
        ("hIcon", ctypes.c_void_p),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", ctypes.c_void_p),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint),
        ("wParam", ctypes.c_void_p),
        ("lParam", ctypes.c_ssize_t),
        ("time", ctypes.c_uint),
        ("pt", _POINT),
    ]


class Win32Instance:
    """单实例互斥 + 隐藏顶层窗口。

    - ``acquire`` 失败说明已有实例 → ``activate_existing`` 唤起原窗口后退出。
    - 隐藏窗口承载 ``WM_WTSSESSION_CHANGE`` / ``WM_POWERBROADCAST``，
      事件经 ``on_session_event('lock'|'unlock'|'suspend'|'resume')`` 上报。
    - RT-107 的 Qt 主窗口接管后，激活目标可切换为真实窗口句柄。
    """

    def __init__(self, on_session_event: Callable[[str], None]) -> None:
        self._on_session_event = on_session_event
        self._mutex: Optional[ctypes.c_void_p] = None
        self._hwnd: int = 0
        self._wndproc: Optional[_WNDPROC] = None  # 防 GC
        self._defwndproc: Optional[_WNDPROC] = None

    # -- 互斥 ---------------------------------------------------------------

    def acquire(self) -> bool:
        """True=取得单实例所有权；False=已有实例在运行。"""
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        kernel32.GetLastError.restype = ctypes.c_ulong
        self._mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        return kernel32.GetLastError() != ERROR_ALREADY_EXISTS

    def release(self) -> None:
        user32 = ctypes.windll.user32
        if self._hwnd:
            user32.DestroyWindow(ctypes.c_void_p(self._hwnd))
            self._hwnd = 0
        if self._mutex:
            ctypes.windll.kernel32.CloseHandle(self._mutex)
            self._mutex = None

    # -- 隐藏消息窗口 ---------------------------------------------------------

    def _wndproc_cb(self, hwnd, msg, wparam, lparam):  # pragma: no cover - 原生回调
        try:
            if msg == WM_WTSSESSION_CHANGE:
                for value in (int(lparam), int(wparam)):
                    if value == WTS_SESSION_LOCK:
                        self._on_session_event("lock")
                        break
                    if value == WTS_SESSION_UNLOCK:
                        self._on_session_event("unlock")
                        break
                return 0
            if msg == WM_POWERBROADCAST:
                code = int(wparam)
                if code == PBT_APMSUSPEND:
                    self._on_session_event("suspend")
                elif code in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
                    self._on_session_event("resume")
                return 1
            if msg in (WM_CLOSE, WM_DESTROY):
                ctypes.windll.user32.PostQuitMessage(0)
                return 0
            if self._defwndproc is not None:
                return self._defwndproc(hwnd, msg, wparam, lparam)
        except Exception:
            log.exception("隐藏窗口消息处理异常（§12：不影响主循环）")
        return ctypes.windll.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def create_window(self) -> bool:
        """注册隐藏顶层窗口类并创建窗口（不显示，仅收消息/供 FindWindow）。"""
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            kernel32.GetModuleHandleW.restype = ctypes.c_void_p
            kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
            hinstance = kernel32.GetModuleHandleW(None)
            self._defwndproc = _WNDPROC(user32.DefWindowProcW)
            self._wndproc = _WNDPROC(self._wndproc_cb)
            wc = _WNDCLASS()
            wc.cbSize = ctypes.sizeof(_WNDCLASS)
            wc.lpfnWndProc = self._wndproc
            wc.hInstance = hinstance
            wc.lpszClassName = WINDOW_CLASS
            user32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASS)]
            user32.RegisterClassW.restype = ctypes.c_ushort
            if not user32.RegisterClassW(ctypes.byref(wc)):
                log.error("RegisterClassW 失败 err=%s", ctypes.get_last_error())
                return False
            user32.CreateWindowExW.restype = ctypes.c_void_p
            user32.CreateWindowExW.argtypes = [
                ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ]
            hwnd = user32.CreateWindowExW(
                0, WINDOW_CLASS, "LanCollab Runtime", 0,
                0, 0, 0, 0, None, None, hinstance, None,
            )
            self._hwnd = int(hwnd or 0)
            return self._hwnd != 0
        except Exception:
            log.exception("创建隐藏消息窗口失败")
            return False

    def pump_messages(self) -> None:
        """排空消息队列（主循环每 tick 调用；派发锁屏/电源事件）。"""
        try:
            user32 = ctypes.windll.user32
            user32.PeekMessageW.restype = ctypes.c_int
            user32.PeekMessageW.argtypes = [
                ctypes.POINTER(_MSG), ctypes.c_void_p, ctypes.c_uint,
                ctypes.c_uint, ctypes.c_uint,
            ]
            msg = _MSG()
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            log.exception("消息泵异常（§12：不影响主循环）")

    def activate_existing(self) -> None:
        """第二实例启动时唤起已有实例的窗口（RT-106 验收 2）。"""
        try:
            user32 = ctypes.windll.user32
            user32.FindWindowW.restype = ctypes.c_void_p
            user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
            hwnd = user32.FindWindowW(WINDOW_CLASS, None)
            if hwnd:
                user32.ShowWindow(ctypes.c_void_p(hwnd), SW_RESTORE)
                user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
                log.info("已有实例在运行，已尝试唤起其窗口")
        except Exception:
            log.exception("唤起已有窗口失败")


# --------------------------------------------------------------------------
# 启动：DPI + 提权（§6.4 / §12）
# --------------------------------------------------------------------------

def ensure_elevation(argv: Optional[Sequence[str]] = None) -> Tuple[bool, int]:
    """返回 ``(可继续, 退出码)``。

    §12：每次启动请求管理员权限。已是管理员 → ``(True, 0)``；已拉起提权
    副本 → ``(False, 0)``（本进程退出）；用户拒绝提权 → ``(False, 1)``。
    """
    if win.is_user_admin():
        return True, 0
    relaunched = win.relaunch_as_admin(list(argv) if argv else list(sys.argv))
    if relaunched:
        log.info("已请求提权，本进程退出，由管理员副本接管")
        return False, 0
    log.error("管理员提权被拒绝，按设计退出（§12）")
    return False, 1


# --------------------------------------------------------------------------
# 应用层：§9 主循环
# --------------------------------------------------------------------------

@dataclass
class _Obs:
    """一次观察阶段的结果（供 align/送令/界面消费）。"""

    resolutions: Dict[str, ResolvedWindow] = field(default_factory=dict)
    vision: Dict[str, VisionReading] = field(default_factory=dict)
    states: Dict[str, WindowState] = field(default_factory=dict)
    ready: bool = False
    hint: str = ""


class RuntimeApp:
    """§9 主循环的应用层。依赖可注入（测试用）；UI 通过回调挂接（RT-107）。"""

    def __init__(
        self,
        *,
        store: Optional[RuntimeStore] = None,
        ui: Optional[Any] = None,
        ledger: Optional[Any] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store if store is not None else RuntimeStore()
        self._ui = ui
        self._ledger_override = ledger
        self._clock = clock
        # §9：用户暂停只在当前进程存在，重启/打开项目后默认继续。
        self.paused = False
        self._lock = threading.Lock()          # §9 防重入
        self._running = False
        self._cycle_no = 0
        # 当前项目状态（open_project 填充；close/切换时清空）。
        self._current: Optional[Dict[str, Any]] = None
        self._pstore: Optional[Any] = None
        self._repo_path = ""
        self._task_pool_path = ""
        self._permissions: Dict[str, bool] = {}
        self._bindings: Dict[str, Any] = {}
        self._last_hwnd: Dict[str, int] = {}
        # 账本与人类可读状态缓存（§4.1：human 只在摘要变化/打开/手动刷新时重取）。
        self._facts: Optional[LedgerFacts] = None
        self._human_wanted = True
        self._human_fp = ""
        # 快照/确认/锁屏恢复。
        self._last_snapshot: Optional[GlobalSnapshot] = None
        self._last_ask_keys: set = set()
        self._pending: Optional[Any] = None
        self._lock_resume = False
        self._screen_locked = False
        self._force_cycle = False
        self._scheduler = Scheduler(confirm_timeout_sec=CONFIRM_TIMEOUT_SEC)
        self._analyst: Optional[AnalystClient] = None
        self._observer: Optional[VisionObserver] = None
        self._engine: Optional[InjectionEngine] = None

    # -- 项目生命周期 ---------------------------------------------------------

    @property
    def current_project(self) -> Optional[Dict[str, Any]]:
        return self._current

    def open_project(self, project_id: str) -> bool:
        """§9：切换项目时停止当前观察与送令、丢弃内存确认不补发、
        保存当前项目后加载目标项目；打开后默认继续。"""
        with self._lock:
            self._close_project_locked()
            entry = self.store.find_project_by_id(project_id)
            if not entry:
                log.warning("打开项目失败：未找到 %s", project_id)
                return False
            self._current = entry
            self._pstore = self.store.get_project_store(project_id)
            proj: Dict[str, Any] = {}
            if self._pstore is not None:
                proj = self._pstore.load_project()
                self._bindings = self._load_bindings_locked()
                try:
                    self._scheduler.load_holds(self._pstore.load_holds() or {})
                except Exception:
                    log.exception("加载项目挂起失败（按空处理）")
            self._repo_path = str(proj.get("repo_path") or entry.get("repo_path") or "")
            self._task_pool_path = str(proj.get("task_pool_path") or "")
            self._permissions = dict(proj.get("permissions") or {})
            self._pending = None            # 不按旧确认/旧回执补发
            self._last_hwnd = {}
            self._last_ask_keys = set()
            self._human_wanted = True       # 打开项目时刷新 status --human
            self.paused = False             # §9 打开项目默认继续
            self._scheduler.set_paused(False)
            self._ensure_deps()
            try:
                self.store.save_current_project(project_id)
                self.store.touch_project(project_id)
            except Exception:
                log.exception("保存当前项目失败（不影响运行）")
            log.info("已打开项目 %s（%s）", project_id, self._repo_path)
            return True

    def close_project(self) -> None:
        with self._lock:
            self._close_project_locked()

    def _close_project_locked(self) -> None:
        if self._observer is not None:
            try:
                self._observer.shutdown()
            except Exception:
                log.exception("关闭观察器失败")
        self._observer = None
        self._current = None
        self._pstore = None
        self._repo_path = ""
        self._task_pool_path = ""
        self._permissions = {}
        self._bindings = {}
        self._last_hwnd = {}
        self._facts = None
        self._pending = None
        self._last_snapshot = None
        self._last_ask_keys = set()
        self._human_wanted = True

    # -- 用户控制（RT-107 界面按钮入口） ----------------------------------------

    def set_paused(self, paused: bool) -> None:
        """用户暂停/继续。暂停只挡观察与送令，账本刷新照常（§9）。"""
        with self._lock:
            self.paused = bool(paused)
            self._scheduler.set_paused(self.paused)
        self._emit_pause(self.paused)

    def refresh_human(self) -> None:
        """手动刷新按钮：下个周期重取 ``status --human``（§4.1）。"""
        self._human_wanted = True

    def clear_hold(self, key: str) -> bool:
        """「已处理，允许再试」（§7.4/RT-203）：去掉挂起并恢复调度。"""
        with self._lock:
            cleared_sched = self._scheduler.clear_hold(key)
            cleared_store = False
            if self._pstore is not None:
                try:
                    cleared_store = self._pstore.clear_hold(key)
                except Exception:
                    log.exception("清除挂起存储失败")
            return bool(cleared_sched or cleared_store)

    # -- RT-107/RT-108 界面指令 ---------------------------------------------------

    def _load_bindings_locked(self) -> Dict[str, Any]:
        if self._pstore is None:
            return {}
        try:
            raw = self._pstore.load_bindings() or {}
            return {actor: binding_from_dict(actor, data)
                    for actor, data in raw.items()}
        except Exception:
            log.exception("加载绑定失败（按空处理）")
            return {}

    def reload_bindings(self) -> None:
        """RT-108：校准对话框保存绑定后重载进主循环。"""
        with self._lock:
            self._bindings = self._load_bindings_locked()

    def reload_model_config(self) -> None:
        """模型配置变更后重建分析/观察/送令依赖（下周期生效）。"""
        with self._lock:
            if self._observer is not None:
                try:
                    self._observer.shutdown()
                except Exception:
                    pass
            self._ensure_deps()

    def set_permissions(self, permissions: Dict[str, bool]) -> None:
        """§8.2.3：辅助权限（只影响当前项目）→ project.json。"""
        with self._lock:
            self._permissions = dict(permissions)
            if self._pstore is not None:
                try:
                    self._pstore.save_permissions(self._permissions)
                except Exception:
                    log.exception("保存权限失败")

    def set_auto_send(self, enabled: bool) -> None:
        """控制栏「允许自动送令」开关（RT-107/RT-203）。"""
        merged = dict(self._permissions)
        merged["auto_send"] = bool(enabled)
        self.set_permissions(merged)

    def set_task_pool_path(self, path: str) -> None:
        """RT-107：手动指定 task_pool.py（显式路径优先，RT-004）。"""
        with self._lock:
            self._task_pool_path = str(path)
            try:
                self.store.save_app({"task_pool_path": str(path)})
            except Exception:
                log.exception("保存 task_pool_path 失败")
            self._rebuild_ledger()

    def _rebuild_ledger(self) -> None:
        if self._ledger_override is not None:
            return
        try:
            task_pool = self._task_pool_path or self.store.default_task_pool_path()
            self._ledger = LedgerClient(  # type: ignore[attr-defined]
                self._repo_path,
                self.store.python_executable(),
                task_pool,
            )
        except Exception:
            log.exception("构建账本客户端失败")
            self._ledger = None  # type: ignore[attr-defined]

    def manual_refresh(self) -> None:
        """§11 手动刷新：立即重读账本；未暂停时同时重读窗口（下个周期）。"""
        self._human_wanted = True
        self._force_cycle = True

    def note_session_event(self, kind: str) -> None:
        """锁屏/休眠事件（来自隐藏窗口消息泵）。"""
        if kind == "lock":
            self._screen_locked = True
        elif kind == "unlock":
            self._screen_locked = False
            self._note_lock_resume()
        elif kind == "suspend":
            self._screen_locked = True
        elif kind == "resume":
            self._screen_locked = False
            self._note_lock_resume()

    def _note_lock_resume(self) -> None:
        # §9 步骤 3：恢复后的第一个周期完整观察并刷新 UI，跳过送令。
        self._lock_resume = True
        try:
            self._scheduler.note_lock_resume()
        except Exception:
            log.exception("note_lock_resume 失败（不影响主循环）")

    # -- 依赖装配 ---------------------------------------------------------------

    def _ensure_deps(self) -> None:
        cfg: Dict[str, Any] = {}
        try:
            cfg = self.store.model_config() or {}
        except Exception:
            log.exception("读取模型配置失败（按未配置处理）")
        self._analyst = AnalystClient(
            api_base_url=str(cfg.get("api_base_url") or ""),
            api_key=str(
                cfg.get("api_key") or self.store.load_api_key()
            ),
            vision_model=str(cfg.get("vision_model") or ""),
            explain_model=str(cfg.get("explain_model") or ""),
        )
        self._observer = VisionObserver(self._analyst, save_crops=self._save_crops)
        try:
            self._engine = InjectionEngine(
                platform=Win32Platform(), receipt_sink=self._persist_receipt)
        except Exception:
            log.exception("构建送令引擎失败（本进程送令不可用，§12 兜底）")
            self._engine = None
        self._rebuild_ledger()

    @property
    def _ledger(self) -> Optional[LedgerClient]:
        return getattr(self, "_ledger_client", self._ledger_override)

    @_ledger.setter
    def _ledger(self, value: Optional[LedgerClient]) -> None:
        self._ledger_client = value

    def _save_crops(self, actor: str, crops: Dict[str, Any]) -> None:
        """RT-104：裁剪图落盘到项目 observe 目录（尽力而为）。"""
        if self._pstore is None:
            return
        for name, image in (crops or {}).items():
            if image is None:
                continue
            try:
                path = self._pstore.observe_path(f"{actor}_{name}.png")
                path.parent.mkdir(parents=True, exist_ok=True)
                image.save(path)
            except Exception:
                log.exception("保存裁剪图失败（%s/%s）", actor, name)

    def _persist_receipt(self, receipt: Any) -> None:
        """§5.2：送令回执落盘（ InjectionEngine.receipt_sink 回调）。"""
        if self._pstore is None or receipt is None:
            return
        try:
            payload = receipt if isinstance(receipt, dict) else dataclasses.asdict(receipt)
            self._pstore.append_receipt(payload)
        except Exception:
            log.exception("持久化回执失败")

    # -- §9 主循环 ---------------------------------------------------------------

    def cycle(self) -> None:
        """一个 §9 周期；防重入（上一周期未结束则跳过）。异常不退出进程。"""
        if not self._lock.acquire(blocking=False):
            return
        try:
            self._cycle_once()
        except Exception:
            log.exception("主循环单周期异常（§12：记录后下周期重试）")
            self._emit_notice("主循环异常，已记录日志，下个周期自动重试")
        finally:
            self._lock.release()

    def _cycle_once(self) -> None:
        self._cycle_no += 1
        skip_send = False

        # 步骤 1：未打开项目 → 只显示项目列表，不读账本、不观察窗口。
        if self._current is None:
            self._emit_cycle(None, None, list_only=True)
            return

        # 步骤 2/锁屏：用户暂停或锁屏中 → 只刷账本与界面，不观察不送令。
        if self.paused or self._screen_locked:
            facts = self._read_ledger(want_human=False)
            self._facts = facts
            self._emit_cycle(self._idle_snapshot(facts), facts)
            return

        # 步骤 3：锁屏/休眠恢复后的第一个周期 → 完整观察，跳过送令。
        if self._lock_resume:
            skip_send = True
            self._lock_resume = False

        # 步骤 5（§4.1）：只读协议读账本。
        facts = self._read_ledger(want_human=self._human_wanted)
        self._facts = facts

        # 步骤 4：任务池未初始化 → 只显示登记信息，不调用成员 watch。
        if not facts.initialized:
            self._emit_cycle(
                self._idle_snapshot(facts), facts,
                notice=facts.error or "任务池未初始化：仅显示登记信息",
            )
            return

        # 步骤 6（§4.2）：读取失败/建议截断/snapshot_changed → 本周期不送令。
        if facts.error or facts.send_blocked:
            self._emit_cycle(
                self._idle_snapshot(facts), facts,
                notice=facts.send_block_reason or facts.error or "账本不可用，本周期不送令",
            )
            return

        # 步骤 7：过期挂起清理（§7.4）。
        try:
            for key in self._scheduler.prune_holds(facts):
                if self._pstore is not None:
                    self._pstore.clear_hold(key)
        except Exception:
            log.exception("清理过期挂起失败（不影响主循环）")

        # 步骤 8/10：能力分类 → 观察 → 双态对齐（含调度状态）→ 快照。
        caps = self._capabilities(facts)
        obs = self._observe(facts, caps)
        align = self._scheduler.align(
            facts,
            caps_by_actor=caps,
            resolutions={a: {"state": r.state, "hwnd": r.hwnd, "reason": r.reason}
                         for a, r in obs.resolutions.items()},
            vision_by_actor=obs.vision,
            permissions=self._permissions,
        )
        snapshot = self._scheduler.build_snapshot(
            project_id=str(self._current.get("project_id") or ""),
            repo_path=self._repo_path,
            taken_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            facts=facts,
            members=align.members,
            ask_user=align.ask_user,
            auto_send_enabled=self._auto_send(),
            paused=self.paused,
            window_observation_ready=obs.ready,
            explanation=(self._last_snapshot.explanation if self._last_snapshot else ""),
            explanation_source=(self._last_snapshot.explanation_source
                                if self._last_snapshot else ""),
        )

        # 步骤 9（§8.4）：存在未确认送令 → 只判定，不送新令。
        if self._pending is not None:
            self._check_pending(facts, obs)
            if self._pending is not None:
                skip_send = True

        # 步骤 11：门控 + 至多一个唤醒候选 + 送令。
        if not skip_send:
            self._dispatch_phase(facts, align, obs)

        # 步骤 12：快照实质变化或新增待用户处理 → 说明 + 落盘 + 气泡。
        self._explain_phase(snapshot, align)

        # 步骤 13：刷新界面。
        self._last_snapshot = snapshot
        self._emit_cycle(snapshot, facts)

    # -- 账本 ------------------------------------------------------------------

    def _read_ledger(self, *, want_human: bool) -> LedgerFacts:
        ledger = self._ledger
        if ledger is None:
            return LedgerFacts(
                project=str((self._current or {}).get("repo_path") or self._repo_path),
                error="账本客户端不可用",
            )
        facts = ledger.read_cycle(want_human=want_human, participants=None)
        # §4.1：status --human 只在摘要变化、打开项目或手动刷新时重取。
        try:
            fp = json.dumps(facts.summary or {}, sort_keys=True,
                            ensure_ascii=False, default=str)
        except Exception:
            fp = str(id(facts))
        self._human_wanted = (fp != self._human_fp) or not facts.human_text
        self._human_fp = fp
        return facts

    def _capabilities(self, facts: LedgerFacts) -> Dict[str, Any]:
        caps: Dict[str, Any] = {}
        for actor in (facts.participants or []):
            actor = str(actor)
            binding = self._bindings.get(actor)
            caps[actor] = actor_capabilities(
                actor,
                client_type=(getattr(binding, "client_type", None)
                             if binding is not None else None),
                permissions=self._permissions,
                has_binding=binding is not None,
            )
        return caps

    # -- 观察（§8/§10；模型未配置时不启动） ---------------------------------------

    def _observe(self, facts: LedgerFacts, caps: Dict[str, Any]) -> _Obs:
        obs = _Obs()
        analyst = self._analyst
        obs.ready = bool(analyst is not None and analyst.observation_ready)
        if not obs.ready and analyst is not None:
            obs.hint = analyst.configuration_hint()

        participants = [str(p) for p in (facts.participants or [])]
        if not participants:
            return obs
        # 只观察「已绑定且允许观察」的成员；未绑定/未授权者交给对齐逻辑标注。
        targets = [p for p in participants
                   if p in self._bindings and caps.get(p) is not None
                   and getattr(caps[p], "observable", False)]
        if not targets:
            return obs

        try:
            # §6.3 规则 1：项目路径集 = 主库 + 工作树。resolve_member_windows
            # 需要 ProjectPaths（folder_candidates/matches_full_path），
            # normalize_repo_with_git 只返回主库路径字符串。
            main = normalize_repo_with_git(self._repo_path)
            paths = ProjectPaths(repo_path=main, worktrees=list_worktrees(main))
        except Exception:
            log.exception("解析仓库路径失败（本周期跳过窗口解析）")
            return obs

        try:
            raw = win.filter_target_windows(win.enum_top_windows())
        except Exception:
            log.exception("窗口枚举失败（本周期跳过观察）")
            return obs

        # 候选窗口：按绑定的 client_type 归属到成员（§6.1）。
        windows_by_actor: Dict[str, List[Any]] = {}
        for w in raw:
            ctype = win.identify_client(w)
            if not ctype:
                continue
            for p in targets:
                binding = self._bindings.get(p)
                if binding is not None and getattr(binding, "client_type", None) == ctype:
                    windows_by_actor.setdefault(p, []).append(w)

        resolutions: List[ResolvedWindow] = []
        for p in targets:
            binding = self._bindings.get(p)
            bound = binding is not None
            cands = [
                WindowCandidate(actor=p, hwnd=w.hwnd, title=w.title,
                                full_path=None, folder_name=None, session_title="")
                for w in windows_by_actor.get(p, [])
            ]
            if not cands:
                resolutions.append(ResolvedWindow(
                    actor=p, state=WindowState.ABSENT, reason="未发现客户端窗口"))
                continue
            # 上一周期视觉已给出目录名 → 带上再解析（§6.3 两遍解析）。
            prev = None
            if self._observer is not None and p in self._last_hwnd:
                try:
                    prev = self._observer.latest(p, self._last_hwnd[p])
                except Exception:
                    prev = None
            folder = None
            session = ""
            if prev is not None and getattr(prev, "reading", None) is not None:
                folder = getattr(prev.reading, "current_folder", None) or None
                session = getattr(prev.reading, "session_title", "") or ""
            if folder:
                cands = [dataclasses.replace(c, folder_name=folder, session_title=session)
                         for c in cands]
            rw = resolve_member_windows(p, cands, paths, bound=bound,
                                        other_open_folders=())
            resolutions.append(rw)
            # 视觉未跑/待核对 → 截图并提交后台读取，下周期带目录信息重解析。
            if (rw.state is WindowState.UNKNOWN and rw.hwnd
                    and obs.ready and self._observer is not None):
                self._capture_submit(p, rw.hwnd)

        # 同一 HWND 每周期只服务一个成员（§6.2 规则 4）。
        unique = enforce_unique_hwnd(resolutions)
        obs.resolutions = {rw.actor: rw for rw in unique}
        obs.states = {rw.actor: rw.state for rw in unique}

        # 收取后台视觉结果（§8.4/RT-104：不阻塞主循环）。
        if obs.ready and self._observer is not None:
            for p, rw in list(obs.resolutions.items()):
                if rw.hwnd is None:
                    continue
                self._last_hwnd[p] = rw.hwnd
                record = None
                try:
                    record = (self._observer.poll(p, rw.hwnd)
                              or self._observer.latest(p, rw.hwnd))
                except Exception:
                    log.exception("收取视觉结果失败（%s）", p)
                if record is None or getattr(record, "reading", None) is None:
                    continue
                reading = record.reading
                obs.vision[p] = reading
                # 第二遍解析：拿到目录名后重判（§6.3）。
                if rw.state is WindowState.UNKNOWN and getattr(reading, "current_folder", None):
                    try:
                        cands = [WindowCandidate(
                            actor=p, hwnd=rw.hwnd, title="",
                            full_path=None,
                            folder_name=reading.current_folder,
                            session_title=getattr(reading, "session_title", "") or "")]
                        rw2 = resolve_member_windows(p, cands, paths, bound=True,
                                                     other_open_folders=())
                        obs.resolutions[p] = rw2
                        obs.states[p] = rw2.state
                    except Exception:
                        log.exception("二次窗口解析失败（%s）", p)
        return obs

    def _capture_submit(self, actor: str, hwnd: int) -> None:
        """截图并提交后台视觉读取（权限/黑屏/失败均静默降级）。"""
        if self._observer is None:
            return
        try:
            cap = capture_window(hwnd)
            if not cap.ok or cap.image is None:
                return
            binding = self._bindings.get(actor)
            focus = getattr(binding, "input_focus", None) if binding is not None else None
            if focus is not None:
                fx = float(getattr(focus, "offset_x_ratio", 0.0))
                fyb = float(getattr(focus, "offset_y_from_bottom", 0.0))
            else:
                fx, fyb = DEFAULT_FOCUS_X_RATIO, DEFAULT_FOCUS_Y_FROM_BOTTOM
            crops = self._observer.prepare_and_save(
                actor, cap.image,
                DEFAULT_TITLE_BAR_HEIGHT, fx, fyb, include_tail=True,
            )
            self._observer.submit(actor, hwnd, crops)
        except Exception:
            log.exception("截图/提交视觉读取失败（%s）", actor)

    # -- 送令（§8.2/§8.3） --------------------------------------------------------

    def _auto_send(self) -> bool:
        return bool(self._permissions.get("auto_send", False))

    def _dispatch_phase(self, facts: LedgerFacts, align: Any, obs: _Obs) -> None:
        idle = None
        try:
            idle = win.last_input_idle_seconds()
        except Exception:
            idle = None
        self._scheduler.set_gate_inputs(auto_send_enabled=self._auto_send(),
                                        idle_seconds=idle)
        gate = self._scheduler.global_gate(auto_send_enabled=self._auto_send(),
                                           idle_seconds=idle)
        if not getattr(gate, "allowed", False):
            return  # §9：门槛未过只挡送令，界面照常刷新
        candidate = self._scheduler.select_wake(align.members, facts)
        if candidate is None:
            return
        self._send_wake(candidate, facts, align, obs, idle)

    def _send_wake(self, candidate: Any, facts: LedgerFacts, align: Any,
                   obs: _Obs, idle: Optional[float]) -> None:
        actor = str(getattr(candidate, "actor", ""))
        hwnd = int(getattr(candidate, "hwnd", 0) or 0)
        if not actor or not hwnd or self._engine is None:
            return
        member = next((m for m in align.members if str(m.actor) == actor), None)
        binding = self._bindings.get(actor)
        rect = win.get_window_rect(hwnd) if hwnd else None
        try:
            minimized = bool(win.is_minimized(hwnd))
        except Exception:
            minimized = False
        try:
            foreground = win.get_foreground_hwnd()
        except Exception:
            foreground = 0
        on_screen = bool(rect and win.rect_on_screen(rect))
        state = member.window_state if member is not None else WindowState.UNKNOWN
        vision = getattr(member, "vision", None) if member is not None else None
        send_button = bool(getattr(vision, "composer_visible", False)) if vision else False
        inj_gate = InjectionGate(
            auto_send_enabled=self._auto_send(),
            user_paused=self.paused,
            idle_seconds=idle,
            user_on_window=bool(foreground == hwnd and idle is not None
                                and idle < IDLE_REQUIRED_SECONDS),
            bindable=bool(member is not None and getattr(member, "bindable", False)),
            window_state=state,
            project_matched=bool(state in (WindowState.IDLE, WindowState.AWAITING_USER,
                                           WindowState.BUSY, WindowState.USER_ACTIVE)),
            calibration_on_screen=bool(on_screen and binding is not None),
            send_button_on_screen=send_button,
            window_minimized=minimized,
            restore_window_allowed=bool(self._permissions.get("restore_window", False)),
            pending_confirmation=self._pending is not None,
            send_blocked_by_ledger=bool(facts.send_blocked),
            observation_ready=obs.ready,
        )
        allowed, reason = _check_gate(inj_gate)
        if not allowed:
            self._emit_notice(f"送令被门控拦截：{reason}")
            return
        # §6.4：点击坐标由校准偏移 × 当前窗口矩形换算（绑定只存相对量）。
        focus = getattr(binding, "input_focus", None) if binding is not None else None
        ox = float(getattr(focus, "offset_x_ratio", 0.0)) if focus is not None else 0.0
        oyb = float(getattr(focus, "offset_y_from_bottom", 0.0)) if focus is not None else 0.0
        if rect:
            click_x = int(round(rect[0] + ox * (rect[2] - rect[0])))
            click_y = int(round(rect[3] - oyb))
        else:
            click_x = click_y = 0
        target = InjectionTarget(
            actor=actor,
            hwnd=hwnd,
            wake_type=str(getattr(candidate, "wake_type", "") or ""),
            target_task_ids=list(getattr(candidate, "target_task_ids", []) or []),
            click_x=click_x,
            click_y=click_y,
            submit_shortcut=(str(getattr(binding, "submit_shortcut", "enter") or "enter")
                             if binding is not None else "enter"),
            window_rect=rect,
        )
        receipt_id = uuid.uuid4().hex
        outcome = self._engine.send(target, inj_gate, receipt_id=receipt_id)
        if not getattr(outcome, "allowed_by_gate", False):
            self._emit_notice(f"送令被拦截：{getattr(outcome, 'gate_reason', '')}")
            return
        if getattr(outcome, "aborted_by_user", False):
            # §12：送令被打断、用户抢回前台 → 用户暂停，等用户点「继续」。
            try:
                self._scheduler.on_send_aborted()
            except Exception:
                log.exception("on_send_aborted 失败")
            self.paused = True
            self._scheduler.set_paused(True)
            self._emit_pause(True)
            self._emit_notice("送令被打断（用户回到窗口），已进入暂停；点「继续」恢复")
            return
        self._pending = self._scheduler.begin_confirmation(
            candidate, facts, receipt_id)
        self._emit_notice(
            f"已向 {actor} 发送唤醒令（{getattr(candidate, 'wake_type', '')}），"
            f"进入 {CONFIRM_TIMEOUT_SEC:.0f}s 确认")

    def _check_pending(self, facts: LedgerFacts, obs: _Obs) -> None:
        """§8.4：确认判定。effective=生效；timeout=写挂起等用户处理。"""
        try:
            check = self._scheduler.check_confirmation(
                facts, window_states=dict(obs.states))
        except Exception:
            log.exception("确认判定失败（保持等待）")
            return
        status = str(getattr(check, "status", ""))
        if status == "effective" or status == "none":
            self._pending = None
            if status == "effective":
                self._emit_notice("唤醒令已确认生效")
            return
        if status == "timeout":
            try:
                hold = self._scheduler.on_confirmation_timeout(facts)
            except Exception:
                log.exception("写确认超时挂起失败")
                hold = None
            self._pending = None
            if hold is not None:
                key = str(getattr(hold, "task_id", "") or ARCHITECT_BATCH_HOLD_KEY)
                if self._pstore is not None:
                    try:
                        self._pstore.add_hold(key, hold)
                    except Exception:
                        log.exception("持久化挂起失败")
                self._emit_notice(
                    f"{getattr(hold, 'actor', '')} 唤醒超时未生效，已加入等待处理；"
                    "处理后可点「允许再试」")
            return
        # 其余状态（active 等）：继续等待，本周期不送新令。

    # -- 说明与气泡（§10.2/步骤 12） ------------------------------------------------

    def _explain_phase(self, snapshot: GlobalSnapshot, align: Any) -> None:
        ask_keys = _ask_user_keys(align.ask_user)
        new_items = [item for item in align.ask_user if _ask_key(item) not in self._last_ask_keys]
        self._last_ask_keys = ask_keys
        changed = False
        try:
            changed = bool(self._scheduler.snapshot_changed(snapshot))
        except Exception:
            changed = True
        if not (changed or new_items):
            return
        text, source = "", "fact-summary"
        try:
            if self._analyst is not None and self._analyst.explanation_ready:
                text, source = self._analyst.explain(snapshot)
            else:
                text = fact_summary(snapshot)
                source = "fact-summary"
                hint = (self._analyst.configuration_hint()
                        if self._analyst is not None else "模型未配置")
                if hint:
                    text = f"{text}\n（模型分析暂不可用：{hint}）"
        except Exception:
            log.exception("生成进度说明失败（回退事实摘要）")
            text = fact_summary(snapshot)
            source = "fact-summary"
        snapshot.explanation = text
        snapshot.explanation_source = source
        if self._pstore is not None:
            try:
                # 传对象本体而非 dataclasses.asdict 展开：to_dict() 会剥离成员
                # hwnd（§6.2 规则 7），asdict 会把 HWND 写进 last-snapshot.json。
                self._pstore.save_snapshot(snapshot)
            except Exception:
                log.exception("保存快照失败")
        for item in new_items:
            self._emit_notice(f"待用户处理：{_ask_text(item)}")

    def _idle_snapshot(self, facts: LedgerFacts) -> GlobalSnapshot:
        """暂停/未初始化/账本异常时的最小快照（只刷界面，不观察不送令）。"""
        try:
            return self._scheduler.build_snapshot(
                project_id=str((self._current or {}).get("project_id") or ""),
                repo_path=self._repo_path,
                taken_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                facts=facts,
                members=[],
                ask_user=[],
                auto_send_enabled=self._auto_send(),
                paused=self.paused,
                window_observation_ready=False,
                explanation=(self._last_snapshot.explanation if self._last_snapshot else ""),
                explanation_source=(self._last_snapshot.explanation_source
                                    if self._last_snapshot else ""),
            )
        except Exception:
            log.exception("构建最小快照失败")
            return GlobalSnapshot(
                project_id=str((self._current or {}).get("project_id") or ""),
                repo_path=self._repo_path,
                initialized=bool(facts.initialized),
                ledger=facts,
                ledger_error=facts.error,
                paused=self.paused,
            )

    # -- 运行 ---------------------------------------------------------------------

    def run_forever(self, instance: Optional[Win32Instance] = None) -> int:
        """主循环：每 tick 泵消息，按周期执行 §9。停止由 UI/信号触发 ``stop``。"""
        self._running = True
        interval = self._poll_interval()
        next_tick = self._clock()
        while self._running:
            now = self._clock()
            wait = max(0.0, min(next_tick - now, 0.25))
            if wait > 0:
                time.sleep(wait)
            if instance is not None:
                instance.pump_messages()
            if self._clock() >= next_tick or self._force_cycle:
                self._force_cycle = False
                self.cycle()
                next_tick = self._clock() + interval
        if instance is not None:
            instance.release()
        return 0

    def stop(self) -> None:
        self._running = False

    def _poll_interval(self) -> float:
        try:
            value = float((self.store.load_app() or {}).get("poll_interval_sec")
                          or CYCLE_SECONDS)
        except Exception:
            value = CYCLE_SECONDS
        return min(max(value, 1.0), 300.0)

    # -- UI 回调（RT-107 挂接；异常不影响主循环，§12） -------------------------------

    def set_ui(self, ui: Any) -> None:
        """RT-107：构造后挂接 UI 桥（main() 中 Qt 晚于 app 构建）。"""
        self._ui = ui

    def _emit_cycle(self, snapshot: Optional[GlobalSnapshot],
                    facts: Optional[LedgerFacts], *,
                    list_only: bool = False, notice: str = "") -> None:
        if notice:
            self._emit_notice(notice)
        if self._ui is None:
            log.debug("cycle#%d list_only=%s members=%s", self._cycle_no, list_only,
                      len(getattr(snapshot, "members", []) or []) if snapshot else 0)
            return
        try:
            self._ui.on_cycle(snapshot, facts, list_only=list_only)
        except Exception:
            log.exception("界面回调 on_cycle 异常（§12：不影响主循环）")

    def _emit_notice(self, text: str) -> None:
        log.info(text)
        if self._ui is None:
            return
        hook = getattr(self._ui, "on_notice", None)
        if hook is None:
            return
        try:
            hook(text)
        except Exception:
            log.exception("界面回调 on_notice 异常（§12：不影响主循环）")

    def _emit_pause(self, paused: bool) -> None:
        if self._ui is None:
            return
        hook = getattr(self._ui, "on_pause", None)
        if hook is None:
            return
        try:
            hook(paused)
        except Exception:
            log.exception("界面回调 on_pause 异常（§12：不影响主循环）")


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------

def _check_gate(gate: InjectionGate) -> Tuple[bool, str]:
    from .inject import check_injection_gate
    try:
        return check_injection_gate(gate)
    except Exception:
        log.exception("门控判定异常（保守拦截）")
        return False, "门控判定异常"


def _ask_key(item: Any) -> str:
    return "%s|%s|%s" % (getattr(item, "actor", ""), getattr(item, "kind", ""),
                         getattr(item, "task_id", ""))


def _ask_user_keys(items: Sequence[Any]) -> set:
    return {_ask_key(item) for item in (items or [])}


def _ask_text(item: Any) -> str:
    text = str(getattr(item, "text", "") or "")
    actor = str(getattr(item, "actor", "") or "")
    return f"[{actor}] {text}" if actor else text


# --------------------------------------------------------------------------
# 进程入口（RT-106）
# --------------------------------------------------------------------------

def _setup_logging(store: Optional[RuntimeStore] = None) -> None:
    handlers: List[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    try:
        root = Path(getattr(store, "root", "") or "")
        if str(root):
            log_file = root / "runtime.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)
            handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    except Exception:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


def _apply_data_dir_override(argv: Optional[Sequence[str]]) -> None:
    """``--data-dir <path>`` 写入 ``LANCOLLAB_DATA_DIR``，覆盖默认数据根目录。

    提权副本会继承 argv（``relaunch_as_admin`` 原样传参），故单次覆盖同样生效；
    安装器则改写用户级环境变量，两者互不冲突。
    """
    args = list(argv) if argv is not None else list(sys.argv[1:])
    value = ""
    for i, item in enumerate(args):
        if item == "--data-dir" and i + 1 < len(args):
            value = args[i + 1]
            break
        if item.startswith("--data-dir="):
            value = item.split("=", 1)[1]
            break
    if value.strip():
        os.environ["LANCOLLAB_DATA_DIR"] = str(Path(value).expanduser().resolve())


def main(argv: Optional[Sequence[str]] = None) -> int:
    _apply_data_dir_override(argv)           # --data-dir → 环境变量（须先于 RuntimeStore）
    win.set_process_dpi_awareness()          # §6.4：启动第一行
    store = RuntimeStore()
    _setup_logging(store)
    # §12：每次启动请求管理员权限；被拒绝则退出。
    ok, code = ensure_elevation(argv)
    if not ok:
        return code
    instance = Win32Instance(on_session_event=lambda kind: _app_ref[0]
                             and _app_ref[0].note_session_event(kind))
    if not instance.acquire():
        instance.activate_existing()
        return 0
    app = RuntimeApp(store=store)
    _app_ref[0] = app
    try:
        return _run_with_ui(app, instance)
    finally:
        _app_ref[0] = None
        instance.release()


def _run_with_ui(app: RuntimeApp, instance: Win32Instance) -> int:
    """RT-107：PySide6 主窗口 + 托盘 + 工作线程主循环。

    PySide6 不可用时退回 headless 主循环（仅日志，无界面）。
    """
    try:
        from PySide6.QtCore import QThread
        from PySide6.QtWidgets import QApplication
        from .ui.adapter import UiBridge
        from .ui.main_window import MainWindow
        from .ui.tray import TrayController
    except ImportError:
        log.warning("PySide6 不可用，退回 headless 主循环（RT-107 需要 PySide6）")
        return app.run_forever(None)

    qt = QApplication.instance() or QApplication(sys.argv[:1])
    qt.setQuitOnLastWindowClosed(False)  # §11：关闭主窗口收到托盘，进程继续
    bridge = UiBridge()
    app.set_ui(bridge)  # 工作线程的周期回调 → 信号 → 主线程界面
    tray = TrayController()
    window = MainWindow(app, bridge, tray)
    tray.show()

    class _Worker(QThread):
        """主循环工作线程：隐藏消息窗口归本线程创建与泵送（同线程约束）。"""

        def run(self) -> None:  # pragma: no cover - 运行期线程
            instance.create_window()
            app.run_forever(instance)

    worker = _Worker()
    tray.quit_requested.connect(lambda: _quit(app, qt))
    window.show()
    worker.start()
    result = qt.exec()
    app.stop()
    if not worker.wait(20000):
        log.warning("主循环线程未在 20s 内退出")
    return int(result or 0)


def _quit(app: RuntimeApp, qt: Any) -> None:
    app.stop()
    qt.quit()


_app_ref: List[Optional[RuntimeApp]] = [None]


if __name__ == "__main__":
    sys.exit(main())