"""Read-only discovery of local clients. Never launch an IDE or read its settings."""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

AGENTS = {
    "codex": "Codex",
    "cursor": "Cursor",
    "codebuddy": "CodeBuddy",
    "opencode": "OpenCode",
    "workbuddy": "WorkBuddy",
}
SHARED_CLIENTS = ("codex", "cursor", "opencode")
COMMANDS = {
    "codex": ("codex",),
    "cursor": ("cursor",),
    "opencode": ("opencode", "opencode-cli", "opencode-desktop"),
    "codebuddy": ("codebuddy", "codebuddy-cn", "CodeBuddy CN"),
    "workbuddy": ("workbuddy", "workbuddy-app", "workbuddyai"),
}


def client_roots(home, env):
    def configured(key, default):
        value = env.get(key)
        if not value:
            return default
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError(f"{key} must be an absolute path: {path}")
        return path

    return {
        "shared": home / ".agents",
        "codex": configured("CODEX_HOME", home / ".codex"),
        "cursor": home / ".cursor",
        "opencode": configured(
            "OPENCODE_CONFIG_DIR", configured("XDG_CONFIG_HOME", home / ".config") / "opencode"
        ),
        "codebuddy": home / ".codebuddy",
        "workbuddy": home / ".workbuddy",
    }


def windows_icons():
    """Read uninstall records once, including per-user installations on other drives."""
    import winreg

    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for prefix in ("SOFTWARE", r"SOFTWARE\WOW6432Node"):
            try:
                key = winreg.OpenKey(hive, prefix + r"\Microsoft\Windows\CurrentVersion\Uninstall")
            except OSError:
                continue
            with key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    try:
                        with winreg.OpenKey(key, winreg.EnumKey(key, i)) as app:
                            icon = winreg.QueryValueEx(app, "DisplayIcon")[0]
                    except OSError:
                        continue
                    if isinstance(icon, str):
                        yield Path(os.path.expandvars(re.sub(r",\s*-?\d+$", "", icon).strip('"')))


def discover():
    found = {}
    for key, commands in COMMANDS.items():
        for cmd in commands:
            executable = shutil.which(cmd)
            if executable:
                found[key] = f"PATH  {executable}"
                break
    if sys.platform == "win32":
        names = {cmd.lower() + ".exe": key for key, commands in COMMANDS.items() for cmd in commands}
        for path in windows_icons():
            key = names.get(path.name.lower())
            if key and key not in found and path.is_absolute() and path.is_file():
                found[key] = f"注册表  {path}"
    elif sys.platform == "darwin":
        for key, label in AGENTS.items():
            for root in (Path("/Applications"), Path.home() / "Applications"):
                app = root / (label + ".app")
                if (app / "Contents/Info.plist").is_file():
                    found.setdefault(key, f"应用  {app}")
    return found


def selection(answer, detected):
    """Stable menu numbers. 'all' refers only to clients with executable evidence."""
    answer = answer.strip().lower()
    if answer in ("", "q", "0"):
        return []
    if answer == "all":
        if not detected:
            raise ValueError("未检测到客户端，请手动选择编号，或用 --skills-dir 指定目录。")
        return [key for key in AGENTS if key in detected]
    choices = {str(i): key for i, key in enumerate(AGENTS, 1)}
    result = []
    for value in re.split(r"[,，\s]+", answer):
        key = choices.get(value, value)
        if key not in AGENTS:
            raise ValueError(f"无效选项 {value!r}，请重新选择。")
        if key not in result:
            result.append(key)
    return result
