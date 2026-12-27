"""Two-layer isolated storage and safe logging (RT-002, design.md section 5).

Layer 1 (public):  ``app.json`` / ``secrets.json`` / ``projects.json``
Layer 2 (per project): ``projects/<project_id>/`` holding bindings, holds,
snapshot, receipts, rotated log and observe crops.

Nothing is ever written into a business repo (``.lan-collab/``, ``docs/queue/``,
``docs/tasks/``), and the skill's own
``%USERPROFILE%\\.config\\lan-collab-task-pool\\participants.json`` is neither
read for writes nor modified by the runtime.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional

from .snapshot import HoldRecord

#: Root of all runtime state (design.md section 5).
RUNTIME_CONFIG_DIRNAME = "lan-collab-runtime"

#: Default poll interval in seconds (design.md section 9 / 16).
DEFAULT_POLL_INTERVAL_SEC = 5

#: Per-project permission keys and their locked defaults (design.md 8.2.3).
DEFAULT_PERMISSIONS: Dict[str, bool] = {
    "observe_capture": True,
    "observe_scroll": True,
    "observe_expand": True,
    "vision_assist": True,
    "switch_session": False,
    "restore_window": False,
    "move_onscreen": False,
    "click_retry": False,
    "click_approve": False,
    "scroll_file_tree": False,
    "auto_send": False,
    "wake_architect_batch": False,
    "observe_codex": True,
    "send_codex": False,
    "observe_vscode_agent": True,
    "send_vscode_agent": False,
}

#: Keys whose values must never reach logs, snapshots or the UI (design.md 12).
_SECRET_KEY_HINTS = ("api_key", "apikey", "secret", "token", "password")

_LOG_MAX_BYTES = 5 * 1024 * 1024
_LOG_BACKUP_COUNT = 3


def runtime_config_root() -> Path:
    """数据根目录：``LANCOLLAB_DATA_DIR`` 环境变量优先（安装器写用户级变量）；
    默认 ``%USERPROFILE%\\.config\\lan-collab-runtime`` (design.md section 5)."""
    override = (os.environ.get("LANCOLLAB_DATA_DIR") or "").strip()
    if override:
        return Path(override)
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    return home / ".config" / RUNTIME_CONFIG_DIRNAME


def normalize_repo_path(path: Any) -> str:
    """Canonical form used for project matching and ``project_id`` hashing.

    Absolute, forward slashes, no trailing separator, Windows-case-insensitive
    (design.md section 5 / 6.3).
    """
    text = str(path or "").strip()
    if not text:
        return ""
    resolved = Path(text).expanduser()
    try:
        resolved = Path(os.path.abspath(str(resolved)))
    except OSError:
        pass
    text = resolved.as_posix()
    while len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    return text


def make_project_id(repo_path: Any) -> str:
    """``<lowercase dir name>-<sha1[:12]>`` over the normalized path.

    Two repos with the same directory name but different paths therefore get
    different ids (design.md section 5, RT-002 acceptance 1).
    """
    normalized = normalize_repo_path(repo_path)
    if not normalized:
        raise ValueError("repo_path is required")
    name = normalized.rstrip("/").rsplit("/", 1)[-1] or "repo"
    digest = hashlib.sha1(normalized.lower().encode("utf-8")).hexdigest()[:12]
    return "{}-{}".format(name.lower(), digest)


def _read_json(path: Path, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


class SensitiveDataFilter(logging.Filter):
    """Masks known secret values so they never land in ``runtime.log``."""

    def __init__(self) -> None:
        super().__init__()
        self._secrets: List[str] = []

    def register_secret(self, value: Optional[str]) -> None:
        value = (value or "").strip()
        if value and value not in self._secrets:
            self._secrets.append(value)

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: D102
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            return True
        for secret in self._secrets:
            if secret and secret in message:
                record.msg = str(record.msg).replace(secret, "***")
                if record.args:
                    record.args = ()
        return True


class ProjectStore:
    """File access for one registered project directory."""

    def __init__(self, root: Path, project_id: str, repo_path: str) -> None:
        self.root = Path(root)
        self.project_id = project_id
        self.repo_path = repo_path
        self.dir = self.root / "projects" / project_id
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "observe").mkdir(parents=True, exist_ok=True)

    # -- paths ------------------------------------------------------------
    @property
    def project_json(self) -> Path:
        return self.dir / "project.json"

    @property
    def bindings_json(self) -> Path:
        return self.dir / "bindings.json"

    @property
    def holds_json(self) -> Path:
        return self.dir / "holds.json"

    @property
    def snapshot_json(self) -> Path:
        return self.dir / "last-snapshot.json"

    @property
    def receipts_jsonl(self) -> Path:
        return self.dir / "receipts.jsonl"

    @property
    def log_path(self) -> Path:
        return self.dir / "runtime.log"

    @property
    def observe_dir(self) -> Path:
        return self.dir / "observe"

    # -- project.json -------------------------------------------------------
    def load_project(self) -> Dict[str, Any]:
        data = _read_json(self.project_json, {})
        permissions = dict(DEFAULT_PERMISSIONS)
        stored = data.get("permissions")
        if isinstance(stored, dict):
            for key in DEFAULT_PERMISSIONS:
                if key in stored:
                    permissions[key] = bool(stored[key])
        return {
            "repo_path": data.get("repo_path") or self.repo_path,
            "permissions": permissions,
            "task_pool_path": data.get("task_pool_path") or "",
        }

    def save_permissions(self, permissions: Dict[str, bool]) -> None:
        project = self.load_project()
        merged = dict(DEFAULT_PERMISSIONS)
        for key, value in permissions.items():
            if key in merged:
                merged[key] = bool(value)
        project["permissions"] = merged
        _write_json(self.project_json, project)

    def set_task_pool_path(self, path: str) -> None:
        project = self.load_project()
        project["task_pool_path"] = path or ""
        _write_json(self.project_json, project)

    # -- bindings -----------------------------------------------------------
    def load_bindings(self) -> Dict[str, Any]:
        data = _read_json(self.bindings_json, {})
        return data if isinstance(data, dict) else {}

    def save_bindings(self, bindings: Dict[str, Any]) -> None:
        _write_json(self.bindings_json, bindings)

    def upsert_binding(self, actor: str, binding: Dict[str, Any]) -> None:
        bindings = self.load_bindings()
        bindings[actor] = binding
        self.save_bindings(bindings)

    def remove_binding(self, actor: str) -> None:
        bindings = self.load_bindings()
        if bindings.pop(actor, None) is not None:
            self.save_bindings(bindings)

    # -- holds ---------------------------------------------------------------
    def load_holds(self) -> Dict[str, Dict[str, Any]]:
        data = _read_json(self.holds_json, {})
        return data if isinstance(data, dict) else {}

    def save_holds(self, holds: Dict[str, Any]) -> None:
        _write_json(self.holds_json, holds)

    def add_hold(self, key: str, record: HoldRecord) -> None:
        holds = self.load_holds()
        holds[key] = record.to_dict()
        self.save_holds(holds)

    def clear_hold(self, key: str) -> bool:
        holds = self.load_holds()
        if key in holds:
            holds.pop(key)
            self.save_holds(holds)
            return True
        return False

    # -- snapshot / receipts ---------------------------------------------------
    def save_snapshot(self, snapshot_obj: Any) -> None:
        _write_json(self.snapshot_json, snapshot_obj.to_dict())

    def load_snapshot(self) -> Dict[str, Any]:
        data = _read_json(self.snapshot_json, {})
        return data if isinstance(data, dict) else {}

    def append_receipt(self, receipt: Dict[str, Any]) -> None:
        self.receipts_jsonl.parent.mkdir(parents=True, exist_ok=True)
        with open(self.receipts_jsonl, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(receipt, ensure_ascii=False) + "\n")

    def load_receipts(self) -> List[Dict[str, Any]]:
        if not self.receipts_jsonl.is_file():
            return []
        rows: List[Dict[str, Any]] = []
        with open(self.receipts_jsonl, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
        return rows

    # -- observe crops ----------------------------------------------------------
    def clear_observe_dir(self) -> None:
        """Only the current cycle's crops are kept (design.md 5.2)."""
        for child in self.observe_dir.iterdir():
            try:
                if child.is_file():
                    child.unlink()
                elif child.is_dir():
                    for grand in child.iterdir():
                        if grand.is_file():
                            grand.unlink()
                    child.rmdir()
            except OSError:
                continue

    def observe_path(self, name: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
        return self.observe_dir / safe

    # -- logging ---------------------------------------------------------------
    def make_logger(self, secret_filter: Optional[SensitiveDataFilter] = None) -> logging.Logger:
        logger = logging.getLogger("lan_collab_runtime.{}".format(self.project_id))
        logger.setLevel(logging.INFO)
        logger.propagate = False
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
        handler = RotatingFileHandler(
            self.log_path,
            maxBytes=_LOG_MAX_BYTES,
            backupCount=_LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        if secret_filter is not None:
            logger.addFilter(secret_filter)
        return logger


class RuntimeStore:
    """Public project registry plus per-project stores (design.md section 5)."""

    def __init__(self, root: Optional[Path] = None) -> None:
        self.root = Path(root) if root is not None else runtime_config_root()
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "projects").mkdir(parents=True, exist_ok=True)
        self.secret_filter = SensitiveDataFilter()

    # -- app.json ---------------------------------------------------------
    @property
    def app_json(self) -> Path:
        return self.root / "app.json"

    @property
    def secrets_json(self) -> Path:
        return self.root / "secrets.json"

    @property
    def projects_json(self) -> Path:
        return self.root / "projects.json"

    def load_app(self) -> Dict[str, Any]:
        data = _read_json(self.app_json, {})
        if not isinstance(data, dict):
            data = {}
        defaults: Dict[str, Any] = {
            "current_project_id": data.get("current_project_id") or "",
            "poll_interval_sec": int(data.get("poll_interval_sec") or DEFAULT_POLL_INTERVAL_SEC),
            "api_base_url": str(data.get("api_base_url") or ""),
            "vision_model": str(data.get("vision_model") or ""),
            "explain_model": str(data.get("explain_model") or ""),
            "task_pool_path": str(data.get("task_pool_path") or ""),
            "python_path": str(data.get("python_path") or ""),
        }
        defaults.update({k: data[k] for k in defaults if k in data})
        return defaults

    def save_app(self, updates: Dict[str, Any]) -> None:
        app = self.load_app()
        allowed = {
            "current_project_id",
            "poll_interval_sec",
            "api_base_url",
            "vision_model",
            "explain_model",
            "task_pool_path",
            "python_path",
        }
        for key, value in updates.items():
            if key in allowed:
                app[key] = value
        _write_json(self.app_json, app)

    # -- secrets -----------------------------------------------------------
    def load_api_key(self) -> str:
        data = _read_json(self.secrets_json, {})
        if not isinstance(data, dict):
            return ""
        return str(data.get("api_key") or "")

    def save_api_key(self, api_key: str) -> None:
        _write_json(self.secrets_json, {"api_key": api_key or ""})
        self.secret_filter.register_secret(api_key)

    # -- projects ----------------------------------------------------------
    def load_projects(self) -> List[Dict[str, Any]]:
        data = _read_json(self.projects_json, {"projects": []})
        projects = data.get("projects") if isinstance(data, dict) else None
        return [p for p in (projects or []) if isinstance(p, dict)]

    def _save_projects(self, projects: List[Dict[str, Any]]) -> None:
        _write_json(self.projects_json, {"projects": projects})

    def find_project(self, repo_path: Any) -> Optional[Dict[str, Any]]:
        target = normalize_repo_path(repo_path).casefold()
        if not target:
            return None
        for project in self.load_projects():
            if normalize_repo_path(project.get("repo_path")).casefold() == target:
                return project
        return None

    def register_project(
        self,
        repo_path: Any,
        display_name: str = "",
        open_it: bool = False,
    ) -> Dict[str, Any]:
        """Register a repo; re-adding the same path returns the existing id.

        Uninitialized repos may be registered (design.md 5.4 rule 6).
        """
        normalized = normalize_repo_path(repo_path)
        if not normalized:
            raise ValueError("repo_path is required")
        existing = self.find_project(normalized)
        projects = self.load_projects()
        if existing is not None:
            for project in projects:
                if project.get("project_id") == existing.get("project_id"):
                    if open_it:
                        project["last_opened_at"] = _now_iso()
                        self._save_projects(projects)
                        self.save_current_project(project["project_id"])
                    return project
            return existing
        project_id = make_project_id(normalized)
        name = display_name or normalized.rstrip("/").rsplit("/", 1)[-1] or project_id
        project = {
            "project_id": project_id,
            "display_name": name,
            "repo_path": normalized,
            "last_opened_at": _now_iso() if open_it else "",
        }
        projects.append(project)
        self._save_projects(projects)
        store = ProjectStore(self.root, project_id, normalized)
        if not store.project_json.is_file():
            _write_json(store.project_json, {"repo_path": normalized, "permissions": dict(DEFAULT_PERMISSIONS)})
        if open_it:
            self.save_current_project(project_id)
        return project

    def remove_project(self, project_id: str) -> bool:
        """Delete only runtime data + registry entry (design.md 5.4 rule 4)."""
        projects = self.load_projects()
        kept = [p for p in projects if p.get("project_id") != project_id]
        if len(kept) == len(projects):
            return False
        self._save_projects(kept)
        import shutil

        target = self.root / "projects" / project_id
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        app = self.load_app()
        if app.get("current_project_id") == project_id:
            self.save_app({"current_project_id": ""})
        return True

    def touch_project(self, project_id: str) -> None:
        projects = self.load_projects()
        changed = False
        for project in projects:
            if project.get("project_id") == project_id:
                project["last_opened_at"] = _now_iso()
                changed = True
        if changed:
            self._save_projects(projects)

    def save_current_project(self, project_id: str) -> None:
        """Only used for UI highlight; startup still shows the list (5.1)."""
        self.save_app({"current_project_id": project_id or ""})

    def get_project_store(self, project_id: str) -> Optional[ProjectStore]:
        project = self.find_project_by_id(project_id)
        if project is None:
            return None
        return ProjectStore(self.root, project_id, project.get("repo_path", ""))

    def find_project_by_id(self, project_id: str) -> Optional[Dict[str, Any]]:
        for project in self.load_projects():
            if project.get("project_id") == project_id:
                return project
        return None

    # -- model configuration helpers --------------------------------------
    def model_config(self) -> Dict[str, Any]:
        """Resolved model settings; ``explain_model`` falls back to vision."""
        app = self.load_app()
        vision_model = str(app.get("vision_model") or "")
        explain_model = str(app.get("explain_model") or "") or vision_model
        return {
            "api_base_url": str(app.get("api_base_url") or ""),
            "api_key": self.load_api_key(),
            "vision_model": vision_model,
            "explain_model": explain_model,
            "observation_ready": bool(str(app.get("api_base_url") or "") and vision_model),
        }

    def python_executable(self) -> str:
        app = self.load_app()
        return str(app.get("python_path") or "") or "python"

    def default_task_pool_path(self) -> str:
        return str(self.load_app().get("task_pool_path") or "")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")
