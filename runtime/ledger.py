"""Read-only ledger protocol against ``task_pool.py`` (RT-003, design.md 4).

The runtime only ever invokes the read-only commands listed in design.md 4.1
via ``subprocess`` with ``--repo`` before the subcommand, ``CREATE_NO_WINDOW``,
UTF-8 stdio and a 15s per-call timeout. Write commands, ``baseline``,
``migrate`` and ``status --verify-project`` are never called.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from .snapshot import LedgerFacts

#: Per-call timeout for pool CLI invocations (design.md 4.1 / 16).
CLI_TIMEOUT_SEC = 15.0

#: ``status --next`` page size used by the runtime (design.md 4.1).
NEXT_LIMIT = 100

#: Skill install locations searched in order (design.md 4.2 rule 9).
_SKILL_SUBPATH = Path("lan-collab-task-pool") / "scripts" / "task_pool.py"

#: The member that is never `--watch`ed (design.md 4.2 rule 3).
PM_ACTOR = "PM"

#: Template default lease length in hours (design.md 7.2 rule 2).
DEFAULT_LEASE_HOURS = 12

#: Read-only subcommands the observation loop may invoke (design.md 4.1).
_READ_ONLY_COMMANDS = frozenset({"team", "status", "list", "show"})

#: Commands that must never appear in an observation-loop invocation.
_FORBIDDEN_COMMANDS = frozenset(
    {
        "init",
        "add",
        "add-batch",
        "split",
        "claim",
        "claim-next",
        "submit",
        "done",
        "reject",
        "release",
        "renew",
        "block",
        "unblock",
        "wait",
        "reclaim",
        "triage",
        "approve",
        "baseline",
        "migrate",
        "tree",
        "whoami",
    }
)


class LedgerError(RuntimeError):
    """A pool CLI failure carrying the original ``error`` text."""

    def __init__(self, message: str, *, raw: str = "") -> None:
        super().__init__(message)
        self.raw = raw or message


def skill_search_dirs(env: Optional[Dict[str, str]] = None) -> List[Path]:
    """Skill install directories in the locked search order (design.md 4.2).

    ``.agents/skills`` first, then Cursor, Codex, OpenCode, CodeBuddy and
    WorkBuddy locations. Environment overrides follow the design exactly.
    """
    env = os.environ if env is None else env
    home = Path(env.get("USERPROFILE") or str(Path.home()))
    dirs: List[Path] = [home / ".agents" / "skills", home / ".cursor" / "skills"]

    codex_home = env.get("CODEX_HOME")
    dirs.append(Path(codex_home) / "skills" if codex_home else home / ".codex" / "skills")

    opencode_dir = env.get("OPENCODE_CONFIG_DIR")
    if opencode_dir:
        dirs.append(Path(opencode_dir) / "skills")
    else:
        xdg = env.get("XDG_CONFIG_HOME")
        if xdg:
            dirs.append(Path(xdg) / "opencode" / "skills")
        else:
            dirs.append(home / ".config" / "opencode" / "skills")

    dirs.append(home / ".codebuddy" / "skills")
    dirs.append(home / ".workbuddy" / "skills")
    return dirs


def find_task_pool(
    repo_path: Any,
    explicit_paths: Sequence[str] = (),
    env: Optional[Dict[str, str]] = None,
) -> Optional[Path]:
    """Locate ``task_pool.py`` per design.md 4.2 rule 9.

    Order: explicit project/app path -> skill install dirs (in order) -> the
    repo's own ``scripts/task_pool.py`` -> ``None`` (caller stops scheduling
    and asks the user for a path).
    """
    for candidate in explicit_paths:
        text = str(candidate or "").strip()
        if text:
            path = Path(text)
            if path.is_file():
                return path
    for base in skill_search_dirs(env):
        candidate = base / _SKILL_SUBPATH
        if candidate.is_file():
            return candidate
    if repo_path:
        own = Path(str(repo_path)) / "scripts" / "task_pool.py"
        if own.is_file():
            return own
    return None


def pool_is_initialized(repo_path: Any) -> bool:
    """``.lan-collab/state/tasks.json`` or legacy ``docs/tasks/tasks.json``."""
    if not repo_path:
        return False
    root = Path(str(repo_path))
    if (root / ".lan-collab" / "state" / "tasks.json").is_file():
        return True
    return (root / "docs" / "tasks" / "tasks.json").is_file()


def normalize_repo_with_git(repo_path: Any) -> str:
    """Normalize a possible worktree path to its main repo (design.md 4.2 rule 4).

    Uses ``git rev-parse --git-common-dir``; falls back to the normalized
    input when git is unavailable or the path is not a repo.
    """
    from .store import normalize_repo_path

    text = normalize_repo_path(repo_path)
    if not text:
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", text, "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=CLI_TIMEOUT_SEC,
            creationflags=_no_window_flags(),
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            common = Path(proc.stdout.strip())
            if not common.is_absolute():
                common = Path(text) / common
            main = common.parent if common.name == ".git" else common
            return normalize_repo_path(main)
    except (OSError, subprocess.SubprocessError):
        pass
    return text


def list_worktrees(repo_path: Any) -> List[str]:
    """Valid worktree paths of the main repo (design.md 4.2 rule 4)."""
    from .store import normalize_repo_path

    text = normalize_repo_path(repo_path)
    if not text:
        return []
    try:
        proc = subprocess.run(
            ["git", "-C", text, "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=CLI_TIMEOUT_SEC,
            creationflags=_no_window_flags(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []

    paths: List[str] = []
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            paths.append(normalize_repo_path(line[len("worktree ") :].strip()))
    return paths


def _no_window_flags() -> int:
    if os.name == "nt":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def parse_cli_error(stderr: str, stdout: str) -> str:
    """Extract the original ``error`` text from a failed CLI call (design.md 4.1)."""
    for stream in (stderr, stdout):
        text = (stream or "").strip()
        if not text:
            continue
        try:
            data = json.loads(text)
        except ValueError:
            return text
        if isinstance(data, dict) and data.get("error"):
            return str(data["error"])
        return text
    return "task pool CLI failed without an error message"


def classify_watch_ready(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Classify a ``status --actor <m> --watch`` payload (design.md 4.2 rule 8).

    ``ready`` holds at most 5 visible items; the true count is ``ready_count``.
    When ``ready_count > len(ready)`` and no visible item is ``fix_notes``, we
    cannot conclude there are no fix-notes items either.
    """
    ready = list(payload.get("ready") or [])
    actions = [str(item.get("action", "")) for item in ready if isinstance(item, dict)]
    ready_count = int(payload.get("ready_count", len(ready)) or 0)
    visible_truncated = ready_count > len(ready)
    return {
        "action": str(payload.get("action", "")),
        "actions": actions,
        "ready_count": ready_count,
        "has_resume": "resume" in actions,
        "has_reclaim": "reclaim" in actions,
        "has_claim": "claim" in actions,
        "has_merge": "merge" in actions,
        "has_review": "review" in actions,
        "has_add_batch": "add_batch" in actions,
        "has_fix_notes": "fix_notes" in actions,
        #: add_batch stands alone only without resume/reclaim/fix_notes.
        "add_batch_standalone": (
            "add_batch" in actions
            and not ({"resume", "reclaim", "fix_notes"} & set(actions))
        ),
        "work_ready": bool({"resume", "reclaim", "claim"} & set(actions)),
        "visible_truncated": visible_truncated,
        #: design.md 4.2 rule 8: truncated visible list without visible
        #: fix_notes -> fix_notes presence is unknown, never assume "none".
        "fix_notes_unknown": visible_truncated and "fix_notes" not in actions,
        "unknown_actions": sorted(set(actions) - {
            "resume", "reclaim", "claim", "merge", "review", "add_batch", "fix_notes",
        }),
        "wait": payload.get("wait"),
        "allowed": list(payload.get("allowed") or []),
        "reason": str(payload.get("reason", "")),
        "text": str(payload.get("text", "")),
    }


