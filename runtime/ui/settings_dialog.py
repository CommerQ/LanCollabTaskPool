"""模型配置（§10.1）与辅助权限 16 项（§8.2.3，RT-107/RT-203）。

- 模型配置：地址、观察模型名、说明模型名；key 可选（留空走 provider 认证）。
- 辅助权限：每项说明作用与默认值；打开高风险开关时展示
  「会动哪个窗口、可能造成什么后果」（RT-203 验收）。
- 权限只影响当前项目（project.json 随项目目录隔离）。
"""
from __future__ import annotations

from typing import Dict, Optional, Tuple

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

# key -> (作用说明, 默认值, 高风险后果说明或空)
PERMISSION_INFO: Dict[str, Tuple[str, bool, str]] = {
    "observe_capture": ("捕获窗口图片用于读解", True, ""),
    "observe_scroll": ("只读补-scroll 读取成员会话", True,
                       "会滚动成员会话视图；成员若正停在某处查看，需要自行滚回"),
    "observe_expand": ("只读补-expand 读取成员会话", True,
                       "会展开成员会话中的只读区块；改变成员当前看到的会话内容"),
    "vision_assist": ("用视觉模型读解裁剪图", True,
                      "会把成员窗口截图发送给已配置的视觉模型（截图离开本机）"),
    "switch_session": ("切换成员所看的会话", False,
                       "会在成员客户端里切换会话视图；成员正在查看的会话会被切走"),
    "restore_window": ("把最小化窗口恢复到原处", False,
                       "会恢复并前置最小化的成员窗口；可能遮挡成员当前其它工作"),
    "move_onscreen": ("把屏幕外窗口移回屏幕内", False,
                      "会移动成员窗口位置；多屏布局会被打乱"),
    "click_retry": ("点击重试后仍未生效时再批准一次", False,
                    "会再次点击成员窗口输入区；成员正在输入时可能被干扰"),
    "click_approve": ("出现审批栏后点一次批准", False,
                      "会代替成员点击审批栏；该次批准的后果由成员本人承担"),
    "scroll_file_tree": ("只读滚动文件树（不是会话正文）", False,
                         "只滚动文件树面板，不滚动会话正文；影响较小"),
    "auto_send": ("门槛满足时自动送出单条指令", False,
                  "不再逐条人工确认：满足 §8.2.3 全部条件时，指令会直接进入成员会话窗口"),
    "wake_architect_batch": ("批量关闭后自动送 Architect 恢复复核链", False,
                             "会自动向 Architect 发送批量唤醒指令；可能触发一轮批量复核"),
    "observe_codex": ("允许观察 Codex 成员", True, ""),
    "send_codex": ("允许送令给 Codex 成员", False,
                   "会向 Codex 成员窗口发送指令；Codex 将按指令内容执行"),
    "observe_vscode_agent": ("允许观察 VSCode Agent 成员", True, ""),
    "send_vscode_agent": ("允许送令给 VSCode Agent 成员", False,
                          "会向 VSCode Agent 成员窗口发送指令；Agent 将按指令内容执行"),
}

HIGH_RISK_KEYS = {k for k, (_d, _default, risk) in PERMISSION_INFO.items() if risk}


class ModelConfigDialog(QDialog):
    """模型配置：地址 / 观察模型名 / 说明模型名 / key（可选）。"""

    def __init__(self, store, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("模型配置（§10）")
        self.setMinimumWidth(460)
        cfg = {}
        try:
            cfg = store.model_config() or {}
        except Exception:
            cfg = {}
        form = QFormLayout()
        self.api_base_url = QLineEdit(str(cfg.get("api_base_url") or ""))
        self.api_base_url.setPlaceholderText("例如 http://127.0.0.1:47831/v1")
        self.vision_model = QLineEdit(str(cfg.get("vision_model") or ""))
        self.vision_model.setPlaceholderText("观察（读图）模型名；留空则不启动窗口观察")
        self.explain_model = QLineEdit(str(cfg.get("explain_model") or ""))
        self.explain_model.setPlaceholderText("说明模型名；留空与观察模型共用")
        self.api_key = QLineEdit()
        self.api_key.setEchoMode(QLineEdit.Password)
        self.api_key.setPlaceholderText("可选：留空则走 provider 自身认证")
        form.addRow("模型地址", self.api_base_url)
        form.addRow("观察模型名", self.vision_model)
        form.addRow("说明模型名", self.explain_model)
        form.addRow("API key（可选）", self.api_key)
        hint = QLabel("说明：观察与说明走同一地址；未配置观察模型时不启动窗口观察，"
                      "账本与成员列表仍可查看。")
        hint.setWordWrap(True)
        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(hint)
        layout.addWidget(buttons)

    def values(self) -> Dict[str, str]:
        return {
            "api_base_url": self.api_base_url.text().strip(),
            "vision_model": self.vision_model.text().strip(),
            "explain_model": self.explain_model.text().strip(),
            "api_key": self.api_key.text(),
        }


class PermissionsDialog(QDialog):
    """辅助权限 16 项；高风险开关勾选时即时展示后果说明。"""

    def __init__(self, current: Optional[Dict[str, bool]] = None,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("辅助权限（§8.2.3，仅影响当前项目）")
        self.setMinimumWidth(560)
        current = dict(current or {})
        self._checks: Dict[str, QCheckBox] = {}
        self._risk_labels: Dict[str, QLabel] = {}

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        outer = QVBoxLayout(body)
        for key, (desc, default, risk) in PERMISSION_INFO.items():
            row = QCheckBox(f"{key}：{desc}（默认{'开' if default else '关'}）")
            row.setChecked(bool(current.get(key, default)))
            row.toggled.connect(self._on_toggle)
            outer.addWidget(row)
            self._checks[key] = row
            if risk:
                label = QLabel(f"⚠ {risk}")
                label.setWordWrap(True)
                label.setStyleSheet("color: #b00020; margin-left: 24px;")
                label.setVisible(row.isChecked())
                outer.addWidget(label)
                self._risk_labels[key] = label
        scroll.setWidget(body)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(scroll)
        layout.addWidget(buttons)

    def _on_toggle(self, _checked: bool) -> None:
        for key, label in self._risk_labels.items():
            label.setVisible(self._checks[key].isChecked())

    def values(self) -> Dict[str, bool]:
        return {key: box.isChecked() for key, box in self._checks.items()}