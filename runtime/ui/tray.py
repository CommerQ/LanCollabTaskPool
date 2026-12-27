"""系统托盘（§11，RT-107/RT-203）：暂停/继续/退出菜单 + 新待发气泡。

关闭主窗口默认收到托盘，进程继续运行；新增待用户处理事项时发气泡提醒。
"""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QObject, QPoint, QRect, QRectF, Signal, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon


def make_app_icon() -> QIcon:
    """程序化图标（仓库不带 .ico 资产）：蓝底白字 LC。"""
    pix = QPixmap(32, 32)
    pix.fill(QColor("#2d6cdf"))
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(QPen(QColor("white")))
    font = QFont("Segoe UI", 13, QFont.Bold)
    painter.setFont(font)
    painter.drawText(QRectF(0, 0, 32, 32), Qt.AlignCenter, "LC")
    painter.end()
    return QIcon(pix)


class TrayController(QObject):
    """托盘控制：信号回主窗口；``notify`` 供新待办气泡。"""

    show_main = Signal()
    pause_requested = Signal()
    resume_requested = Signal()
    quit_requested = Signal()

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._paused = False
        self.tray = QSystemTrayIcon(parent) if parent else QSystemTrayIcon()
        self.tray.setIcon(make_app_icon())
        self.tray.setToolTip("LanCollab Runtime")
        self.menu = QMenu()
        self._act_show = self.menu.addAction("显示主窗口")
        self._act_show.triggered.connect(self.show_main.emit)
        self._act_pause = self.menu.addAction("暂停")
        self._act_pause.triggered.connect(self.pause_requested.emit)
        self._act_resume = self.menu.addAction("继续")
        self._act_resume.triggered.connect(self.resume_requested.emit)
        self.menu.addSeparator()
        self._act_quit = self.menu.addAction("退出")
        self._act_quit.triggered.connect(self.quit_requested.emit)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._on_activated)
        self._sync_menu()

    # -- 状态 ------------------------------------------------------------------

    def set_paused(self, paused: bool) -> None:
        self._paused = bool(paused)
        self._sync_menu()
        self.tray.setToolTip(
            "LanCollab Runtime（已暂停）" if self._paused else "LanCollab Runtime")

    def _sync_menu(self) -> None:
        self._act_pause.setVisible(not self._paused)
        self._act_resume.setVisible(self._paused)

    def notify(self, title: str, text: str,
               kind: QSystemTrayIcon.MessageIcon = QSystemTrayIcon.Warning) -> None:
        """新增待用户处理事项 → 气泡（§11）。"""
        if self.tray.isVisible():
            self.tray.showMessage(title, text, kind, 6000)

    # -- 生命周期 ---------------------------------------------------------------

    def show(self) -> None:
        self.tray.show()

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.show_main.emit()