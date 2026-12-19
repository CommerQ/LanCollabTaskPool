#!/usr/bin/env python3
"""
LanCollabTaskPool core deterministic engine (Schema v3).
Zero third-party dependencies (Python 3.9+ stdlib only).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from task_checks import (
    TaskPoolError,
    check_merged,
    content,
    design_path,
    digest,
    git,
    git_snapshot,
    local_path,
    strings,
    validate_evidence,
    verify_command,
    worktree_root,
)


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
        if (parent / "docs" / "tasks" / "tasks.json").exists() or (parent / ".git").exists():
            return parent
    return cwd


@contextlib.contextmanager
def file_lock(lock_path: Path, timeout: float = 10.0):
    """Cross-platform exclusive advisory file lock (Windows + POSIX)."""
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


PARTICIPANT_CHOICES = ("Codex", "Cursor", "CodeBuddy", "OpenCode", "WorkBuddy")


def normalize_participants(names):
    if not strings(names):
        raise TaskPoolError("Select one or more tools. PM is always included separately.")
    if len(names) == 1 and names[0].strip().casefold() == "all":
        return list(PARTICIPANT_CHOICES)
    known = {name.casefold(): name for name in PARTICIPANT_CHOICES}
    selected = []
    for item in names:
        name = " ".join(item.split())
        key = name.casefold()
        if key == "pm":
            continue
        if key == "all" or not re.fullmatch(r"[\w][\w .@()+-]{0,79}", name):
            raise TaskPoolError(f"Invalid participant name: {item!r}. Use a stable tool or instance name.")
        canonical = known.setdefault(key, name)
        if canonical not in selected:
            selected.append(canonical)
    if not selected:
        raise TaskPoolError("Select at least one tool in addition to PM.")
    return selected


def configure_participants(cfg, names, reviewer=None):
    """Keep the preferred specialties, filling gaps only from the chosen team."""
    roles = cfg["roles"]
    solo = len(names) == 1
    if reviewer is None:
        reviewer = "PM" if solo else ("Codex" if "Codex" in names else names[0])
    if reviewer not in (["PM"] if solo else names):
        raise TaskPoolError("Use PM for solo review, or choose a reviewer from the selected participants.")
    custom = [n for n in names if n not in PARTICIPANT_CHOICES]
    roles["reviewer"]["names"] = [reviewer]
    roles["product"]["names"] = ["PM"]
    executors = [name for name in names if name != reviewer]
    for role in ("architect", "developer", "qa"):
        members = [n for n in roles[role]["names"] if n in names] + custom
        if not set(members).intersection(executors):
            members.extend(executors)
        roles[role]["names"] = members
    if len(names) == 2:
        # When both tools were involved in DEV and QA, only the human can sign off QA.
        roles["qa"]["names"] = names.copy()
        roles["qa_reviewer"] = {
            "names": ["PM"],
            "parallel": False,
            "pools": ["qa"],
            "commands": ["done"],
            "can_merge_shared": False,
        }
    for key, hints in cfg["routing_hints"].items():
        role = {"design": "architect", "e2e_qa": "qa"}.get(key, "developer")
        members = roles[role]["names"]
        cfg["routing_hints"][key] = [n for n in hints if n in members] or members.copy()
    cfg["participants"] = names


class TaskPoolEngine:
    def __init__(self, repo_root: Path | None = None, skill_root: Path | None = None):
        self.invocation = (repo_root or Path.cwd()).resolve()
        self.repo_root = find_main_repo_root(self.invocation)
        self.skill_root = (skill_root or Path(__file__).resolve().parent.parent).resolve()
        self.tasks_dir = self.repo_root / "docs" / "tasks"
        self.config_path = self.tasks_dir / "tasks.json"
        self.open_path = self.tasks_dir / "tasks.open.json"
        self.done_index_path = self.tasks_dir / "tasks.done.index.json"
        self.lock_path = self.tasks_dir / "tasks.lock"
        self.journal = self.tasks_dir / "tasks.transaction.json"
        self.archive_dir = self.tasks_dir / "archive"
        self.evidence_dir = self.tasks_dir / "evidence"
        self.milestones_dir = self.tasks_dir / "milestones"
        self.specs_dir = self.tasks_dir / "specs"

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
            for name, value in self._read_json(self.journal).items():
                path = local_path(self.repo_root, name)
                if path.suffix == ".json":
                    self._write_json(path, value)
                elif path.suffix.lower() == ".md":
                    self._write_text(path, value)
                else:
                    raise TaskPoolError(f"Invalid transaction target {name}")
            self.journal.unlink()

    def _load_state(self):
        self._recover()
        return (
            self._read_json(self.config_path),
            self._read_json(self.open_path),
            self._read_json(self.done_index_path),
        )

    def _save_state(self, open_tasks, done_index, extra=None):
        if not extra:
            self._write_json(self.open_path, open_tasks)
            return
        writes = {**extra, self.done_index_path: done_index, self.open_path: open_tasks}
        self._write_json(
            self.journal,
            {path.relative_to(self.repo_root).as_posix(): data for path, data in writes.items()},
        )
        self._recover()

    def _resolve_actor_roles(self, cfg: dict[str, Any], actor: str) -> list[str]:
        matched = []
        for role_name, role_cfg in cfg.get("roles", {}).items():
            if actor in role_cfg.get("names", []):
                matched.append(role_name)
        if not matched:
            raise TaskPoolError(f"Unknown actor '{actor}'. Register in docs/tasks/tasks.json -> roles.")
        return matched

    def _authorize(self, cfg: dict[str, Any], actor: str, command: str, pool: str | None = None) -> str:
        roles = self._resolve_actor_roles(cfg, actor)
        for r in roles:
            rcfg = cfg["roles"][r]
            if command in rcfg.get("commands", []) and (pool is None or pool in rcfg.get("pools", [])):
                return r
        raise TaskPoolError(
            f"Permission denied: actor '{actor}' (roles={roles}) cannot execute '{command}'"
            + (f" on pool '{pool}'." if pool else ".")
        )

    def _effective_skills(self, cfg: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        preset_name = task.get("preset", "general_task")
        if not content(preset_name) or preset_name not in cfg["skill_presets"]:
            raise TaskPoolError(f"Unknown preset: {preset_name}")
        preset = dict(cfg["skill_presets"][preset_name])
        if not strings(preset.get("required_evidence_keys")):
            raise TaskPoolError("Preset requires explicit evidence keys.")
        custom = task.get("custom_skills", {})
        for stage in ("plan", "analyze", "implement", "verify", "review"):
            if not isinstance(custom, dict) or any(
                items != [] and not strings(items)
                for items in (preset.get(stage, []), custom.get(stage, []))
            ):
                raise TaskPoolError(f"Invalid skill list for {stage}")
            base = list(preset.get(stage, []))
            for s in custom.get(stage, []):
                if s not in base:
                    base.append(s)
            preset[stage] = base
        return preset

    def _find_open_task(self, open_tasks: list[dict[str, Any]], task_id: str) -> dict[str, Any]:
        for t in open_tasks:
            if t["id"] == task_id:
                return t
        raise TaskPoolError(f"Active task '{task_id}' not found in tasks.open.json.")

    # ---------- 1. INIT (Bootstrap) ----------

    def init_from_settings(self, project_name, *, participants=None, prompt=None, **options):
        """Resolve first-use preferences before creating files or acquiring the project lock."""
        if (
            not self.config_path.exists()
            and options.get("roles") is not None
            and (
                not isinstance(options["roles"], dict)
                or not {"architect", "developer", "qa", "reviewer"}.issubset(options["roles"])
            )
        ):
            raise TaskPoolError(
                "For a custom role configuration specify reviewer, architect, developer and qa, or use participants."
            )
        return self.init_project(project_name, participants=participants, prompt=prompt, **options)

    def init_project(
        self,
        project_name: str,
        mode: str = "greenfield",
        actor: str | None = None,
        force: bool = False,
        roles=None,
        verify_commands=None,
        skill_fallbacks=None,
        participants=None,
        reviewer=None,
        milestone_exit_commands=None,
        prompt=None,
    ) -> dict[str, Any]:
        if (
            not self.config_path.exists()
            and not self.journal.exists()
            and participants is None
            and roles is None
        ):
            pref = Path.home() / ".config" / "lan-collab-task-pool" / "participants.json"
            data = self._read_json(pref, default={"participants": None})
            if not isinstance(data, dict) or set(data) != {"participants"}:
                raise TaskPoolError(f"Expected a participants setting in {pref}.")
            participants = data["participants"]
            if participants is None and prompt is not None:
                participants = prompt(PARTICIPANT_CHOICES)
            if participants is None:
                return {
                    "status": "needs_participants",
                    "choices": list(PARTICIPANT_CHOICES),
                    "custom_names_allowed": True,
                    "product": "PM",
                    "settings_file": str(pref),
                    "message": "Specify the actual IDE or agent names (custom names allowed) and retry init with participants. PM is automatic.",
                }
        if milestone_exit_commands is not None and not strings(milestone_exit_commands):
            raise TaskPoolError("Provide at least one non-empty milestone integration command.")
        if reviewer is not None and participants is None:
            raise TaskPoolError("Specify participants when choosing a reviewer.")
        if participants is not None:
            participants = normalize_participants(participants)
            if roles is not None:
                raise TaskPoolError("Choose participants or custom roles, not both.")
        with file_lock(self.lock_path):
            self._recover()
            return self._bootstrap(
                project_name,
                mode,
                actor,
                force,
                roles,
                verify_commands,
                skill_fallbacks,
                participants,
                reviewer,
                milestone_exit_commands,
            )

    def _bootstrap(
        self,
        project_name,
        mode,
        actor,
        force,
        roles,
        verify_commands,
        skill_fallbacks,
        participants,
        reviewer,
        milestone_exit_commands,
    ):
        if not content(project_name):
            raise TaskPoolError("Project name required.")
        if mode not in ("greenfield", "brownfield"):
            raise TaskPoolError("Mode must be 'greenfield' or 'brownfield'.")
        if self.config_path.exists():
            if not force:
                raise TaskPoolError("Task pool already initialized. --force only updates explicit options.")
            cfg, tasks, index = self._load_state()
            if cfg.get("project_mode") != mode or cfg.get("project_name") != project_name:
                raise TaskPoolError("Existing pool cannot change mode or project via --force.")
            self._authorize(
                cfg, actor if actor is not None else cfg["roles"]["reviewer"]["names"][0], "init"
            )
            if "participants" in cfg and roles is not None:
                raise TaskPoolError("This project uses participants. Change the participant list instead.")
            if milestone_exit_commands is not None:
                cfg["workspace_policy"]["milestone_exit_commands"] = milestone_exit_commands
            if participants is not None and (
                participants != cfg.get("participants")
                or reviewer is not None
                and [reviewer] != cfg["roles"]["reviewer"]["names"]
            ):
                if "participants" not in cfg:
                    raise TaskPoolError(
                        "Existing custom roles must be preserved. Use the project's roles settings."
                    )
                if any(t["status"] not in ("pending", "deferred") for t in tasks):
                    raise TaskPoolError("Finish or release active tasks before changing participants.")
                if len(participants) == 1 and any(
                    t["pool"] == "qa" or t.get("on_done_spawn") for t in tasks
                ):
                    raise TaskPoolError("Independent QA still required. Keep at least two tools.")
                template = self._read_json(self.skill_root / "templates/tasks.json")
                cfg.update(roles=template["roles"], routing_hints=template["routing_hints"])
                configure_participants(cfg, participants, reviewer)
            self._configure(cfg, roles, verify_commands, skill_fallbacks)
            self._write_json(self.config_path, cfg)
            return {
                "status": "updated",
                "open_count": len(tasks),
                "done_count": len(index),
                **self._team(cfg),
            }
        if (
            self.open_path.exists()
            or self.done_index_path.exists()
            or any(self.archive_dir.glob("done.*.json"))
        ):
            raise TaskPoolError("Orphaned task data detected. Restore its config before initialization.")
        tpl_dir = self.skill_root / "templates"
        cfg = self._read_json(tpl_dir / "tasks.json")
        cfg.update(project_name=project_name, project_mode=mode)
        if milestone_exit_commands is not None:
            cfg["workspace_policy"]["milestone_exit_commands"] = milestone_exit_commands
        if participants is not None:
            configure_participants(cfg, participants, reviewer)
            if actor is None:
                actor = "Codex" if "Codex" in participants else cfg["roles"]["architect"]["names"][0]
            self._authorize(cfg, actor, "init")
        self._configure(cfg, roles, verify_commands, skill_fallbacks)
        if roles:
            if actor is None:
                actor = cfg["roles"]["reviewer"]["names"][0]
            self._authorize(cfg, actor, "init")
            for key, hints in cfg["routing_hints"].items():
                role = {"design": "architect", "e2e_qa": "qa"}.get(key, "developer")
                selected = cfg["roles"][role]["names"]
                cfg["routing_hints"][key] = [n for n in hints if n in selected] or selected.copy()
        for d in (
            self.tasks_dir,
            self.archive_dir,
            self.evidence_dir,
            self.evidence_dir / "logs",
            self.evidence_dir / "screenshots",
            self.milestones_dir,
            self.specs_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        existing_wbs = (self.tasks_dir / "TASK-00-WBS.md").exists()
        existing_audit = (self.milestones_dir / "M0-存量架构摸底.md").exists()
        for rel in ("RULES.md", "TASK-00-WBS.md"):
            src = tpl_dir / rel
            dst = self.tasks_dir / rel
            if src.exists() and not dst.exists():
                self._write_text(dst, src.read_text("utf8").replace("{{PROJECT_NAME}}", project_name))

        now = utc_now_iso()
        if mode == "greenfield":
            seed = {
                "id": "DES-001",
                "pool": "design",
                "milestone_id": "M0",
                "milestone_title": "总体架构与WBS规划",
                "target_doc": "docs/tasks/TASK-00-WBS.md",
                "title": "撰写项目总体架构、技术选型与 WBS 里程碑规划",
                "priority": "P0",
                "scope": "M",
                "status": "pending",
                "owner": None,
                "claimed_at": None,
                "lease_hours": 4,
                "depends_on": [],
                "preset": "system_design",
                "acceptance_criteria": [
                    "完成 docs/tasks/TASK-00-WBS.md 总体架构图与里程碑阶段规划",
                    "创建 M1 阶段设计任务（如 DES-002）并明确接口契约范围",
                ],
                "evidence_ref": None,
                "created_at": now,
                "updated_at": now,
                "history": [{"at": now, "actor": actor, "action": "init_seed_greenfield"}],
            }
        else:
            m0_doc = self.milestones_dir / "M0-存量架构摸底.md"
            tpl_m0 = tpl_dir / "milestones" / "M0-brownfield-audit.template.md"
            if tpl_m0.exists() and not m0_doc.exists():
                shutil.copy2(tpl_m0, m0_doc)
            seed = {
                "id": "DES-AUDIT-001",
                "pool": "design",
                "milestone_id": "M0",
                "milestone_title": "存量架构摸底",
                "target_doc": "docs/tasks/milestones/M0-存量架构摸底.md",
                "title": "运行 CodeGraph 扫描存量代码依赖图与高危耦合文件基线",
                "priority": "P0",
                "scope": "M",
                "status": "pending",
                "owner": None,
                "claimed_at": None,
                "lease_hours": 4,
                "depends_on": [],
                "preset": "brownfield_audit",
                "acceptance_criteria": [
                    "使用 codegraph 导出核心模块调用链与技术债基线",
                    "列出高危耦合文件清单与新旧接口兼容策略",
                    "更新 TASK-00-WBS.md 并拆解后续设计/重构任务",
                ],
                "evidence_ref": None,
                "created_at": now,
                "updated_at": now,
                "history": [{"at": now, "actor": actor, "action": "init_seed_brownfield"}],
            }
        seed["template_hash"] = (
            digest(design_path(self.repo_root, seed))
            if not (existing_wbs if mode == "greenfield" else existing_audit)
            else None
        )

        gitignore = self.repo_root / ".gitignore"
        old = gitignore.read_text("utf8") if gitignore.exists() else ""
        entries = [
            "docs/tasks/tasks.lock",
            "docs/tasks/tasks.transaction.json",
            "docs/tasks/*.tmp",
            "docs/tasks/archive/*.tmp",
        ]
        missing = [entry for entry in entries if entry not in old.splitlines()]
        if missing:
            self._write_text(gitignore, old.rstrip() + "\n" + "\n".join(missing) + "\n")

        snippet_src = tpl_dir / "AGENTS-SNIPPET.md"
        agents_md = self.repo_root / "AGENTS.md"
        marker = "<!-- BEGIN LANCOLLABTASKPOOL RULES -->"
        if snippet_src.exists():
            snippet_text = snippet_src.read_text(encoding="utf-8").strip()
            if agents_md.exists():
                existing = agents_md.read_text(encoding="utf-8")
                if marker not in existing:
                    agents_md.write_text(existing.rstrip() + "\n\n" + snippet_text + "\n", encoding="utf-8")
            else:
                agents_md.write_text(snippet_text + "\n", encoding="utf-8")

        self._save_state([seed], {}, {self.config_path: cfg})
        return {
            "status": "initialized",
            **self._team(cfg),
            "repo_root": str(self.repo_root),
            "mode": mode,
            "seed_task": "DES-001" if mode == "greenfield" else "DES-AUDIT-001",
            "detected_skills": self._detect_local_skills(),
        }

    @staticmethod
    def _team(cfg):
        return {
            "participants": cfg.get(
                "participants",
                list(
                    dict.fromkeys(
                        n
                        for role, rc in cfg["roles"].items()
                        if role != "product"
                        for n in rc["names"]
                        if n != "PM"
                    )
                ),
            ),
            "role_members": {k: v["names"] for k, v in cfg["roles"].items()},
            "milestone_exit_commands": cfg["workspace_policy"].get("milestone_exit_commands", []),
        }

    @staticmethod
    def _configure(cfg, roles, verify_commands, skill_fallbacks):
        for mapping in (roles, verify_commands, skill_fallbacks):
            if mapping is not None and not isinstance(mapping, dict):
                raise TaskPoolError("Initialization options must be objects.")
        if roles and roles.get("product", ["PM"]) != ["PM"]:
            raise TaskPoolError("The product role is reserved for PM.")
        for role, names in (roles or {}).items():
            if role not in cfg["roles"] or not strings(names):
                raise TaskPoolError(f"Invalid role or names: {role}")
            cfg["roles"][role]["names"] = names
        if not any(
            a != b for a in cfg["roles"]["architect"]["names"] for b in cfg["roles"]["reviewer"]["names"]
        ):
            raise TaskPoolError("Design requires an independent reviewer.")
        for name, commands in (verify_commands or {}).items():
            if name not in cfg["skill_presets"] or not strings(commands):
                raise TaskPoolError(f"Invalid verification preset or commands: {name}")
            cfg["completeness_gate"]["verify_commands_by_preset"][name] = commands
        if skill_fallbacks is not None:
            if not all(content(v) for v in skill_fallbacks.values()):
                raise TaskPoolError("Specify a fallback method for each skill.")
            cfg["workspace_policy"]["skill_fallbacks"] = skill_fallbacks

    def _detect_local_skills(self) -> dict[str, bool]:
        candidates = ["codegraph", "superpowers", "impeccable", "playwright", "context7"]
        skill_dirs = [
            Path.home() / ".codex" / "skills",
            Path.home() / ".agents" / "skills",
            self.repo_root / ".agents" / "skills",
            self.repo_root / ".codex" / "skills",
        ]
        found: dict[str, bool] = {}
        for name in candidates:
            exists_on_disk = any((base / name).exists() for base in skill_dirs)
            in_path = shutil.which(name) is not None
            found[name] = exists_on_disk or in_path
        return found

    # ---------- 2. ADD (Task Intake with Doc Freeze & Scope Guardrail) ----------

    def add_task(self, actor: str, task_payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(task_payload, dict):
            raise TaskPoolError("Task payload must be an object.")
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
            pool = task_payload.get("pool", "dev")
            if not content(pool) or pool not in cfg.get("pools", {}):
                raise TaskPoolError(f"Unknown pool '{pool}'.")
            self._authorize(cfg, actor, "add", pool=pool)

            task = self._build_task(cfg, actor, task_payload, open_tasks, done_index)
            open_tasks.append(task)
            self._save_state(open_tasks, done_index)
            return {"status": "added", "task": task}

    def _build_task(self, cfg, actor, task_payload, open_tasks, done_index):
        pool = task_payload.get("pool", "dev")
        if len(cfg.get("participants", [])) == 1 and (
            pool == "qa" or task_payload.get("on_done_spawn") is not None
        ):
            raise TaskPoolError(
                "Independent QA requires another tool. Add a tester, or include checks in DEV for PM review."
            )
        tid = task_payload.get("id")
        if not content(tid):
            raise TaskPoolError("Task 'id' is required.")
        if any(t["id"] == tid for t in open_tasks) or tid in done_index:
            raise TaskPoolError(f"Duplicate task ID '{tid}'.")

        if not content(task_payload.get("scope", "M")):
            raise TaskPoolError("Invalid scope.")
        scope = task_payload.get("scope", "M").upper()
        if pool == "dev" and scope not in ("S", "M"):
            raise TaskPoolError(
                f"Task '{tid}' has scope '{scope}'. Dev tasks must be split into 'S' (1-2 files) or 'M' (3-5 files)."
            )

        now = utc_now_iso()
        task = {
            "id": tid,
            "pool": pool,
            "milestone_id": task_payload.get("milestone_id", "M1"),
            "milestone_title": task_payload.get("milestone_title", "默认阶段"),
            "milestone_doc": task_payload.get("milestone_doc"),
            "spec_doc": task_payload.get("spec_doc"),
            "target_doc": task_payload.get("target_doc"),
            "title": task_payload.get("title", ""),
            "priority": task_payload.get("priority", "P1"),
            "scope": scope,
            "files_likely_touched": task_payload.get("files_likely_touched", []),
            "status": "pending",
            "owner": None,
            "claimed_at": None,
            "lease_hours": task_payload.get(
                "lease_hours", cfg.get("workspace_policy", {}).get("default_lease_hours", 4)
            ),
            "worktree_branch": None,
            "depends_on": task_payload.get("depends_on", []),
            "preset": task_payload.get(
                "preset",
                {"design": "system_design", "dev": "backend_feature", "qa": "e2e_qa"}.get(
                    pool, "general_task"
                ),
            ),
            "custom_skills": task_payload.get("custom_skills", {}),
            "acceptance_criteria": task_payload.get("acceptance_criteria", []),
            "on_done_spawn": task_payload.get("on_done_spawn"),
            "evidence_ref": None,
            "created_at": now,
            "updated_at": now,
            "history": [{"at": now, "actor": actor, "action": "add"}],
        }
        if not task["acceptance_criteria"]:
            raise TaskPoolError(f"Task '{tid}' must define non-empty 'acceptance_criteria'.")

        self._validate_definition(cfg, task, open_tasks, done_index)
        if pool == "qa":
            dev_ids = {t["id"] for t in open_tasks if t["pool"] == "dev"} | {
                tid for tid, meta in done_index.items() if meta["pool"] == "dev"
            }
            task["required_dependencies"] = [d for d in task["depends_on"] if d in dev_ids]
            if not task["required_dependencies"]:
                raise TaskPoolError("QA must reference an existing DEV task under test.")
        return task

    def split_task(self, task_id, actor, children, lease_id=None):
        """Atomically fan out an owned task. The original remains the integration gate."""
        if not isinstance(children, list) or len(children) < 2:
            raise TaskPoolError("Provide at least two child task objects.")
        with file_lock(self.lock_path):
            cfg, tasks, index = self._load_state()
            parent = self._find_open_task(tasks, task_id)
            pool = parent["pool"]
            self._authorize(cfg, actor, "split", pool)
            if (
                pool not in ("design", "dev")
                or parent["status"] != "in_progress"
                or parent["owner"] != actor
            ):
                raise TaskPoolError("Only the current owner of an active design or dev task may split it.")
            self._check_lease(parent, lease_id)
            self._ready(cfg, parent, tasks, index)
            ids = []
            inherited = parent["depends_on"]
            for child in children:
                if (
                    not isinstance(child, dict)
                    or child.get("pool", pool) != pool
                    or child.get("milestone_id", parent["milestone_id"]) != parent["milestone_id"]
                ):
                    raise TaskPoolError("Children must use the same pool and milestone.")
                deps = child.get("depends_on", [])
                if deps != [] and not strings(deps):
                    raise TaskPoolError("Invalid child dependencies.")
                data = {
                    key: parent[key]
                    for key in ("milestone_id", "milestone_title", "priority", "preset", "spec_doc")
                    if key in parent
                }
                if pool == "dev":
                    data["milestone_doc"] = parent.get("milestone_doc")
                data.update(child, pool=pool, depends_on=list(dict.fromkeys(inherited + deps)))
                t = self._build_task(cfg, actor, data, tasks, index)
                t.update(parent_id=task_id, required_dependencies=inherited.copy())
                tasks.append(t)
                ids.append(t["id"])
            for child in tasks[-len(ids) :]:
                if set(child["depends_on"]) - set(inherited) - set(ids):
                    raise TaskPoolError("Additional dependencies must reference sibling tasks.")
            now = utc_now_iso()
            parent.setdefault("child_ids", []).extend(ids)
            parent.update(
                status="pending",
                owner=None,
                claimed_at=None,
                worktree_branch=None,
                updated_at=now,
                depends_on=inherited + ids,
                required_dependencies=inherited + ids,
            )
            parent["history"].append({"at": now, "actor": actor, "action": "split", "children": ids})
            if any(set(ids).intersection(cycle) for cycle in self._detect_dependency_cycles(tasks)):
                raise TaskPoolError("Split introduces a dependency cycle.")
            self._save_state(tasks, index)
            return {"status": "split", "task_id": task_id, "child_ids": ids, "parent_status": "pending"}

    # ---------- 3. CLAIM & RELEASE (With Conflict Warning & Lease TTL) ----------

    def _validate_definition(self, cfg, task, tasks, index):
        pool = task["pool"]
        tid = task["id"]
        if (
            not content(tid)
            or not tid.startswith(cfg["pools"][pool]["prefix"])
            or not re.fullmatch("[A-Za-z0-9_-]+", tid)
        ):
            raise TaskPoolError(f"Invalid task ID for {pool}: {tid}")
        if not re.fullmatch("[A-Za-z0-9_-]+", str(task["milestone_id"])) or not strings(
            task["acceptance_criteria"]
        ):
            raise TaskPoolError("Invalid milestone_id or acceptance_criteria.")
        if not isinstance(task["lease_hours"], (int, float)) or not 0 < task["lease_hours"] <= 8760:
            raise TaskPoolError("Invalid lease duration.")
        if pool == "design":
            doc = design_path(self.repo_root, task)
            if any(
                t["pool"] == "design" and t["id"] != tid and design_path(self.repo_root, t) == doc
                for t in tasks
            ):
                raise TaskPoolError("Design document already assigned.")
            if any(
                v.get("frozen_doc") and local_path(self.repo_root, v["frozen_doc"]) == doc
                for v in index.values()
            ):
                raise TaskPoolError("Document frozen. Reopen its design task first.")
        self._write_paths(task)
        self._effective_skills(cfg, task)
        self._commands(cfg, task)
        deps = task["depends_on"]
        if deps != [] and not strings(deps) or tid in deps:
            raise TaskPoolError("Invalid dependencies.")
        if pool == "qa" and not deps:
            raise TaskPoolError("QA must depend on the DEV task under test.")
        if not set(task.get("required_dependencies", [])).issubset(deps):
            raise TaskPoolError("Cannot remove required dependencies.")
        if pool == "dev":
            if task["files_likely_touched"] != [] and not strings(task["files_likely_touched"]):
                raise TaskPoolError("Invalid files_likely_touched.")
            if (
                task["scope"] not in ("S", "M")
                or len(task["files_likely_touched"]) > {"S": 2, "M": 5}[task["scope"]]
            ):
                raise TaskPoolError("Split oversized DEV task.")
            design_ids = {t["id"] for t in tasks if t["pool"] == "design"} | {
                k for k, v in index.items() if v["pool"] == "design"
            }
            if not design_ids.intersection(deps):
                raise TaskPoolError("A DEV task must depend on an existing DES-* task.")
            if cfg.get("project_mode") == "brownfield":
                self._require_frozen(index.get("DES-AUDIT-001", {}))
                if "DES-AUDIT-001" not in deps:
                    raise TaskPoolError("Brownfield DEV must include DES-AUDIT-001.")
                designs = [t for t in tasks if t["id"] in deps] + [
                    index[d] for d in deps if d in index and d != "DES-AUDIT-001"
                ]
                if not any(
                    d["pool"] == "design" and d["milestone_id"] == task["milestone_id"] for d in designs
                ):
                    raise TaskPoolError(
                        "Brownfield DEV requires a matching milestone design in addition to the audit."
                    )
        spawn = task.get("on_done_spawn")
        if spawn is not None:
            if (
                pool != "dev"
                or not isinstance(spawn, dict)
                or spawn.get("pool", "qa") != "qa"
                or not content(spawn.get("id"))
            ):
                raise TaskPoolError("Only DEV may spawn a named QA task.")
            self._validate_definition(cfg, self._qa_task(task, spawn, "preview"), tasks, index)

    @staticmethod
    def _commands(cfg, task):
        cmds = cfg["completeness_gate"]["verify_commands_by_preset"].get(task["preset"], [])
        if (cfg["pools"][task["pool"]]["isolation"] == "git_worktree" or cmds) and not strings(cmds):
            raise TaskPoolError(f"Set verification commands for {task['preset']}.")
        return cmds

    def _require_frozen(self, meta):
        if not meta.get("frozen") or not meta.get("frozen_doc"):
            raise TaskPoolError("Design is not frozen or needs re-review.")
        path = local_path(self.repo_root, meta["frozen_doc"])
        if digest(path) != meta.get("doc_hash") or "Status: FROZEN" not in path.read_text("utf8"):
            raise TaskPoolError(f"Frozen design changed: {path}")
        return path

    def _archived(self, tid, meta, cache):
        name = meta.get("archive_file")
        if not name or name != f"archive/done.{meta.get('milestone_id')}.json":
            raise TaskPoolError(f"Missing archive reference: {tid}")
        if name not in cache:
            records = self._read_json(self.tasks_dir / name, default=[])
            if not isinstance(records, list):
                raise TaskPoolError(f"Invalid archive: {name}")
            by_id = {}
            for record in records:
                if not isinstance(record, dict) or not content(record.get("id")) or record["id"] in by_id:
                    raise TaskPoolError(f"Invalid or duplicate archive entry: {name}")
                by_id[record["id"]] = record
            cache[name] = by_id
        record = cache[name].get(tid)
        if (
            not record
            or record.get("status") != "done"
            or any(
                meta.get(key) != record.get(key)
                for key in (
                    "pool",
                    "milestone_id",
                    "finished_at",
                    "depends_on",
                    "completion_id",
                    "dependency_versions",
                    "submitted_commit",
                )
            )
            or ("owner" in meta and meta["owner"] != record.get("owner"))
        ):
            raise TaskPoolError(f"Missing or inconsistent archive record: {tid}")
        return record

    @staticmethod
    def _versions(task, index):
        return {
            d: index[d].get("completion_id")
            or index[d].get("submitted_commit")
            or index[d].get("finished_at")
            for d in task["depends_on"]
        }

    def _check_completions(self, ids, index, checked, archives=None):
        archives = {} if archives is None else archives
        # Follow archived dependencies as well, e.g. QA -> DEV -> reopened design.
        pending = list(ids)
        visited = set()
        while pending:
            tid = pending.pop()
            if tid in checked or tid in visited:
                continue
            if tid not in index:
                raise TaskPoolError(f"Reopened dependency: {tid}")
            visited.add(tid)
            meta = index[tid]
            if meta["pool"] == "design":
                self._require_frozen(meta)
            for dep, expected in meta.get("design_hashes", {}).items():
                if index.get(dep, {}).get("doc_hash") != expected:
                    raise TaskPoolError(f"Design changed or reopened: {dep}")
            if "dependency_versions" in meta and (
                any(d not in index for d in meta["depends_on"])
                or self._versions(meta, index) != meta["dependency_versions"]
            ):
                raise TaskPoolError(f"Upstream completion changed: {tid}")
            pending.extend(meta.get("depends_on", []))
        for tid in visited:
            self._archived(tid, index[tid], archives)
        checked.update(visited)

    def _ready(self, cfg, task, tasks, index, archives=None):
        self._validate_definition(cfg, task, tasks, index)
        unmet = [d for d in task["depends_on"] if d not in index]
        if unmet:
            raise TaskPoolError(f"Cannot use {task['id']}: unmet dependencies {unmet}")
        self._check_completions(task["depends_on"], index, set(), archives)
        if "dependency_versions" in task and self._versions(task, index) != task["dependency_versions"]:
            raise TaskPoolError("Upstream completion changed. Release and claim again.")
        docs = {
            local_path(self.repo_root, index[d]["frozen_doc"])
            for d in task["depends_on"]
            if index[d]["pool"] == "design"
        }
        if (
            task["pool"] == "dev"
            and task.get("milestone_doc")
            and local_path(self.repo_root, task["milestone_doc"]) not in docs
        ):
            raise TaskPoolError("milestone_doc must correspond to a frozen dependency.")
        if task.get("design_hashes") is not None and task["design_hashes"] != self._design_hashes(
            task, index
        ):
            raise TaskPoolError("Design changed. Release and claim again.")

    @staticmethod
    def _design_hashes(task, index):
        return {dep: index[dep]["doc_hash"] for dep in task["depends_on"] if index[dep]["pool"] == "design"}

    def _qa_authors(self, task, index, archives):
        if task["pool"] != "qa":
            return set()
        pending = list(task["depends_on"])
        seen, authors = set(), set()
        while pending:
            tid = pending.pop()
            if tid in seen:
                continue
            seen.add(tid)
            meta = index.get(tid)
            if not meta:
                raise TaskPoolError(f"Cannot determine QA authors for {tid}.")
            if meta["pool"] == "dev":
                author = self._archived(tid, meta, archives).get("owner")
                if not content(author):
                    raise TaskPoolError(f"Missing DEV owner: {tid}")
                authors.add(author)
            pending.extend(meta.get("depends_on", []))
        if not authors:
            raise TaskPoolError("QA requires a DEV dependency under test.")
        return authors

    @staticmethod
    def _members(cfg, pool, command):
        return list(
            dict.fromkeys(
                name
                for role in cfg["roles"].values()
                if pool in role["pools"] and command in role["commands"]
                for name in role["names"]
            )
        )

    def _write_paths(self, task):
        """Return canonical project-relative reservations. Empty worktree scope is exclusive."""
        if task["pool"] == "design":
            return {design_path(self.repo_root, task).relative_to(self.repo_root).as_posix().casefold()}
        paths = task.get("files_likely_touched", [])
        if paths != [] and not strings(paths):
            raise TaskPoolError("Expected a list of project-relative paths.")
        return {
            local_path(self.repo_root, p.replace("\\", "/"))
            .relative_to(self.repo_root)
            .as_posix()
            .casefold()
            for p in paths
        }

    @staticmethod
    def _covers(parent, path):
        return path == parent or path.startswith(parent + "/")

    def _check_reservations(self, task, tasks, changed=(), evidence=()):
        paths = self._write_paths(task)
        if changed:
            actual = {p.replace("\\", "/").casefold() for p in changed}
            if paths:
                proof = {p.replace("\\", "/").casefold() for p in evidence}
                outside = [
                    p
                    for p in actual
                    if not any(self._covers(r, p) for r in paths)
                    and not (
                        p in proof
                        and p.endswith((".json", ".log", ".png", ".jpg", ".webp", ".txt", ".html", ".xml"))
                    )
                    and not p.startswith("docs/tasks/evidence/")
                ]
                if outside:
                    raise TaskPoolError(
                        f"Changes outside reserved paths: {sorted(outside)}. Release and triage --files before retrying."
                    )
            paths |= actual
        for other in tasks:
            if task["id"] == other["id"] or other["status"] not in ("in_progress", "blocked", "in_review"):
                continue
            reserved = self._write_paths(other)
            exclusive = (
                task["pool"] != "design"
                and other["pool"] != "design"
                and (not task.get("files_likely_touched") or not reserved)
            )
            reserved.update(p.replace("\\", "/").casefold() for p in other.get("changed_paths", []) if p)
            common = sorted(
                p for p in paths if any(self._covers(r, p) or self._covers(p, r) for r in reserved)
            )
            if exclusive or common:
                raise TaskPoolError(
                    f"Write conflict with {other['id']} ({other['owner']}, {other['status']}): {common or 'undeclared scope requires exclusive access'}. Wait or triage --files."
                )

    def _prepare_claim(self, cfg, task, tasks, done_index, actor=None, archives=None):
        archives = {} if archives is None else archives
        if actor is not None:
            self._authorize(cfg, actor, "claim", task["pool"])
        task.pop("design_hashes", None)
        task.pop("dependency_versions", None)
        self._ready(cfg, task, tasks, done_index, archives)
        excluded = self._qa_authors(task, done_index, archives)
        if actor in excluded:
            raise TaskPoolError("DEV authors cannot test their own changes.")
        reviewers = set(self._members(cfg, task["pool"], "done")) - excluded
        eligible = [
            n for n in self._members(cfg, task["pool"], "claim") if n not in excluded and reviewers - {n}
        ]
        if actor is not None and actor not in eligible:
            raise TaskPoolError(
                "No independent reviewer available. Choose a different owner or add a reviewer."
            )
        self._check_reservations(task, tasks)
        if eligible and cfg["pools"][task["pool"]]["isolation"] == "git_worktree":
            branch = git(self.repo_root, "branch", "--show-current")
            configured = cfg["workspace_policy"].get("base_branch")
            if (
                not branch
                or branch.startswith(cfg["workspace_policy"].get("branch_prefix", "feat/"))
                or configured
                and configured != branch
            ):
                raise TaskPoolError("Check out the integration branch in the primary worktree.")
            task.update(base_branch=branch, base_commit=git(self.repo_root, "rev-parse", "HEAD"))
            for dep in task["depends_on"]:
                if done_index[dep].get("submitted_commit"):
                    check_merged(self.repo_root, done_index[dep])
        return eligible

    def claim_task(self, task_id: str, actor: str) -> dict[str, Any]:
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
            task = self._find_open_task(open_tasks, task_id)

            if task["status"] != "pending":
                raise TaskPoolError(f"Cannot claim '{task_id}': current status is '{task['status']}'.")

            self._prepare_claim(cfg, task, open_tasks, done_index, actor)
            task["dependency_versions"] = self._versions(task, done_index)
            task["design_hashes"] = self._design_hashes(task, done_index)

            now = utc_now_iso()
            pool_cfg = cfg["pools"][task["pool"]]
            isolation = pool_cfg.get("isolation", "git_worktree")
            branch_prefix = cfg.get("workspace_policy", {}).get("branch_prefix", "feat/")
            wt_prefix = cfg.get("workspace_policy", {}).get("worktree_prefix", "../wt-")

            task["status"] = "in_progress"
            task["owner"] = actor
            task["claimed_at"] = now
            task["updated_at"] = now
            attempt = 1 + sum(h["action"] == "claim" for h in task["history"])
            slot = task_id if attempt == 1 else f"{task_id}.r{attempt}"
            task.update(lease_id=uuid.uuid4().hex, lease_version=attempt)
            task.pop("changed_paths", None)
            task["worktree_slot"] = slot
            task["worktree_branch"] = f"{branch_prefix}{slot}" if isolation == "git_worktree" else None
            task["history"].append(
                {"at": now, "actor": actor, "action": "claim", "lease_id": task["lease_id"]}
            )

            skills = self._effective_skills(cfg, task)
            self._save_state(open_tasks, done_index)
            wt_cmd = (
                f"git worktree add {wt_prefix}{slot} -b {branch_prefix}{slot} {task['base_commit']}"
                if isolation == "git_worktree"
                else "NONE (edit design markdown directly in main workspace)"
            )
            return {
                "status": "in_progress",
                "task_id": task_id,
                "actor": actor,
                "lease_hours": task["lease_hours"],
                "lease_id": task["lease_id"],
                "lease_version": attempt,
                "acceptance_criteria": task["acceptance_criteria"],
                "base_commit": task.get("base_commit"),
                "skill_fallbacks": cfg["workspace_policy"].get("skill_fallbacks", {}),
                "isolation": isolation,
                "worktree_command": wt_cmd,
                "milestone_doc": task.get("milestone_doc"),
                "spec_doc": task.get("spec_doc") or task.get("target_doc"),
                "required_skills": skills,
                "conflict_warnings": [],
                "reserved_paths": sorted(self._write_paths(task)),
                "depends_on": task["depends_on"],
            }

    @staticmethod
    def _check_lease(task, lease_id):
        # Keep first-claim callers compatible. A later lease must be identified explicitly.
        if lease_id is None and task.get("lease_version", 1) == 1:
            return
        if not lease_id or lease_id != task.get("lease_id"):
            raise TaskPoolError("Missing or stale lease. Use --lease-id from the latest claim.")

    def release_task(self, task_id: str, actor: str, reason: str = "", lease_id=None) -> dict[str, Any]:
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
            task = self._find_open_task(open_tasks, task_id)
            role = self._authorize(cfg, actor, "release", pool=task["pool"])

            if task["status"] != "in_progress":
                raise TaskPoolError(f"Cannot release '{task_id}': status is '{task['status']}'.")

            if task["owner"] != actor and role != "reviewer":
                raise TaskPoolError(
                    f"Only current owner '{task['owner']}' or a 'reviewer' can release '{task_id}'."
                )

            now = utc_now_iso()
            if (
                task["owner"] != actor
                and (parse_iso(now) - parse_iso(task["claimed_at"])).total_seconds()
                <= task["lease_hours"] * 3600
            ):
                raise TaskPoolError("Cannot reclaim an unexpired lease.")
            if task["owner"] == actor:
                self._check_lease(task, lease_id)
            prev_owner = task["owner"]
            task["status"] = "pending"
            task["owner"] = None
            task["claimed_at"] = None
            task["worktree_branch"] = None
            task["updated_at"] = now
            task["history"].append(
                {"at": now, "actor": actor, "action": "release", "prev_owner": prev_owner, "reason": reason}
            )
            self._save_state(open_tasks, done_index)
            return {"status": "released", "task_id": task_id, "previous_owner": prev_owner}

    # ---------- 4. BLOCK / UNBLOCK / TRIAGE ----------

    def block_task(self, task_id: str, actor: str, reason: str, lease_id=None) -> dict[str, Any]:
        if not reason.strip():
            raise TaskPoolError("Blocking reason is required.")
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
            task = self._find_open_task(open_tasks, task_id)
            role = self._authorize(cfg, actor, "block", pool=task["pool"])
            if task["status"] != "in_progress":
                raise TaskPoolError(f"Cannot block '{task_id}' from status '{task['status']}'.")
            if task["owner"] != actor and role != "reviewer":
                raise TaskPoolError(f"Only owner '{task['owner']}' or reviewer can block '{task_id}'.")

            now = utc_now_iso()
            self._check_lease(task, lease_id)
            task["status"] = "blocked"
            task["updated_at"] = now
            task["history"].append({"at": now, "actor": actor, "action": "block", "reason": reason})
            self._save_state(open_tasks, done_index)
            return {"status": "blocked", "task_id": task_id, "reason": reason}

    def unblock_task(self, task_id: str, actor: str, note: str = "") -> dict[str, Any]:
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
            task = self._find_open_task(open_tasks, task_id)
            self._authorize(cfg, actor, "unblock", pool=task["pool"])
            if task["status"] != "blocked":
                raise TaskPoolError(f"Cannot unblock '{task_id}' from status '{task['status']}'.")

            now = utc_now_iso()
            versions = task.pop("dependency_versions", None)
            stale = task.pop("design_hashes", {})
            self._ready(cfg, task, open_tasks, done_index)
            current = self._versions(task, done_index)
            if (
                stale != self._design_hashes(task, done_index)
                or versions is not None
                and versions != current
            ):
                task.update(status="pending", owner=None, claimed_at=None, worktree_branch=None)
            else:
                task.update(
                    status="in_progress", claimed_at=now, design_hashes=stale, dependency_versions=current
                )
            task["updated_at"] = now
            task["history"].append({"at": now, "actor": actor, "action": "unblock", "note": note})
            self._save_state(open_tasks, done_index)
            return {"status": "unblocked", "task_id": task_id, "new_status": task["status"]}

    def triage_task(
        self,
        task_id: str,
        actor: str,
        priority: str | None = None,
        defer: bool | None = None,
        depends_on: list[str] | None = None,
        files: list[str] | None = None,
    ) -> dict[str, Any]:
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
            task = self._find_open_task(open_tasks, task_id)
            self._authorize(cfg, actor, "triage", pool=task["pool"])

            if task["status"] not in ("pending", "deferred"):
                raise TaskPoolError(
                    f"Triage only allowed in 'pending' or 'deferred', got '{task['status']}'."
                )

            now = utc_now_iso()
            if files is not None:
                if task["pool"] == "design" or not strings(files):
                    raise TaskPoolError("Specify write paths for a pending DEV or QA task.")
                task["files_likely_touched"] = files
            if priority:
                task["priority"] = priority
            if depends_on is not None:
                task["depends_on"] = depends_on
            if defer is True:
                task["status"] = "deferred"
            elif defer is False and task["status"] == "deferred":
                task["status"] = "pending"

            task["updated_at"] = now
            self._validate_definition(cfg, task, open_tasks, done_index)
            task["history"].append(
                {"at": now, "actor": actor, "action": "triage", "depends_on": task["depends_on"]}
            )
            self._save_state(open_tasks, done_index)
            return {"status": "triaged", "task_id": task_id, "new_status": task["status"]}

    # ---------- 5. SUBMIT (4-Tier Completeness Gate L1 + L2) ----------

    @staticmethod
    def _check_seed(task, tasks, index):
        if (
            task["id"] == "DES-001"
            and task["history"][0]["action"] == "init_seed_greenfield"
            and not any(
                x["pool"] == "design" and x["milestone_id"] == "M1" for x in [*tasks, *index.values()]
            )
        ):
            raise TaskPoolError("Create the M1 design task before submitting DES-001.")

    def submit_task(
        self,
        task_id: str,
        actor: str,
        evidence_path: str,
        worktree_dir: str | None = None,
        skip_verify_cmd: bool = False,
        lease_id: str | None = None,
    ) -> dict[str, Any]:
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
            task = self._find_open_task(open_tasks, task_id)
            self._authorize(cfg, actor, "submit", pool=task["pool"])

            if task["status"] != "in_progress":
                raise TaskPoolError(f"Cannot submit '{task_id}': status is '{task['status']}'.")
            if task["owner"] != actor:
                raise TaskPoolError(f"Task '{task_id}' is owned by '{task['owner']}', not '{actor}'.")

            self._check_lease(task, lease_id)
            if skip_verify_cmd:
                raise TaskPoolError("Verification cannot be skipped.")
            self._ready(cfg, task, open_tasks, done_index)
            authors = self._qa_authors(task, done_index, {})
            if actor in authors:
                raise TaskPoolError("DEV authors cannot test their own changes.")
            skills = self._effective_skills(cfg, task)
            policy = cfg["workspace_policy"]
            gate = cfg["completeness_gate"]
            commands = self._commands(cfg, task)

        # Keep slow filesystem scans and test commands outside the shared lock.
        isolated = cfg["pools"][task["pool"]]["isolation"] == "git_worktree"

        if isolated and not task.get("base_commit"):
            raise TaskPoolError("Legacy worktree task. Release and reclaim it to record its base commit.")

        def snapshot():
            root = (
                worktree_root(self.repo_root, self.invocation, worktree_dir, task, cfg)
                if isolated
                else self.repo_root
            )
            files = validate_evidence(root, task, evidence_path, skills, policy)
            if task["pool"] == "design" and task.get("template_hash") == digest(design_path(root, task)):
                raise TaskPoolError("Complete the seed design before submitting its template.")
            head = git_snapshot(root, task, gate, files) if isolated else None
            return root, files, head

        root, files, head = snapshot()
        self._check_seed(task, open_tasks, done_index)
        changed_paths = (
            git(root, "diff", "--no-renames", "--name-only", "-z", task["base_commit"], head)
            .strip("\0")
            .split("\0")
            if isolated
            else []
        )
        if isolated and changed_paths == [""]:
            raise TaskPoolError("Commit task evidence on the task branch.")
        self._check_reservations(task, open_tasks, changed_paths, files)
        for cmd in commands:
            code, tail = verify_command(root, cmd, gate.get("verify_timeout_seconds", 600))
            if code:
                raise TaskPoolError(f"Verification command failed (exit={code}): {cmd}\n{tail}")
        if (root, files, head) != snapshot():
            raise TaskPoolError("Evidence or revision changed during verification. Submit again.")
        with file_lock(self.lock_path):
            current, latest, index = self._load_state()
            t = self._find_open_task(latest, task_id)
            if cfg != current or t != task:
                raise TaskPoolError("Task or config changed during verification. Submit again.")
            self._ready(current, t, latest, index)
            self._check_reservations(t, latest, changed_paths, files)
            now = utc_now_iso()
            t.update(
                status="in_review",
                evidence_ref=evidence_path,
                evidence_hashes=files,
                design_hashes=self._design_hashes(t, index),
                dependency_versions=self._versions(t, index),
                submitted_commit=head,
                changed_paths=changed_paths,
                updated_at=now,
                review_policy=self._policy_hash(cfg),
            )
            t["history"].append(
                {
                    "at": now,
                    "actor": actor,
                    "action": "submit",
                    "evidence_ref": evidence_path,
                    "commit": head,
                    "verified_commands": commands,
                }
            )
            self._save_state(latest, index)
            return {
                "status": "in_review",
                "task_id": task_id,
                "evidence_ref": evidence_path,
                "submitted_commit": head,
                "reviewer_skills": skills["review"],
                "reviewers": [
                    n for n in self._members(cfg, t["pool"], "done") if n != actor and n not in authors
                ],
            }

    @staticmethod
    def _policy_hash(cfg):
        return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def _qa_task(parent, spec, actor):
        now = utc_now_iso()
        return {
            "id": spec["id"],
            "pool": "qa",
            "milestone_id": parent["milestone_id"],
            "milestone_title": parent.get("milestone_title", ""),
            "milestone_doc": parent.get("milestone_doc"),
            "spec_doc": parent.get("spec_doc"),
            "title": spec.get("title", f"QA verification for {parent['id']}"),
            "priority": spec.get("priority", parent.get("priority", "P1")),
            "scope": spec.get("scope", "S"),
            "files_likely_touched": spec.get("files_likely_touched", []),
            "status": "pending",
            "owner": None,
            "claimed_at": None,
            "lease_hours": 4,
            "worktree_branch": None,
            "depends_on": [parent["id"]],
            "required_dependencies": [parent["id"]],
            "preset": spec.get("preset", "e2e_qa"),
            "custom_skills": spec.get("custom_skills", {}),
            "acceptance_criteria": spec.get(
                "acceptance_criteria", [f"Verify {parent['id']} end-to-end flow"]
            ),
            "on_done_spawn": None,
            "evidence_ref": None,
            "created_at": now,
            "updated_at": now,
            "history": [{"at": now, "actor": actor, "action": f"spawned_by_{parent['id']}"}],
        }

    def done_task(self, task_id, actor, notes=""):
        with file_lock(self.lock_path):
            cfg, tasks, index = self._load_state()
            t = self._find_open_task(tasks, task_id)
            self._authorize(cfg, actor, "done", pool=t["pool"])
            if t["status"] != "in_review" or t["owner"] == actor or not content(notes):
                raise TaskPoolError("Expected in_review, independent reviewer and review notes.")
            self._ready(cfg, t, tasks, index)
            if self._qa_authors(t, index, {}).intersection({actor, t["owner"]}):
                raise TaskPoolError("DEV authors cannot test or approve their own QA.")
            self._check_seed(t, tasks, index)
            if t.get("review_policy") != self._policy_hash(cfg):
                raise TaskPoolError("Policy changed or legacy submission. Reject and resubmit.")
            if cfg["pools"][t["pool"]]["isolation"] == "git_worktree":
                check_merged(self.repo_root, t)
            for name, expected in t["evidence_hashes"].items():
                if digest(local_path(self.repo_root, name)) != expected:
                    raise TaskPoolError(f"Reviewed artifact changed: {name}")
            now = utc_now_iso()
            t.update(
                status="done",
                finished_at=now,
                updated_at=now,
                completion_id=uuid.uuid4().hex,
                dependency_versions=self._versions(t, index),
            )
            t["history"].append({"at": now, "actor": actor, "action": "done", "notes": notes})
            rel = f"archive/done.{t['milestone_id']}.json"
            archive = self.tasks_dir / rel
            records = self._read_json(archive, default=[])
            if any(v["id"] == task_id for v in records):
                raise TaskPoolError("Duplicate task in archive. Reconcile before approval.")
            writes = {archive: records + [t]}
            meta = {
                "pool": t["pool"],
                "milestone_id": t["milestone_id"],
                "finished_at": now,
                "archive_file": rel,
                "completion_id": t["completion_id"],
                "dependency_versions": t["dependency_versions"],
                "owner": t["owner"],
                "depends_on": t["depends_on"],
                "design_hashes": t["design_hashes"],
            }
            if t.get("submitted_commit"):
                meta.update(submitted_commit=t["submitted_commit"], base_branch=t["base_branch"])
            if t["pool"] == "design":
                path = design_path(self.repo_root, t)
                text = self._marked_doc(path, actor, now)
                writes[path] = text
                meta.update(
                    frozen=True,
                    frozen_doc=path.relative_to(self.repo_root).as_posix(),
                    doc_hash=hashlib.sha256(text.encode()).hexdigest(),
                )
            index[task_id] = meta
            tasks.remove(t)
            spawned = None
            if t.get("on_done_spawn"):
                qa = self._qa_task(t, t["on_done_spawn"], actor)
                qa["lease_hours"] = cfg["workspace_policy"]["default_lease_hours"]
                sid = qa["id"]
                existing = next((x for x in tasks if x["id"] == sid), index.get(sid))
                if existing:
                    if (
                        existing.get("pool") != "qa"
                        or existing.get("depends_on") != [task_id]
                        or existing.get("status") != "pending"
                    ):
                        raise TaskPoolError(
                            "QA ID occupied or previous QA still active. Reopen and release it first."
                        )
                else:
                    self._validate_definition(cfg, qa, tasks, index)
                    tasks.append(qa)
                    spawned = sid
            self._save_state(tasks, index, writes)
            return {
                "status": "done",
                "task_id": task_id,
                "archived_to": rel,
                "frozen_doc": meta.get("frozen_doc"),
                "spawned_task": spawned,
            }

    @staticmethod
    def _marked_doc(path, reviewer="Pending", timestamp="Pending"):
        text = path.read_text("utf-8")
        # v2.8 used a single bold status line on WBS documents.
        text = re.sub(r"^> \*\*Status: (?:FROZEN|DRAFT)\*\*[^\n]*\n?", "", text, count=1)
        text = re.sub(r"(?m)^> \*\*Reviewer\*\*: [^\n]*$", "> Reviewer: Pending", text, count=1)
        fields = {
            "Status": "DRAFT" if timestamp == "Pending" else "FROZEN",
            "Reviewer": reviewer,
            "Frozen_At": timestamp,
        }
        for key, value in fields.items():
            pattern = rf"(?m)^> {key}: [^\n]*$"
            line = f"> {key}: {value}"
            if re.search(pattern, text):
                text = re.sub(pattern, lambda _, replacement=line: replacement, text, count=1)
            else:
                text = line + "\n" + text
        return text

    def reject_task(self, task_id: str, actor: str, reason: str) -> dict[str, Any]:
        if not reason.strip():
            raise TaskPoolError("Rejection reason is required.")
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
            now = utc_now_iso()

            for task in open_tasks:
                if task["id"] == task_id:
                    self._authorize(cfg, actor, "reject", pool=task["pool"])
                    if task["status"] != "in_review":
                        raise TaskPoolError(f"Cannot reject '{task_id}': status is '{task['status']}'.")
                    if actor == task["owner"] or actor in self._qa_authors(task, done_index, {}):
                        raise TaskPoolError("Rejection requires an independent reviewer.")
                    task["status"] = "in_progress"
                    task["claimed_at"] = now
                    task["updated_at"] = now
                    task["history"].append(
                        {"at": now, "actor": actor, "action": "reject", "reason": reason}
                    )
                    self._save_state(open_tasks, done_index)
                    return {"status": "rejected_to_in_progress", "task_id": task_id, "reason": reason}

            if task_id in done_index:
                meta = done_index[task_id]
                self._authorize(cfg, actor, "reject", pool=meta.get("pool", "dev"))
                if meta["pool"] == "dev":
                    downstream = [
                        k
                        for k, v in done_index.items()
                        if v.get("pool") == "qa" and task_id in v.get("depends_on", [])
                    ]
                    downstream.extend(
                        t["id"]
                        for t in open_tasks
                        if t["pool"] == "qa" and task_id in t["depends_on"] and t["status"] != "pending"
                    )
                    if downstream:
                        raise TaskPoolError(f"Reopen and release affected QA first: {downstream}")
                archive_file = self.tasks_dir / meta["archive_file"]
                archived_list = self._read_json(archive_file, default=[])
                target = next((t for t in archived_list if t["id"] == task_id), None)
                if not target:
                    raise TaskPoolError(f"Archive corruption: '{task_id}' missing in {archive_file}.")
                if actor == target["owner"] or actor in self._qa_authors(target, done_index, {}):
                    raise TaskPoolError("Reopening requires an independent reviewer.")
                self._check_reservations(target, open_tasks)
                previous_count = len(archived_list)
                archived_list = [t for t in archived_list if t["id"] != task_id]
                if len(archived_list) + 1 != previous_count:
                    raise TaskPoolError("Ambiguous duplicate archive ID.")
                writes = {archive_file: archived_list}
                if target["pool"] == "design":
                    path = design_path(self.repo_root, target)
                    if path.is_file():
                        writes[path] = self._marked_doc(path)
                target["claimed_at"] = now

                del done_index[task_id]
                target["status"] = "in_progress"
                target["finished_at"] = None
                target["updated_at"] = now
                target["history"].append(
                    {"at": now, "actor": actor, "action": "reopen_from_archive", "reason": reason}
                )
                open_tasks.append(target)
                self._save_state(open_tasks, done_index, writes)
                return {"status": "reopened_from_archive", "task_id": task_id, "reason": reason}

            raise TaskPoolError(f"Task '{task_id}' not found in open pool or done index.")

    def reclaim_expired_leases(self, actor: str) -> dict[str, Any]:
        """将租约超时的 in_progress 任务强制回收为 pending（仅 reviewer 可执行）。"""
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
            roles = self._resolve_actor_roles(cfg, actor)
            if "reviewer" not in roles or "release" not in cfg["roles"]["reviewer"]["commands"]:
                raise TaskPoolError("Only a 'reviewer' can reclaim expired leases.")

            now = utc_now_iso()
            now_dt = dt.datetime.now(dt.timezone.utc)
            reclaimed = []
            for t in open_tasks:
                if (
                    t["pool"] not in cfg["roles"]["reviewer"]["pools"]
                    or t["status"] != "in_progress"
                    or not t.get("claimed_at")
                ):
                    continue
                claimed_dt = parse_iso(t["claimed_at"])
                if (now_dt - claimed_dt).total_seconds() <= t.get("lease_hours", 4) * 3600:
                    continue
                prev_owner = t["owner"]
                t["status"] = "pending"
                t["owner"] = None
                t["claimed_at"] = None
                t["worktree_branch"] = None
                t["updated_at"] = now
                t["history"].append(
                    {"at": now, "actor": actor, "action": "lease_expiry_reclaim", "prev_owner": prev_owner}
                )
                reclaimed.append({"id": t["id"], "previous_owner": prev_owner})

            self._save_state(open_tasks, done_index)
            return {"status": "reclaimed", "count": len(reclaimed), "reclaimed": reclaimed}

    def _detect_dependency_cycles(self, tasks: list[dict[str, Any]]) -> list[list[str]]:
        """检测任务依赖图（仅考虑指向同一批任务的边）中的环，返回所有环的 id 序列。"""
        ids = {t["id"] for t in tasks}
        graph: dict[str, list[str]] = {
            t["id"]: [d for d in t.get("depends_on", []) if d in ids] for t in tasks
        }
        WHITE, GRAY, BLACK = 0, 1, 2
        color = {n: WHITE for n in graph}
        cycles: list[list[str]] = []
        stack: list[str] = []

        # Iterative DFS also handles milestones longer than the recursion limit.
        for root, dependencies in graph.items():
            if color[root] != WHITE:
                continue
            stack.append(root)
            color[root] = GRAY
            edges = [iter(dependencies)]
            while edges:
                nxt = next(edges[-1], None)
                if nxt is None:
                    color[stack.pop()] = BLACK
                    edges.pop()
                elif color[nxt] == GRAY:
                    cycles.append(stack[stack.index(nxt) :] + [nxt])
                elif color[nxt] == WHITE:
                    color[nxt] = GRAY
                    stack.append(nxt)
                    edges.append(iter(graph[nxt]))
        return cycles

    def _recommend(self, cfg, tasks, index, milestone, actor, pool):
        if actor is not None:
            self._authorize(cfg, actor, "status", pool)
        if pool is not None and pool not in cfg["pools"]:
            raise TaskPoolError(f"Unknown pool: {pool}")
        busy = {t["owner"] for t in tasks if t["status"] == "in_progress"}
        hints = cfg.get("routing_hints", {})
        if not isinstance(hints, dict):
            raise TaskPoolError("routing_hints must be an object.")
        result, archives, skipped = [], {}, []
        for original in sorted(tasks, key=lambda t: (str(t.get("priority", "P1")), t["id"])):
            t = original.copy()
            if (milestone and t["milestone_id"] != milestone) or (pool and t["pool"] != pool):
                continue
            route = {
                "design": "design",
                "qa": "e2e_qa",
                "dev": "frontend" if t["preset"] == "frontend_ui" else "backend",
            }.get(t["pool"], t["pool"])
            try:
                if t["status"] == "pending":
                    action = "claim"
                    candidates = self._prepare_claim(cfg, t, tasks, index, archives=archives)
                    order = hints.get(route, [])
                    if order != [] and not strings(order):
                        raise TaskPoolError(f"Invalid routing_hints for {route}")
                    candidates = [n for n in dict.fromkeys(order + candidates) if n in candidates]
                elif t["status"] == "in_review":
                    action = "review"
                    self._ready(cfg, t, tasks, index, archives)
                    authors = self._qa_authors(t, index, archives)
                    if t["owner"] in authors:
                        raise TaskPoolError("DEV authors cannot test their own changes.")
                    excluded = authors | {t["owner"]}
                    candidates = [n for n in self._members(cfg, t["pool"], "done") if n not in excluded]
                else:
                    continue
            except TaskPoolError as exc:
                skipped.append({"task_id": t["id"], "reason": str(exc)})
                continue
            if not candidates:
                skipped.append({"task_id": t["id"], "reason": "No eligible independent member."})
                continue
            if actor and actor not in candidates:
                continue
            candidates.sort(key=lambda n: (n != actor, n in busy))
            result.append(
                {
                    "task_id": t["id"],
                    "title": t.get("title", ""),
                    "pool": t["pool"],
                    "priority": t.get("priority", "P1"),
                    "action": action,
                    "route": route,
                    "actor": candidates[0],
                    "candidates": candidates,
                }
            )
            busy.add(candidates[0])
        return {"next": result, "skipped": skipped}

    def _integration_head(self, cfg, completed, expected_branch=None):
        branch = git(self.repo_root, "branch", "--show-current")
        policy = cfg["workspace_policy"]
        if (
            not branch
            or branch.startswith(policy.get("branch_prefix", "feat/"))
            or (policy.get("base_branch") or branch) != branch
            or (expected_branch and branch != expected_branch)
        ):
            raise TaskPoolError("Run integration checks on the configured integration branch.")
        head = git(self.repo_root, "rev-parse", "HEAD")
        for tid, meta in completed.items():
            if meta["pool"] not in ("dev", "qa"):
                continue
            if meta.get("base_branch") != branch or not meta.get("submitted_commit"):
                raise TaskPoolError(f"Unverified integration branch or commit for {tid}.")
            git(self.repo_root, "merge-base", "--is-ancestor", meta["submitted_commit"], head)
        dirty = git(
            self.repo_root,
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--",
            ".",
            ":(exclude)docs/tasks/**",
        )
        if dirty:
            raise TaskPoolError(
                f"Commit or set aside unverified changes before integration testing: {dirty[:400]}"
            )
        return head

    def _integration_check(self, cfg, completed, required, pending):
        commands = cfg["workspace_policy"].get("milestone_exit_commands", [])
        report = {"required": required, "status": "NOT_REQUIRED", "commit": None, "results": []}
        if required and not commands:
            report.update(
                status="NOT_CONFIGURED",
                error="Configure milestone_exit_commands with project-wide regression tests.",
            )
            return report
        if not commands:
            return report
        if not strings(commands):
            report.update(status="FAILED", error="Invalid milestone_exit_commands.")
            return report
        if required and pending:
            report["status"] = "WAITING_FOR_TASKS"
            return report
        try:
            if required:
                report["branch"] = git(self.repo_root, "branch", "--show-current")
                report["commit"] = self._integration_head(cfg, completed, expected_branch=report["branch"])
            for cmd in commands:
                code, tail = verify_command(
                    self.repo_root, cmd, cfg["completeness_gate"].get("verify_timeout_seconds", 600)
                )
                result = {"cmd": cmd, "exit_code": code, "passed": code == 0}
                if code:
                    result["output_tail"] = tail
                report["results"].append(result)
            report["status"] = "PASSED" if all(r["passed"] for r in report["results"]) else "FAILED"
        except (TaskPoolError, OSError) as exc:
            report.update(status="FAILED", error=str(exc))
        return report

    def get_status(
        self,
        milestone_id: str | None = None,
        *,
        recommend=False,
        actor=None,
        pool=None,
        verify_project=False,
    ) -> dict[str, Any]:
        if milestone_id and verify_project:
            raise TaskPoolError("Choose either one milestone or the whole project.")
        if not self.config_path.exists() and not self.journal.exists():
            raise TaskPoolError(f"Task pool not initialized in {self.repo_root}.")
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
        now_dt = dt.datetime.now(dt.timezone.utc)

        expired_leases = []
        for t in open_tasks:
            if t["status"] == "in_progress" and t.get("claimed_at"):
                claimed_dt = parse_iso(t["claimed_at"])
                if (now_dt - claimed_dt).total_seconds() > t.get("lease_hours", 4) * 3600:
                    expired_leases.append(
                        {"id": t["id"], "owner": t["owner"], "claimed_at": t["claimed_at"]}
                    )

        summary: dict[str, Any] = {
            "project": cfg.get("project_name"),
            **self._team(cfg),
            "mode": cfg.get("project_mode"),
            "open_count": len(open_tasks),
            "done_count": len(done_index),
            "expired_leases": expired_leases,
            "open_by_status": {},
        }
        for t in open_tasks:
            st = t["status"]
            summary["open_by_status"][st] = summary["open_by_status"].get(st, 0) + 1

        recommend = recommend or actor is not None or pool is not None
        summary["coordination"] = [
            {
                "id": t["id"],
                "title": t.get("title", ""),
                "pool": t["pool"],
                "milestone": t["milestone_id"],
                "priority": t.get("priority", "P1"),
                "depends_on": t.get("depends_on", []),
                "status": t["status"],
                "owner": t.get("owner"),
                "reserved_paths": sorted(self._write_paths(t)),
                "waiting_for": [d for d in t.get("depends_on", []) if d not in done_index],
                "blocked_reason": t["history"][-1].get("reason") if t["status"] == "blocked" else None,
            }
            for t in open_tasks
        ]
        if recommend:
            summary.update(self._recommend(cfg, open_tasks, done_index, milestone_id, actor, pool))
        checking = bool(milestone_id or verify_project)
        report_key = "project_check" if verify_project else "milestone"
        if checking:
            m_open = (
                open_tasks
                if verify_project
                else [t for t in open_tasks if t.get("milestone_id") == milestone_id]
            )
            m_done = (
                done_index
                if verify_project
                else {k: v for k, v in done_index.items() if v.get("milestone_id") == milestone_id}
            )

            def pool_ratio(p: str) -> tuple[int, int]:
                d_cnt = sum(1 for v in m_done.values() if v.get("pool") == p)
                o_cnt = sum(1 for t in m_open if t.get("pool") == p)
                return d_cnt, d_cnt + o_cnt

            des_d, des_tot = pool_ratio("design")
            dev_d, dev_tot = pool_ratio("dev")
            qa_d, qa_tot = pool_ratio("qa")

            current_ids = {t["id"] for t in m_open}
            cycles = [c for c in self._detect_dependency_cycles(open_tasks) if current_ids.intersection(c)]

            archives = {}
            invalid = []
            checked = set()
            for tid, meta in m_done.items():
                try:
                    self._check_completions([tid], done_index, checked, archives)
                except TaskPoolError as exc:
                    invalid.append({"id": tid, "error": str(exc)})
                    if meta["pool"] == "design":
                        des_d -= 1
                    elif meta["pool"] == "dev":
                        dev_d -= 1
                    elif meta["pool"] == "qa":
                        qa_d -= 1
            integration = self._integration_check(
                cfg,
                m_done,
                verify_project or dev_tot + qa_tot > 0,
                bool(invalid or (m_open and not verify_project)),
            )
            ready = (
                not invalid
                and not m_open
                and (des_d == des_tot)
                and (dev_d == dev_tot)
                and (qa_d == qa_tot)
                and (des_tot + dev_tot + qa_tot > 0)
                and not cycles
                and integration["status"] in ("NOT_REQUIRED", "PASSED")
            )
            summary[report_key] = {
                "milestone_id": milestone_id,
                "design_frozen": f"{des_d}/{des_tot}",
                "dev_closed": f"{dev_d}/{dev_tot}",
                "qa_passed": f"{qa_d}/{qa_tot}",
                "dependency_cycles": cycles,
                "invalid_completions": invalid,
                "exit_commands": integration["results"],
                "integration": integration,
                "verdict": "READY_TO_CLOSE" if ready else "IN_PROGRESS",
            }
        if recommend or checking:
            with file_lock(self.lock_path):
                changed = self._load_state() != (cfg, open_tasks, done_index)
                if checking and integration["commit"] and integration["status"] == "PASSED":
                    try:
                        if (
                            self._integration_head(cfg, {}, expected_branch=integration["branch"])
                            != integration["commit"]
                        ):
                            changed = True
                    except TaskPoolError as exc:
                        integration["error"] = str(exc)
                        changed = True
                if changed:
                    summary["snapshot_changed"] = True
                    if checking:
                        summary[report_key]["verdict"] = "IN_PROGRESS"
                        if integration["status"] == "PASSED":
                            integration["status"] = "STALE"
                    if recommend:
                        summary.update(next=[], skipped=[])
        return summary
