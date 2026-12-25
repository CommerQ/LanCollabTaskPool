"""Local repository discovery, file locking and transactional task storage."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from task_checks import TaskPoolError, git, local_path
from task_partitions import PART_PATTERN, PartitionMixin


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(ts: str) -> dt.datetime:
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    return dt.datetime.fromisoformat(ts)


def find_main_repo_root(start_dir: Path | None = None) -> Path:
    """Locate the main repository root even when invoked inside a git worktree."""
    cwd = (start_dir or Path.cwd()).resolve()
    try:
        common_dir = Path(git(cwd, "rev-parse", "--git-common-dir"))
        if not common_dir.is_absolute():
            common_dir = (cwd / common_dir).resolve()
        if common_dir.name == ".git":
            return common_dir.parent
    except TaskPoolError as exc:
        if any((p / ".git").is_file() for p in (cwd, *cwd.parents)):
            raise TaskPoolError("Cannot resolve linked worktree primary checkout.") from exc
    for parent in [cwd, *cwd.parents]:
        if (
            (parent / ".lan-collab" / "state" / "tasks.json").exists()
            or (parent / "docs" / "tasks" / "tasks.json").exists()
            or (parent / ".git").exists()
        ):
            return parent
    return cwd


def current_account():
    """Read the effective account from the OS, independently of shell environment variables."""
    if os.name != "nt":
        return f"uid:{os.geteuid()}"
    import ctypes
    from ctypes import wintypes

    lookup = ctypes.WinDLL("secur32", use_last_error=True).GetUserNameExW
    lookup.argtypes = [ctypes.c_int, wintypes.LPWSTR, ctypes.POINTER(wintypes.ULONG)]
    lookup.restype = ctypes.c_ubyte
    buffer = ctypes.create_unicode_buffer(1024)
    size = wintypes.ULONG(len(buffer))
    if not lookup(2, buffer, ctypes.byref(size)) or not buffer.value:  # NameSamCompatible
        raise TaskPoolError("Cannot resolve the effective Windows account.")
    return buffer.value


def enforce_account(cfg, actor):
    bindings = cfg.get("actor_accounts", {})
    if not isinstance(bindings, dict):
        raise TaskPoolError("Invalid actor_accounts mapping.")
    if actor in bindings:
        required = bindings[actor]
        if (
            not isinstance(required, str)
            or not required.strip()
            or required.casefold() != current_account().casefold()
        ):
            raise TaskPoolError(f"OS account mismatch for actor {actor!r}.")


def windows_remote(path):
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    anchor = path.resolve().anchor
    if (
        anchor.startswith("\\\\")
        and not anchor.startswith("\\\\?\\")
        or anchor.upper().startswith("\\\\?\\UNC\\")
    ):
        return True
    drive_type = ctypes.WinDLL("kernel32").GetDriveTypeW
    drive_type.argtypes = [wintypes.LPCWSTR]
    drive_type.restype = wintypes.UINT
    return drive_type(anchor) == 4  # DRIVE_REMOTE


@contextlib.contextmanager
def file_lock(lock_path: Path, timeout: float = 10.0):
    """Cross-platform exclusive advisory file lock (Windows + POSIX)."""
    if windows_remote(lock_path):
        raise TaskPoolError("A network task directory is unsupported. Use one local primary checkout.")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
    deadline = time.time() + timeout
    acquired = False
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.time() >= deadline:
                    raise TaskPoolError(f"Timeout acquiring task pool lock: {lock_path}") from None
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


class TaskStorage(PartitionMixin):
    def __init__(self, repo_root: Path | None = None, skill_root: Path | None = None):
        self.invocation = (repo_root or Path.cwd()).resolve()
        self.repo_root = find_main_repo_root(self.invocation)
        self.skill_root = (skill_root or Path(__file__).resolve().parent.parent).resolve()
        self._bind_layout()

    def _bind_layout(self):
        legacy = (self.repo_root / "docs" / "tasks" / "tasks.json").exists() and not (
            self.repo_root / ".lan-collab" / "state" / "tasks.json"
        ).exists()
        self.layout = "legacy" if legacy else "v5"
        if legacy:
            self.pool_root = self.repo_root / "docs" / "tasks"
            self.tasks_dir = self.pool_root
            self.queue_dir = self.tasks_dir / "milestones"
            self.evidence_dir = self.tasks_dir / "evidence"
            self.plan_path = self.tasks_dir / "TASK-00-WBS.md"
            self.architecture_dir = self.tasks_dir / "milestones"
        else:
            self.pool_root = self.repo_root / ".lan-collab"
            self.tasks_dir = self.pool_root / "state"
            self.queue_dir = self.repo_root / "docs" / "queue"
            self.evidence_dir = self.pool_root / "evidence"
            self.plan_path = self.repo_root / "docs" / "plan.md"
            self.architecture_dir = self.repo_root / "docs" / "architecture"
        self.config_path = self.tasks_dir / "tasks.json"
        self.index_path = self.tasks_dir / "tasks.index.json"
        self.done_index_path = self.tasks_dir / "tasks.done.index.json"
        self.lock_path = self.tasks_dir / "tasks.lock"
        self.journal = self.tasks_dir / "tasks.transaction.json"
        self.waits_path = self.tasks_dir / "waits.json"
        self.archive_dir = self.pool_root / "archive"
        self.milestones_dir = self.tasks_dir / "milestones"
        self.specs_dir = self.architecture_dir

    def _archive_path(self, name):
        return self.pool_root / name

    def evidence_prefixes(self):
        if self.layout == "legacy":
            return ("docs/tasks/evidence/",)
        return (".lan-collab/evidence/",)

    def process_prefixes(self):
        if self.layout == "legacy":
            return ("docs/tasks/",)
        return (".lan-collab/", "docs/queue/", "docs/plan.md")

    def _plan_text(self, cfg, open_tasks, done_index):
        lines = [
            f"# {cfg.get('project_name', '项目')} 阶段计划",
            "",
            "实现任务以当前队列为准。本文由任务池生成，不要另维护第二份清单。",
            "",
            "## 待做",
            "",
        ]
        if open_tasks:
            for task in sorted(open_tasks, key=lambda item: item["id"]):
                lines.append(
                    f"- {task['id']} · {task['pool']} · {task.get('title') or task['id']} · {task['status']}"
                )
        else:
            lines.append("- 当前没有待做任务")
        lines.extend(["", "## 已完成", ""])
        if done_index:
            for tid, meta in sorted(done_index.items()):
                lines.append(f"- {tid} · {meta.get('pool')}")
        else:
            lines.append("- 还没有完成项")
        lines.append("")
        return "\n".join(lines)

    def _read_json(self, path: Path, default: Any = None) -> Any:
        if not path.exists():
            if default is not None:
                return default
            raise TaskPoolError(f"Required file not found: {path}")
        try:
            return json.loads(path.read_text("utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise TaskPoolError(f"Cannot read {path}: {exc}") from exc

    @staticmethod
    def _write_text(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)

    def _write_json(self, path, data):
        self._write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")

    def _recover(self):
        # Replay the complete desired state under tasks.lock. A failed write
        # leaves the journal intact, so a retry never appends a second archive.
        if self.journal.exists():
            changes = self._read_json(self.journal)
            if not isinstance(changes, dict) or "docs/tasks/tasks.open.json" in changes:
                raise TaskPoolError("Unsupported transaction format. Expected a v4 task pool.")
            for name, value in changes.items():
                path = local_path(self.repo_root, name)
                if value is None:
                    rel = path.relative_to(self.repo_root).as_posix() if path.is_relative_to(self.repo_root) else ""
                    partition = path.is_relative_to(self.tasks_dir) and re.fullmatch(
                        PART_PATTERN, path.relative_to(self.tasks_dir).as_posix()
                    )
                    brief = rel.endswith(".md") and (
                        rel.startswith("docs/queue/") or rel.startswith(".lan-collab/archive/queue/")
                    )
                    if not partition and not brief:
                        raise TaskPoolError(f"Invalid partition removal: {name}")
                    path.unlink(missing_ok=True)
                elif path.suffix == ".json":
                    self._write_json(path, value)
                elif path.suffix.lower() == ".md":
                    self._write_text(path, value)
                else:
                    raise TaskPoolError(f"Invalid transaction target {name}")
            self.journal.unlink()

    def _save_state(self, open_tasks, done_index, extra=None):
        writes = dict(extra or {})
        cfg = writes.get(self.config_path) or self._read_json(self.config_path)
        if extra:
            writes[self.done_index_path] = done_index
        self._partition_writes(cfg, open_tasks, done_index, writes)
        if getattr(self, "layout", "legacy") != "legacy":
            writes[self.plan_path] = self._plan_text(cfg, open_tasks, done_index)
        if not writes:
            return
        self._write_json(
            self.journal,
            {path.relative_to(self.repo_root).as_posix(): data for path, data in writes.items()},
        )
        self._recover()
