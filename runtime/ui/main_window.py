"""单页六分区主窗口（design.md §11，RT-107 / RT-203 / RT-301）。

固定布局（不随内容换行漂移）：

- 左    = 项目管理列表（添加/打开/移除；尚未初始化标注）
- 顶    = 控制栏（项目管理 / 指定 task_pool.py / 模型配置 / 绑定与坐标校准 /
  手动刷新 ｜ 允许自动送令 ｜ 暂停/继续 ｜ 辅助权限）+ 底部状态栏
- 上中  = 阶段结论区（``status --human`` 原样文本 + 摘要未关闭/已完成计数 +
  CLI 失败时原样错误文本，不展示推测状态）
- 中    = 成员状态矩阵（登记名/角色/客户端类型/绑定窗口/可观察/可绑定/
  窗口状态/账本状态 + ``watch.text``/``wait``/``allowed``/未送令原因）
- 下中  = 队列概览（待领取/进行中/待复核 + ``--next`` 跳过项及原因）
- 右    = 待用户处理事项（置顶，每项「已处理，允许再试」）+ 进度说明 +
  成员最新局部截图与读解字段

主窗口关闭默认收到托盘，进程继续运行（§11）；退出走托盘菜单。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStatusBar,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .. import windows as win
from .calibration_dialog import CalibrationDialog
from .project_dialog import ProjectInfoWidget, pick_repo_folder, pick_task_pool_script
from .settings_dialog import ModelConfigDialog, PermissionsDialog
from .tray import TrayController

log = logging.getLogger("lancollab.ui")

MEMBER_COLUMNS = [
    "登记名", "角色", "客户端类型", "绑定窗口", "可观察", "可绑定",
    "窗口状态", "账本状态", "watch.text", "wait", "allowed", "原因",
]


def _fmt_bool(value: Any) -> str:
    return "✓" if value else "✗"


class MainWindow(QMainWindow):
    """§11 主窗口。``app`` 由工作线程驱动周期；本窗口只消费信号与发起指令。"""

    def __init__(self, app: Any, bridge: Any, tray: TrayController) -> None:
        super().__init__()
        self._app = app
        self._bridge = bridge
        self._tray = tray
        self.setWindowTitle("LanCollab Runtime")
        self.resize(1440, 900)
        self.setAcceptDrops(False)

        self._build_control_bar()
        self._build_body()
        self._build_status_bar()

        bridge.cycle_ready.connect(self._on_cycle)
        bridge.notice.connect(self._on_notice)
        bridge.pause_changed.connect(self._on_pause)
        tray.show_main.connect(self._show_main)
        tray.pause_requested.connect(lambda: self._app.set_paused(True))
        tray.resume_requested.connect(lambda: self._app.set_paused(False))

        self._refresh_projects()
        self._sync_auto_send_label()

    # -- 构建 ------------------------------------------------------------------

    def _build_control_bar(self) -> None:
        bar = QWidget()
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(6, 4, 6, 4)
        self.btn_projects = QPushButton("项目管理")
        self.btn_task_pool = QPushButton("指定 task_pool.py")
        self.btn_model = QPushButton("模型配置")
        self.btn_calibrate = QPushButton("绑定与坐标校准")
        self.btn_refresh = QPushButton("手动刷新")
        self.btn_auto_send = QPushButton("允许自动送令: 关")
        self.btn_auto_send.setCheckable(True)
        self.btn_pause = QPushButton("暂停")
        self.btn_permissions = QPushButton("辅助权限")
        for button in (self.btn_projects, self.btn_task_pool, self.btn_model,
                       self.btn_calibrate, self.btn_refresh, self.btn_auto_send,
                       self.btn_pause, self.btn_permissions):
            layout.addWidget(button)
        layout.addStretch(1)
        self.btn_projects.clicked.connect(self._on_manage_projects)
        self.btn_task_pool.clicked.connect(self._on_task_pool)
        self.btn_model.clicked.connect(self._on_model_config)
        self.btn_calibrate.clicked.connect(self._on_calibrate)
        self.btn_refresh.clicked.connect(self._on_manual_refresh)
        self.btn_auto_send.toggled.connect(self._on_auto_send)
        self.btn_pause.clicked.connect(self._on_pause_button)
        self.btn_permissions.clicked.connect(self._on_permissions)
        self._control_bar = bar

    def _build_body(self) -> None:
        central = QWidget()
        grid = QGridLayout(central)
        grid.setContentsMargins(6, 2, 6, 2)
        grid.addWidget(self._control_bar, 0, 0, 1, 4)
        grid.addWidget(self._build_project_panel(), 1, 0, 3, 1)
        grid.addWidget(self._build_conclusion_panel(), 1, 1, 1, 2)
        grid.addWidget(self._build_member_panel(), 2, 1, 1, 2)
        grid.addWidget(self._build_queue_panel(), 3, 1, 1, 2)
        grid.addWidget(self._build_right_panel(), 1, 3, 3, 1)
        grid.setColumnStretch(1, 3)
        grid.setColumnStretch(2, 3)
        grid.setColumnStretch(3, 2)
        grid.setRowStretch(2, 3)
        self.setCentralWidget(central)

    def _build_project_panel(self) -> QWidget:
        box = QGroupBox("项目管理")
        layout = QVBoxLayout(box)
        self.project_list = QListWidget()
        self.project_list.itemActivated.connect(self._on_open_project_item)
        layout.addWidget(self.project_list, 1)
        self.project_info = ProjectInfoWidget()
        layout.addWidget(self.project_info)
        row = QHBoxLayout()
        self.btn_add_project = QPushButton("添加项目")
        self.btn_open_project = QPushButton("打开")
        self.btn_remove_project = QPushButton("移除")
        row.addWidget(self.btn_add_project)
        row.addWidget(self.btn_open_project)
        row.addWidget(self.btn_remove_project)
        layout.addLayout(row)
        self.btn_add_project.clicked.connect(self._on_add_project)
        self.btn_open_project.clicked.connect(self._on_open_project_item)
        self.btn_remove_project.clicked.connect(self._on_remove_project)
        return box

    def _build_conclusion_panel(self) -> QWidget:
        box = QGroupBox("阶段结论（status --human 原样）")
        layout = QVBoxLayout(box)
        self.conclusion = QTextBrowser()
        self.conclusion.setOpenExternalLinks(False)
        layout.addWidget(self.conclusion)
        return box

    def _build_member_panel(self) -> QWidget:
        box = QGroupBox("成员状态矩阵")
        layout = QVBoxLayout(box)
        self.member_table = QTableWidget(0, len(MEMBER_COLUMNS))
        self.member_table.setHorizontalHeaderLabels(MEMBER_COLUMNS)
        self.member_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeToContents)
        self.member_table.horizontalHeader().setStretchLastSection(True)
        self.member_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.member_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.member_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.member_table.currentCellChanged.connect(self._on_member_selected)
        layout.addWidget(self.member_table)
        return box

    def _build_queue_panel(self) -> QWidget:
        box = QGroupBox("队列概览")
        layout = QVBoxLayout(box)
        self.queue_tabs = QTabWidget()
        self.queue_pending = QTextBrowser()
        self.queue_running = QTextBrowser()
        self.queue_review = QTextBrowser()
        self.queue_tabs.addTab(self.queue_pending, "待领取")
        self.queue_tabs.addTab(self.queue_running, "进行中")
        self.queue_tabs.addTab(self.queue_review, "待复核")
        layout.addWidget(self.queue_tabs)
        self.queue_skipped = QLabel("")
        self.queue_skipped.setWordWrap(True)
        layout.addWidget(self.queue_skipped)
        return box

    def _build_right_panel(self) -> QWidget:
        box = QGroupBox("待用户处理 / 进度说明 / 截图")
        layout = QVBoxLayout(box)
        self.ask_list = QListWidget()
        self.ask_list.setMinimumHeight(140)
        layout.addWidget(self.ask_list, 2)
        self.explanation = QTextBrowser()
        layout.addWidget(self.explanation, 2)
        self.shot_label = QLabel("成员截图（点矩阵行查看）")
        self.shot_label.setAlignment(Qt.AlignCenter)
        self.shot_label.setMinimumHeight(160)
        layout.addWidget(self.shot_label, 2)
        self.reading_view = QTextBrowser()
        self.reading_view.setMaximumHeight(160)
        layout.addWidget(self.reading_view, 1)
        return box

    def _build_status_bar(self) -> None:
        bar = QStatusBar()
        self.status_project = QLabel("当前项目：—")
        self.status_send = QLabel("自动送令：关")
        self.status_pause = QLabel("用户暂停：否")
        self.status_state = QLabel("状态：运行")
        for widget in (self.status_project, self.status_send,
                       self.status_pause, self.status_state):
            bar.addPermanentWidget(widget)
        self.setStatusBar(bar)

    # -- 周期刷新（工作线程信号 → 主线程槽） --------------------------------------

    def _on_cycle(self, snapshot: Any, facts: Any, list_only: bool = False) -> None:
        try:
            if list_only or snapshot is None:
                self._refresh_projects()
                self.status_project.setText("当前项目：—（未打开，仅项目列表）")
                self.status_state.setText("状态：运行")
                return
            self._refresh_conclusion(facts or getattr(snapshot, "ledger", None))
            self._refresh_members(snapshot)
            self._refresh_queue(facts or getattr(snapshot, "ledger", None))
            self._refresh_ask_user(snapshot)
            self._refresh_explanation(snapshot)
            self._refresh_status_bar(snapshot)
            self._refresh_projects()
        except Exception:
            log.exception("界面刷新异常（§12：不影响主循环）")

    def _refresh_conclusion(self, facts: Any) -> None:
        if facts is None:
            return
        parts: List[str] = []
        error = str(getattr(facts, "error", "") or "")
        if error:
            parts.append(f"<span style='color:#b00020'>账本读取失败（原样）："
                         f"{_escape(error)}</span>")
        human = str(getattr(facts, "human_text", "") or "")
        if human:
            parts.append(f"<pre style='white-space:pre-wrap'>{_escape(human)}</pre>")
        summary = getattr(facts, "summary", None) or {}
        if isinstance(summary, dict) and summary:
            open_count = summary.get("open", getattr(facts, "next_count", "?"))
            done_count = summary.get("completed", summary.get("done", "?"))
            parts.append(f"摘要：未关闭 <b>{_escape(str(open_count))}</b> ／ "
                         f"已完成 <b>{_escape(str(done_count))}</b>")
        if not facts.initialized:
            parts.append("<span style='color:#8a6d00'>任务池尚未初始化：仅显示登记信息。</span>")
        blocked = str(getattr(facts, "send_block_reason", "") or "")
        if blocked:
            parts.append(f"<span style='color:#8a6d00'>本周期不送令：{_escape(blocked)}</span>")
        self.conclusion.setHtml("<br/>".join(parts) if parts else "（暂无账本输出）")

    def _refresh_members(self, snapshot: Any) -> None:
        members = list(getattr(snapshot, "members", []) or [])
        table = self.member_table
        table.setRowCount(len(members))
        for row, member in enumerate(members):
            watch = getattr(member, "watch", None)
            watch_text = ""
            if isinstance(watch, dict):
                watch_text = str(watch.get("text", "") or "")
            elif watch is not None:
                watch_text = str(getattr(watch, "text", "") or watch)
            bound = getattr(member, "hwnd", 0)
            reason = str(getattr(member, "schedule_reason", "") or "") \
                or str(getattr(member, "window_reason", "") or "") \
                or str(getattr(member, "bindable_reason", "") or "")
            cells = [
                str(getattr(member, "actor", "")),
                _join(getattr(member, "roles", [])),
                str(getattr(member, "client_type", "") or "—"),
                f"#{bound}" if bound else "未绑定",
                _fmt_bool(getattr(member, "observable", False)),
                _fmt_bool(getattr(member, "bindable", False)),
                str(getattr(member, "window_state", "") or "—"),
                str(getattr(member, "schedule_state", "") or "—"),
                watch_text,
                str(getattr(member, "wait", "") or ""),
                _fmt_bool(getattr(member, "allowed", False)),
                reason,
            ]
            for col, text in enumerate(cells):
                table.setItem(row, col, QTableWidgetItem(text))
        self._members = members

    def _refresh_queue(self, facts: Any) -> None:
        rows = list(getattr(facts, "rows", []) or []) if facts is not None else []
        pending: List[str] = []
        running: List[str] = []
        review: List[str] = []
        for item in rows:
            text = _row_text(item)
            state = _row_state(item)
            if any(k in state for k in ("review", "rework", "check")):
                review.append(text)
            elif any(k in state for k in ("progress", "running", "active", "doing")):
                running.append(text)
            else:
                pending.append(text)
        _fill_browser(self.queue_pending, pending)
        _fill_browser(self.queue_running, running)
        _fill_browser(self.queue_review, review)
        skipped = list(getattr(facts, "skipped_items", []) or []) if facts else []
        lines = []
        for item in skipped:
            if isinstance(item, dict):
                lines.append(f"· {_row_text(item)} —— {_escape(str(item.get('reason') or item.get('skip_reason') or ''))}")
            else:
                lines.append(f"· {_escape(str(item))}")
        self.queue_skipped.setText(
            "--next 跳过项：" + ("；".join(lines) if lines else "无") if skipped else "--next 跳过项：无")

    def _refresh_ask_user(self, snapshot: Any) -> None:
        items = list(getattr(snapshot, "ask_user", []) or [])
        self.ask_list.clear()
        app = self._app
        for item in items:
            text = str(getattr(item, "text", "") or "")
            actor = str(getattr(item, "actor", "") or "")
            key = str(getattr(item, "hold_key", "") or getattr(item, "task_id", "") or "")
            widget = QWidget()
            layout = QHBoxLayout(widget)
            layout.setContentsMargins(2, 2, 2, 2)
            label = QLabel(f"[{actor}] {_escape(text)}")
            label.setWordWrap(True)
            button = QPushButton("已处理，允许再试")
            button.clicked.connect(lambda _=False, k=key: app.clear_hold(k))
            layout.addWidget(label, 1)
            layout.addWidget(button)
            entry = QListWidgetItem(self.ask_list)
            entry.setSizeHint(widget.sizeHint())
            self.ask_list.addItem(entry)
            self.ask_list.setItemWidget(entry, widget)

    def _refresh_explanation(self, snapshot: Any) -> None:
        text = str(getattr(snapshot, "explanation", "") or "")
        source = str(getattr(snapshot, "explanation_source", "") or "")
        if not text:
            self.explanation.setHtml("（暂无进度说明）")
            return
        tag = {"model": "模型说明", "fact-summary": "事实摘要（模型分析暂不可用）"}.get(
            source, source or "说明")
        self.explanation.setHtml(
            f"<i>来源：{_escape(tag)}</i><hr/><pre style='white-space:pre-wrap'>"
            f"{_escape(text)}</pre>")

    def _refresh_status_bar(self, snapshot: Any) -> None:
        app = self._app
        current = app.current_project or {}
        name = str(current.get("display_name") or current.get("repo_path") or "—")
        self.status_project.setText(f"当前项目：{_escape(name)}")
        self.status_send.setText(
            "自动送令：开" if getattr(snapshot, "auto_send_enabled", False) else "自动送令：关")
        self.status_pause.setText("用户暂停：是" if getattr(snapshot, "paused", False) else "用户暂停：否")
        self.status_state.setText(f"状态：{_running_state(app)}")
        # 校准/权限按钮可用性跟随项目
        has_project = app.current_project is not None
        self.btn_calibrate.setEnabled(has_project)
        self.btn_permissions.setEnabled(has_project)

    def _on_member_selected(self, row: int, _col: int, _pr: int, _nc: int) -> None:
        members = getattr(self, "_members", []) or []
        if row < 0 or row >= len(members):
            return
        member = members[row]
        actor = str(getattr(member, "actor", ""))
        self._show_member_shot(actor)
        vision = getattr(member, "vision", None)
        if vision is None:
            self.reading_view.setHtml(f"<b>{_escape(actor)}</b>：暂无读解结果。")
            return
        fields = [
            ("当前目录", getattr(vision, "current_folder", "")),
            ("会话标题", getattr(vision, "session_title", "")),
            ("生成中", _fmt_bool(getattr(vision, "generating", False))),
            ("等待用户", _fmt_bool(getattr(vision, "awaiting_user", False))),
            ("阻塞原因", getattr(vision, "blocked_reason", "")),
            ("输入框可见", _fmt_bool(getattr(vision, "composer_visible", False))),
            ("置信度", getattr(vision, "confidence", "")),
            ("来源", getattr(vision, "source", "")),
        ]
        lines = "<br/>".join(f"{k}：{_escape(str(v))}" for k, v in fields if v not in ("", None))
        self.reading_view.setHtml(f"<b>{_escape(actor)}</b><br/>{lines or '（空）'}")

    def _show_member_shot(self, actor: str) -> None:
        pstore = getattr(self._app, "_pstore", None)
        if pstore is None:
            return
        try:
            directory = Path(pstore.observe_path("_placeholder.png")).parent
            shots = sorted(directory.glob(f"{actor}_*.png"),
                           key=lambda p: p.stat().st_mtime, reverse=True)
            if not shots:
                self.shot_label.setText(f"{actor}：暂无截图")
                return
            pix = QPixmap(str(shots[0]))
            if pix.isNull():
                self.shot_label.setText(f"{actor}：截图读取失败")
                return
            self.shot_label.setPixmap(pix.scaled(
                self.shot_label.width(), self.shot_label.height(),
                Qt.KeepAspectRatio, Qt.SmoothTransformation))
        except Exception:
            log.exception("加载成员截图失败")

    # -- 控制栏动作 ---------------------------------------------------------------

    def _on_manage_projects(self) -> None:
        self.project_list.setFocus()
        self.project_list.selectAll()

    def _refresh_projects(self) -> None:
        store = self._app.store
        current = self._app.current_project or {}
        current_id = str(current.get("project_id") or "")
        self.project_list.clear()
        try:
            entries = store.load_projects() or []
        except Exception:
            entries = []
        for entry in entries:
            pid = str(entry.get("project_id") or "")
            name = str(entry.get("display_name") or entry.get("repo_path") or pid)
            if entry.get("initialized") is False:
                name += "（尚未初始化）"
            if pid == current_id:
                name = "▶ " + name
            item = QListWidgetItem(name)
            item.setData(Qt.UserRole, pid)
            self.project_list.addItem(item)
        if current:
            self.project_info.set_project(current)

    def _selected_project_id(self) -> str:
        item = self.project_list.currentItem()
        return str(item.data(Qt.UserRole)) if item else ""

    def _on_open_project_item(self, _item: Any = None) -> None:
        pid = self._selected_project_id()
        if not pid:
            return
        if self._app.open_project(pid):
            self._refresh_projects()
            self.status_state.setText("状态：运行")

    def _on_add_project(self) -> None:
        folder = pick_repo_folder(self)
        if not folder:
            return
        name = Path(folder).name
        try:
            entry = self._app.store.register_project(folder, name)
        except Exception as exc:
            QMessageBox.warning(self, "添加项目", f"登记失败：{exc}")
            return
        pid = str(entry.get("project_id") or "")
        self._refresh_projects()
        if pid and self._app.open_project(pid):
            self._refresh_projects()

    def _on_remove_project(self) -> None:
        pid = self._selected_project_id()
        if not pid:
            return
        answer = QMessageBox.question(
            self, "移除项目",
            "移除仅删除运行时数据与登记（design.md 5.4），不删除业务仓库。\n确认移除？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        current = self._app.current_project or {}
        if str(current.get("project_id") or "") == pid:
            self._app.close_project()
        self._app.store.remove_project(pid)
        self._refresh_projects()

    def _on_task_pool(self) -> None:
        path = pick_task_pool_script(self)
        if not path:
            return
        try:
            self._app.set_task_pool_path(path)
        except Exception as exc:
            QMessageBox.warning(self, "指定 task_pool.py", f"设置失败：{exc}")
            return
        self._on_notice(f"task_pool.py 已指定：{path}")

    def _on_model_config(self) -> None:
        dialog = ModelConfigDialog(self._app.store, self)
        if not dialog.exec():
            return
        values = dialog.values()
        store = self._app.store
        store.save_app({
            "api_base_url": values["api_base_url"],
            "vision_model": values["vision_model"],
            "explain_model": values["explain_model"],
        })
        if values["api_key"]:
            store.save_api_key(values["api_key"])
        self._app.reload_model_config()
        self._on_notice("模型配置已保存")

    def _on_permissions(self) -> None:
        dialog = PermissionsDialog(getattr(self._app, "_permissions", None), self)
        if dialog.exec():
            self._app.set_permissions(dialog.values())
            self._sync_auto_send_label()
            self._on_notice("辅助权限已保存（仅当前项目）")

    def _on_auto_send(self, checked: bool) -> None:
        self._app.set_auto_send(bool(checked))
        self._sync_auto_send_label()

    def _sync_auto_send_label(self) -> None:
        enabled = bool(getattr(self._app, "_auto_send", lambda: False)())
        self.btn_auto_send.blockSignals(True)
        self.btn_auto_send.setChecked(enabled)
        self.btn_auto_send.blockSignals(False)
        self.btn_auto_send.setText(f"允许自动送令: {'开' if enabled else '关'}")

    def _on_pause_button(self) -> None:
        self._app.set_paused(not self._app.paused)

    def _on_calibrate(self) -> None:
        app = self._app
        if app.current_project is None:
            QMessageBox.information(self, "绑定与坐标校准", "请先打开项目。")
            return
        facts = getattr(app, "_facts", None)
        participants = [str(p) for p in (getattr(facts, "participants", None) or [])]
        if not participants:
            participants = sorted(getattr(app, "_bindings", {}).keys())
        dialog = CalibrationDialog(
            app, participants, repo_path=app._repo_path,
            on_saved=lambda actor: self._on_notice(f"{actor} 绑定与校准已保存"),
            parent=self)
        dialog.exec()

    def _on_manual_refresh(self) -> None:
        # §11：立即重读账本；未暂停时同时重读窗口（下个周期即执行）。
        self._app.manual_refresh()

    # -- 通知/暂停 ------------------------------------------------------------------

    def _on_notice(self, text: str) -> None:
        if text.startswith("待用户处理"):
            self._tray.notify("LanCollab", text)

    def _on_pause(self, paused: bool) -> None:
        self.btn_pause.setText("继续" if paused else "暂停")
        self._tray.set_paused(paused)
        self.status_pause.setText("用户暂停：是" if paused else "用户暂停：否")

    def _show_main(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    # -- 关闭即托盘（§11） ---------------------------------------------------------------

    def closeEvent(self, event) -> None:  # noqa: N802
        event.ignore()
        self.hide()
        self._tray.notify("LanCollab Runtime", "已收到托盘，继续运行；退出请用托盘菜单。",
                          QSystemTrayIcon_Information())


def QSystemTrayIcon_Information():  # pragma: no cover - 便捷包装
    from PySide6.QtWidgets import QSystemTrayIcon
    return QSystemTrayIcon.Information


# -- 小工具 ----------------------------------------------------------------------------


def _escape(text: str) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _join(values: Any) -> str:
    if isinstance(values, (list, tuple, set)):
        return ",".join(str(v) for v in values)
    return str(values or "")


def _row_state(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("state") or item.get("status") or "").lower()
    return ""


def _row_text(item: Any) -> str:
    if isinstance(item, dict):
        for key in ("title", "task_id", "id", "name", "summary"):
            if item.get(key):
                return _escape(str(item[key]))
        return _escape(json.dumps(item, ensure_ascii=False)[:120])
    return _escape(str(item))


def _fill_browser(browser: QTextBrowser, lines: List[str]) -> None:
    if not lines:
        browser.setHtml("（空）")
        return
    browser.setHtml("<br/>".join(f"· {line}" for line in lines))


def _running_state(app: Any) -> str:
    """RT-203 状态栏：运行 / 键鼠避让 / 等待 180s 确认。"""
    try:
        if getattr(app, "_pending", None) is not None:
            return "等待 180s 确认"
        idle = win.last_input_idle_seconds()
        if idle is not None and idle < 15.0:
            return "键鼠避让（本周期不送令）"
    except Exception:
        pass
    return "运行"