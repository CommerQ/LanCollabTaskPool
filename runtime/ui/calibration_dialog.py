"""交互式窗口绑定与坐标校准向导（§6.4，RT-108）。

流程（design.md 6.4）：

1. 选择成员与客户端类型（自定义成员必须先指定客户端）。
2. 枚举候选窗口（§6.1 识别规则）；同一窗口开着多个项目时，
   必须先在客户端选中当前会话，再确认绑定。
3. 运行时把目标窗口置于前台，提示用户左键点击窗口中间会话栏底部
   输入框内部空白处；ESC 取消。临时 WH_MOUSE_LL 钩子捕获点击，
   校验落在目标窗口客户区内，否则提示重新选择。
4. 保存 ``offset_x_ratio = (click_x - rect.left)/rect.width`` 与
   ``offset_y_from_bottom = rect.bottom - click_y``，连同完整项目路径、
   进程名、客户端类型、标题提示、提交快捷键写入绑定（键 = 成员登记名，
   区分大小写；**不写 HWND**）。

绑定必须完成校准点击才会落盘——未完成时保持「未完成绑定」状态。
"""
from __future__ import annotations

import ctypes
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QRadioButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import windows as win
from ..snapshot import ClientType, InputFocus, ParticipantBinding

WH_MOUSE_LL = 14
WM_LBUTTONDOWN = 0x0202
VK_ESCAPE = 0x1B
HWND_TOPMOST = -1
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010

_MOUSEPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class CalibrationDialog(QDialog):
    """绑定与坐标校准向导。``on_saved`` 在保存成功后回调（actor）。"""

    def __init__(self, app: Any, participants: List[str],
                 repo_path: str = "", on_saved: Optional[Callable[[str], None]] = None,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("绑定与坐标校准（§6.4）")
        self.setMinimumWidth(560)
        self._app = app
        self._repo_path = repo_path
        self._on_saved = on_saved
        self._participants = [str(p) for p in (participants or [])]
        self._candidates: List[Any] = []
        self._hwnd = 0
        self._click_point: Optional[Tuple[int, int]] = None
        self._hook = None
        self._mouseproc: Optional[_MOUSEPROC] = None
        self._offsets: Optional[Tuple[float, float]] = None

        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_member_page())
        self.stack.addWidget(self._build_window_page())
        self.stack.addWidget(self._build_calibrate_page())
        self.stack.addWidget(self._build_confirm_page())

        self._poll = QTimer(self)
        self._poll.setInterval(60)
        self._poll.timeout.connect(self._poll_tick)

        self.btn_back = QPushButton("上一步")
        self.btn_back.clicked.connect(self._go_back)
        self.btn_next = QPushButton("下一步")
        self.btn_next.clicked.connect(self._go_next)
        layout = QVBoxLayout(self)
        layout.addWidget(self.stack)
        # 导航按钮行：上一步 / 下一步
        nav_row = QWidget()
        hb = QHBoxLayout(nav_row)
        hb.setContentsMargins(0, 4, 0, 0)
        hb.addWidget(self.btn_back)
        hb.addStretch(1)
        hb.addWidget(self.btn_next)
        layout.addWidget(nav_row)

    # -- 页面构建 ---------------------------------------------------------------

    def _build_member_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(QLabel("第 1 步：选择成员与客户端类型"))
        form = QWidget()
        from PySide6.QtWidgets import QFormLayout
        f = QFormLayout(form)
        self.actor_combo = QComboBox()
        if self._participants:
            self.actor_combo.addItems(self._participants)
        else:
            self.actor_combo.addItem("（无成员：请先打开项目）")
        self.client_combo = QComboBox()
        for member in ClientType:
            if member.value != ClientType.NONE.value:
                self.client_combo.addItem(member.value, member.value)
        f.addRow("成员（登记名，区分大小写）", self.actor_combo)
        f.addRow("客户端类型", self.client_combo)
        layout.addWidget(form)
        layout.addWidget(QLabel("自定义成员必须先指定客户端类型；窗口枚举按 §6.1 识别规则过滤。"))
        return page

    def _build_window_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(QLabel("第 2 步：选择该成员的候选窗口"))
        self.window_list = QListWidget()
        layout.addWidget(self.window_list)
        self.window_hint = QLabel("")
        self.window_hint.setWordWrap(True)
        layout.addWidget(self.window_hint)
        return page

    def _build_calibrate_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.calib_label = QLabel("第 3 步：校准点击")
        layout.addWidget(self.calib_label)
        self.calib_status = QLabel("")
        self.calib_status.setWordWrap(True)
        layout.addWidget(self.calib_status)
        return page

    def _build_confirm_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(QLabel("第 4 步：提交快捷键与确认"))
        self.shortcut_group = QButtonGroup(self)
        self.rb_enter = QRadioButton("Enter（默认）")
        self.rb_ctrl_enter = QRadioButton("Ctrl+Enter")
        self.rb_enter.setChecked(True)
        self.shortcut_group.addButton(self.rb_enter)
        self.shortcut_group.addButton(self.rb_ctrl_enter)
        layout.addWidget(self.rb_enter)
        layout.addWidget(self.rb_ctrl_enter)
        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.summary)
        self.btn_save = QPushButton("保存绑定")
        self.btn_save.clicked.connect(self._save_binding)
        layout.addWidget(self.btn_save)
        return page

    # -- 导航 --------------------------------------------------------------------

    def _go_back(self) -> None:
        idx = self.stack.currentIndex()
        if idx == 2:
            self._teardown_hook()
        if idx > 0:
            self.stack.setCurrentIndex(idx - 1)

    def _go_next(self) -> None:
        idx = self.stack.currentIndex()
        if idx == 0:
            self._fill_candidates()
            self.stack.setCurrentIndex(1)
        elif idx == 1:
            item = self.window_list.currentItem()
            if item is None:
                self.window_hint.setText("请先选择一个候选窗口。")
                return
            self._hwnd = int(item.data(Qt.UserRole) or 0)
            if not self._hwnd:
                return
            self._bring_to_front(self._hwnd)
            self._setup_hook()
            self._click_point = None
            self.calib_status.setText(
                "已把目标窗口置于前台。请点击窗口中间会话栏底部输入框内部空白处；"
                "按 ESC 取消。")
            self._poll.start()
            self.stack.setCurrentIndex(2)
        elif idx == 2:
            if self._offsets is None:
                self.calib_status.setText("尚未完成校准点击：请点击输入框内部空白处（ESC 取消）。")
                return
            self._fill_summary()
            self.stack.setCurrentIndex(3)

    # -- 候选窗口 ------------------------------------------------------------------

    def _fill_candidates(self) -> None:
        client = str(self.client_combo.currentData() or "")
        self.window_list.clear()
        self._candidates = []
        try:
            raw = win.filter_target_windows(win.enum_top_windows())
        except Exception:
            raw = []
        for w in raw:
            try:
                ctype = win.identify_client(w)
            except Exception:
                ctype = None
            if ctype and client and ctype != client:
                continue
            self._candidates.append(w)
            item = QListWidgetItem(f"{w.title}  [{w.process_name} pid={w.pid}]")
            item.setData(Qt.UserRole, int(w.hwnd))
            self.window_list.addItem(item)
        if not self._candidates:
            self.window_hint.setText(
                f"未发现客户端类型 {client or '?'} 的候选窗口。请确认客户端已打开。")
        else:
            self.window_hint.setText(
                "提示：若该窗口同时开着多个项目，请先在客户端选中当前会话，"
                "再确认绑定（运行时会按视觉目录与会话文本重判归属）。")

    # -- 前台 + 全局鼠标钩子 ----------------------------------------------------------

    def _bring_to_front(self, hwnd: int) -> None:
        try:
            user32 = ctypes.windll.user32
            if win.is_minimized(hwnd):
                user32.ShowWindow(ctypes.c_void_p(hwnd), 9)  # SW_RESTORE
            user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
            user32.SetWindowPos(ctypes.c_void_p(hwnd), HWND_TOPMOST,
                                0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        except Exception:
            pass

    def _setup_hook(self) -> None:
        user32 = ctypes.windll.user32

        def proc(nCode, wParam, lParam):  # pragma: no cover - 原生回调
            try:
                if nCode >= 0 and int(wParam) == WM_LBUTTONDOWN:
                    pt = _POINT()
                    user32.GetCursorPos(ctypes.byref(pt))
                    self._click_point = (int(pt.x), int(pt.y))
            except Exception:
                pass
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        self._mouseproc = _MOUSEPROC(proc)
        kernel32 = ctypes.windll.kernel32
        kernel32.GetModuleHandleW.restype = ctypes.c_void_p
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.SetWindowsHookExW.argtypes = [
            ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
        self._hook = user32.SetWindowsHookExW(
            WH_MOUSE_LL, self._mouseproc, kernel32.GetModuleHandleW(None), 0)

    def _teardown_hook(self) -> None:
        self._poll.stop()
        if self._hook:
            try:
                ctypes.windll.user32.UnhookWindowsHookEx(self._hook)
            except Exception:
                pass
            self._hook = None
        self._mouseproc = None

    def _poll_tick(self) -> None:
        # ESC 取消（§6.4 第 2 步）
        try:
            if bool(ctypes.windll.user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000):
                self._teardown_hook()
                self.calib_status.setText("已取消校准点击（ESC）。")
                self.stack.setCurrentIndex(0)
                return
        except Exception:
            pass
        point = self._click_point
        if point is None:
            return
        self._click_point = None
        inside, client_rect = self._in_client_area(self._hwnd, point)
        if not inside or client_rect is None:
            self.calib_status.setText(
                "点击不在目标窗口客户区内——请重新点击输入框内部空白处。")
            return
        rect = win.get_window_rect(self._hwnd)
        if not rect:
            self.calib_status.setText("无法读取窗口矩形，请重试。")
            return
        left, _top, right, bottom = rect
        width = max(1, right - left)
        offset_x_ratio = (point[0] - left) / width
        offset_y_from_bottom = bottom - point[1]
        self._offsets = (offset_x_ratio, float(offset_y_from_bottom))
        self._teardown_hook()
        self.calib_status.setText(
            f"已捕获校准点击：offset_x_ratio={offset_x_ratio:.4f}，"
            f"offset_y_from_bottom={offset_y_from_bottom:.0f}px。点「下一步」确认。")

    @staticmethod
    def _in_client_area(hwnd: int, point: Tuple[int, int]) -> Tuple[bool, Optional[_RECT]]:
        """校验点击落在目标窗口客户区内（§6.4 第 3 步）。"""
        try:
            user32 = ctypes.windll.user32
            rect = _RECT()
            user32.GetClientRect(ctypes.c_void_p(hwnd), ctypes.byref(rect))
            tl = _POINT(rect.left, rect.top)
            br = _POINT(rect.right, rect.bottom)
            user32.ClientToScreen(ctypes.c_void_p(hwnd), ctypes.byref(tl))
            user32.ClientToScreen(ctypes.c_void_p(hwnd), ctypes.byref(br))
            inside = (tl.x <= point[0] <= br.x) and (tl.y <= point[1] <= br.y)
            return inside, rect
        except Exception:
            return False, None

    # -- 保存 ------------------------------------------------------------------------

    def _fill_summary(self) -> None:
        actor = self.actor_combo.currentText()
        client = str(self.client_combo.currentData() or "")
        title = ""
        process = ""
        for w in self._candidates:
            if int(w.hwnd) == self._hwnd:
                title, process = w.title, w.process_name
                break
        ox, oyb = self._offsets or (0.0, 0.0)
        self.summary.setText(
            f"成员：{actor}\n客户端：{client}\n窗口：{title}\n"
            f"项目路径：{self._repo_path}\n"
            f"校准：offset_x_ratio={ox:.4f}，offset_y_from_bottom={oyb:.0f}px\n"
            f"提交快捷键：{'Ctrl+Enter' if self.rb_ctrl_enter.isChecked() else 'Enter'}")

    def _save_binding(self) -> None:
        actor = self.actor_combo.currentText().strip()
        if not actor:
            return
        if self._offsets is None:
            # §6.4 规则 4：第一期绑定也必须完成校准点击。
            self.calib_status.setText("未完成校准点击，绑定未保存。")
            return
        pstore = getattr(self._app, "_pstore", None)
        if pstore is None:
            return
        ox, oyb = self._offsets
        process = ""
        title = ""
        for w in self._candidates:
            if int(w.hwnd) == self._hwnd:
                process, title = w.process_name, w.title
                break
        binding = ParticipantBinding(
            client_type=str(self.client_combo.currentData() or ClientType.NONE.value),
            process_name=process,
            confirmed_project_path=self._repo_path,
            title_hint=title,
            session_hint="",
            input_focus=InputFocus(
                mode="relative_click",
                offset_x_ratio=round(ox, 6),
                offset_y_from_bottom=round(oyb, 1),
            ),
            idle_signature=None,  # §6.4 规则 6：第一期不采样
            submit_shortcut=("ctrl+enter" if self.rb_ctrl_enter.isChecked() else "enter"),
            confirmed_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
        )
        try:
            pstore.upsert_binding(actor, binding.to_dict())
        except Exception:
            self.summary.setText("保存绑定失败：写入 bindings.json 出错。")
            return
        try:
            self._app.reload_bindings()
        except Exception:
            pass
        if self._on_saved is not None:
            self._on_saved(actor)
        self.accept()

    def reject(self) -> None:
        self._teardown_hook()
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._teardown_hook()
        super().closeEvent(event)