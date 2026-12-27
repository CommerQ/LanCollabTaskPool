"""项目登记与 task_pool.py 手动指定（§5.4，RT-107 控制栏）。

- 添加项目：选择主库文件夹 → ``RuntimeStore.register_project``；同一主库
  重复添加时回到已有 ``project_id``，不新建第二套数据。
- 指定 task_pool.py：自动查找失败时手动指定脚本路径（显式路径优先）。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFileDialog,
    QLabel,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)


def pick_repo_folder(parent: Optional[QWidget] = None) -> str:
    """选择主库文件夹；取消返回空串。"""
    path = QFileDialog.getExistingDirectory(
        parent, "选择项目主库文件夹（任务池所在仓库）", str(Path.home()))
    return path or ""


def pick_task_pool_script(parent: Optional[QWidget] = None) -> str:
    """选择 task_pool.py 脚本；取消返回空串。"""
    path, _ = QFileDialog.getOpenFileName(
        parent, "指定 task_pool.py", str(Path.home()),
        "Python 脚本 (*.py);;所有文件 (*)")
    return path or ""


class ProjectInfoWidget(QWidget):
    """项目列表下方的只读信息块：登记名 / 仓库路径 / 初始化状态。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        self.name_label = QLabel("未打开项目")
        self.name_label.setWordWrap(True)
        self.path_label = QLabel("")
        self.path_label.setWordWrap(True)
        self.path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.name_label)
        layout.addWidget(self.path_label)

    def set_project(self, entry: Optional[Dict[str, Any]]) -> None:
        if not entry:
            self.name_label.setText("未打开项目")
            self.path_label.setText("")
            return
        name = str(entry.get("display_name") or entry.get("name") or "未命名")
        repo = str(entry.get("repo_path") or "")
        initialized = entry.get("initialized")
        suffix = "" if initialized is None else ("" if initialized else "（尚未初始化）")
        self.name_label.setText(f"{name}{suffix}")
        self.path_label.setText(repo)