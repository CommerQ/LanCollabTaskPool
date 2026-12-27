"""UiBridge：RuntimeApp 的 UI 回调协议 → Qt 信号（RT-107）。

RuntimeApp 的 ``on_cycle`` / ``on_notice`` / ``on_pause`` 由**工作线程**
调用；Qt 信号在跨线程连接时自动走队列投递，界面槽函数只会在主线程执行。
"""
from __future__ import annotations

from typing import Any, Optional

from PySide6.QtCore import QObject, Signal


class UiBridge(QObject):
    """实现 RuntimeApp 期望的 UI 协议，把回调转成线程安全信号。"""

    # snapshot: Optional[GlobalSnapshot], facts: Optional[LedgerFacts], list_only: bool
    cycle_ready = Signal(object, object, bool)
    notice = Signal(str)
    pause_changed = Signal(bool)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)

    # -- RuntimeApp UI 协议（工作线程调用） ------------------------------------

    def on_cycle(self, snapshot: Any, facts: Any, *, list_only: bool = False) -> None:
        self.cycle_ready.emit(snapshot, facts, bool(list_only))

    def on_notice(self, text: str) -> None:
        self.notice.emit(str(text))

    def on_pause(self, paused: bool) -> None:
        self.pause_changed.emit(bool(paused))