def lease_expired(
    claimed_at: str,
    lease_hours: Optional[float] = None,
    *,
    now: Optional[datetime] = None,
) -> bool:
    """``claimed_at + lease_hours`` expiry check (design.md 7.2 rule 2)."""
    if not claimed_at:
        return False
    hours = float(lease_hours) if lease_hours else float(DEFAULT_LEASE_HOURS)
    try:
        text = str(claimed_at)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        claimed = datetime.fromisoformat(text)
    except ValueError:
        return False
    if claimed.tzinfo is None:
        claimed = claimed.replace(tzinfo=timezone.utc)
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment - claimed > timedelta(hours=hours)


class LedgerClient:
    """Serial read-only client for one project's task pool CLI.

    ``run`` enforces the read-only command whitelist; every cycle's calls are
    serialized through a lock so they never contend with each other (and stay
    clear of the agents' own pool commands, design.md 4.1).
    """

    def __init__(
        self,
        repo_path: str,
        python_executable: Optional[str] = None,
        task_pool_path: Optional[Path] = None,
        *,
        timeout_sec: float = CLI_TIMEOUT_SEC,
        env: Optional[Dict[str, str]] = None,
    ) -> None:
        self.repo_path = str(repo_path)
        self.python = str(python_executable or sys.executable)
        self.task_pool = Path(task_pool_path) if task_pool_path else None
        self.timeout_sec = float(timeout_sec)
        self.env = dict(env) if env is not None else None
        self._lock = threading.Lock()
        #: Count of CLI calls made — used by tests to prove read-only usage.
        self.call_count = 0

    # -- low level ---------------------------------------------------------
    def build_argv(self, args: Sequence[str]) -> List[str]:
        """``<python> <task_pool.py> --repo <主库> <子命令> ...`` (design.md 4)."""
        if self.task_pool is None:
            raise LedgerError("task_pool.py path is not configured")
        argv = [self.python, str(self.task_pool), "--repo", self.repo_path]
        argv.extend(str(a) for a in args)
        return argv

    @staticmethod
    def assert_read_only(args: Sequence[str]) -> None:
        if not args:
            raise LedgerError("Empty pool CLI invocation.")
        command = str(args[0])
        if command in _FORBIDDEN_COMMANDS:
            raise LedgerError(
                "Refusing to run non-read-only pool command: {}".format(command)
            )
        if command not in _READ_ONLY_COMMANDS:
            raise LedgerError("Unknown pool command: {}".format(command))

    def run(self, args: Sequence[str]) -> Any:
        """Run one read-only CLI call; returns parsed JSON or raw text.

        Raises :class:`LedgerError` carrying the original error text on any
        failure, including timeouts (design.md 4.1).
        """
        self.assert_read_only(args)
        argv = self.build_argv(args)
        with self._lock:
            self.call_count += 1
            try:
                proc = subprocess.run(
                    argv,
                    capture_output=True,
                    timeout=self.timeout_sec,
                    creationflags=_no_window_flags(),
                    check=False,
                    env=self.env,
                )
            except subprocess.TimeoutExpired as exc:
                raise LedgerError(
                    "task pool CLI timed out after {}s".format(self.timeout_sec),
                    raw=getattr(exc, "stderr", "") or "",
                ) from exc
            except OSError as exc:
                raise LedgerError("task pool CLI failed to start: {}".format(exc)) from exc
        stdout = _decode(proc.stdout)
        stderr = _decode(proc.stderr)
        if proc.returncode != 0:
            raise LedgerError(parse_cli_error(stderr, stdout), raw=stderr or stdout)
        # `status --human` prints plain text; everything else is JSON.
        if "--human" in [str(a) for a in args]:
            return stdout
        text = stdout.strip()
        if not text:
            raise LedgerError("task pool CLI returned empty output", raw=stderr)
        try:
            return json.loads(text)
        except ValueError as exc:
            raise LedgerError(
                "task pool CLI returned non-JSON output", raw=stdout
            ) from exc

    # -- the design.md 4.1 command surface -----------------------------------
    def get_team(self) -> Dict[str, Any]:
        data = self.run(["team"])
        if not isinstance(data, dict):
            raise LedgerError("team payload is not an object")
        return data

    def get_human_status(self) -> str:
        text = self.run(["status", "--human"])
        return str(text)

    def get_summary(self) -> Dict[str, Any]:
        data = self.run(["status", "--summary"])
        if not isinstance(data, dict):
            raise LedgerError("status --summary payload is not an object")
        return data

    def get_next(self, limit: int = NEXT_LIMIT) -> Dict[str, Any]:
        """``status --next --limit 100`` with truncation detection (4.2 rule 1)."""
        data = self.run(["status", "--next", "--limit", str(int(limit))])
        if not isinstance(data, dict):
            raise LedgerError("status --next payload is not an object")
        items = list(data.get("next") or [])
        skipped = list(data.get("skipped") or [])
        next_count = int(data.get("next_count", len(items)) or 0)
        skipped_count = int(data.get("skipped_count", len(skipped)) or 0)
        data["truncated"] = next_count > len(items) or skipped_count > len(skipped)
        return data

    def watch(self, actor: str) -> Dict[str, Any]:
        """``status --actor <member> --watch`` — ``--watch`` is mandatory."""
        if not actor:
            raise LedgerError("watch requires an actor")
        if actor == PM_ACTOR:
            raise LedgerError("PM is exempt from --watch (design.md 4.2 rule 3)")
        data = self.run(["status", "--actor", actor, "--watch"])
        if not isinstance(data, dict):
            raise LedgerError("watch payload is not an object")
        return data

    def list_open(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Page through ``list --limit 100`` via ``next_offset`` (design.md 4.1)."""
        rows: List[Dict[str, Any]] = []
        offset = 0
        for _ in range(1000):  # hard page cap guards against a broken next_offset
            data = self.run(["list", "--limit", str(int(limit)), "--offset", str(offset)])
            if not isinstance(data, dict):
                raise LedgerError("list payload is not an object")
            page = list(data.get("tasks") or [])
            rows.extend(item for item in page if isinstance(item, dict))
            next_offset = data.get("next_offset")
            if not next_offset:
                break
            offset = int(next_offset)
        return rows

    def show_brief(self, task_id: str) -> Dict[str, Any]:
        data = self.run(["show", str(task_id), "--brief"])
        if not isinstance(data, dict):
            raise LedgerError("show payload is not an object")
        return data

    # -- cycle assembly -------------------------------------------------------
    def read_cycle(
        self,
        *,
        want_human: bool = False,
        participants: Optional[Sequence[str]] = None,
    ) -> LedgerFacts:
        """Read everything one cycle needs, in the design.md 4.1 order.

        ``participants`` overrides the team list when already known (the app
        caches ``team`` and only refreshes the rest each cycle).
        """
        facts = LedgerFacts(initialized=True)
        errors: List[str] = []

        team = self.get_team()
        facts.participants = [str(p) for p in (team.get("participants") or [])]
        facts.roles = dict(team.get("roles") or {})
        facts.pools = dict(team.get("pools") or {})
        facts.merge_owner = [str(m) for m in (team.get("merge_owner") or [])]
        facts.project = str(team.get("project") or "")

        summary = self.get_summary()
        facts.summary = summary

        next_page = self.get_next()
        facts.next_items = list(next_page.get("next") or [])
        facts.skipped_items = list(next_page.get("skipped") or [])
        facts.next_count = int(next_page.get("next_count", 0) or 0)
        facts.skipped_count = int(next_page.get("skipped_count", 0) or 0)
        if next_page.get("truncated"):
            facts.send_blocked = True
            facts.send_block_reason = "status --next 结果被截断，本周期禁止送令"
        elif next_page.get("snapshot_changed"):
            facts.send_blocked = True
            facts.send_block_reason = "账本快照在两次读取之间变化，本周期只刷新界面"

        if want_human:
            try:
                facts.human_text = self.get_human_status()
            except LedgerError as exc:
                errors.append("status --human: {}".format(exc))

        watch_targets = list(participants) if participants is not None else facts.participants
        for actor in watch_targets:
            actor = str(actor)
            if not actor or actor == PM_ACTOR:
                continue  # PM exemption (design.md 4.2 rule 3)
            try:
                facts.watches[actor] = self.watch(actor)
            except LedgerError as exc:
                errors.append("watch {}: {}".format(actor, exc))

        try:
            facts.rows = self.list_open()
        except LedgerError as exc:
            errors.append("list: {}".format(exc))

        facts.lease_hints = self._lease_hints(facts.rows)

        if errors:
            facts.error = "; ".join(errors)
        return facts

    def _lease_hints(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Expired-lease hints for in-progress tasks (UI hint only, 7.2 rule 2)."""
        hints: List[Dict[str, Any]] = []
        for row in rows:
            if str(row.get("status", "")) != "in_progress":
                continue
            task_id = str(row.get("id", ""))
            if not task_id:
                continue
            try:
                brief = self.show_brief(task_id)
            except LedgerError:
                continue  # a failed detail read must not break the cycle
            claimed_at = str(brief.get("claimed_at") or "")
            lease_hours = brief.get("lease_hours")
            if lease_expired(claimed_at, lease_hours if lease_hours else None):
                hints.append(
                    {
                        "task_id": task_id,
                        "owner": str(brief.get("owner") or row.get("owner") or ""),
                        "claimed_at": claimed_at,
                        "lease_hours": float(lease_hours) if lease_hours else DEFAULT_LEASE_HOURS,
                        "hint": "租约已过期，可回收（运行时不代调 reclaim）",
                    }
                )
        return hints


def _decode(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)
