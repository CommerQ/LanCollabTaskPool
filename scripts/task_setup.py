"""Project initialization, participant selection and role configuration."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

from task_checks import TaskPoolError, content, design_path, digest, git, strings
from task_partitions import storage_settings
from task_storage import file_lock, utc_now_iso

PARTICIPANT_CHOICES = ("Codex", "Cursor", "CodeBuddy", "OpenCode", "WorkBuddy")
CODE_SUFFIXES = {
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".cs",
    ".rb",
    ".php",
}


def has_initial_commit(repo):
    try:
        git(repo, "rev-parse", "--verify", "HEAD")
        return True
    except TaskPoolError:
        return False


def detect_project_kind(repo):
    repo = Path(repo)
    names = {path.name for path in repo.iterdir()} if repo.exists() else set()
    if names & {"pyproject.toml", "setup.py", "setup.cfg", "requirements.txt"}:
        return "python"
    if "package.json" in names:
        return "web"
    code = False
    docs = False
    if repo.exists():
        for path in repo.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(repo).as_posix()
            if rel.startswith((".git/", "docs/tasks/", "docs/queue/", ".lan-collab/", ".worktrees/")):
                continue
            if path.suffix.lower() in CODE_SUFFIXES:
                code = True
                break
            if path.suffix.lower() in {".md", ".rst", ".txt"}:
                docs = True
    if code:
        return "python" if any(repo.rglob("*.py")) else "generic"
    if docs:
        return "docs"
    return "generic"


def normalize_mode(mode, repo):
    if mode in (None, "", "auto"):
        kind = detect_project_kind(repo)
        if kind == "docs":
            return "docs_only"
        if kind in {"python", "web", "generic"} and has_initial_commit(repo):
            files = [p for p in Path(repo).rglob("*") if p.is_file() and ".git" not in p.parts]
            if any(p.suffix.lower() in CODE_SUFFIXES for p in files):
                return "code_brownfield"
        return "greenfield"
    if mode == "brownfield":
        return "brownfield"
    return mode


def apply_project_defaults(cfg, kind):
    gate = cfg["completeness_gate"]["verify_commands_by_preset"]
    policy = cfg["workspace_policy"]
    if kind == "python":
        policy["bootstrap_commands"] = []
        policy["default_qa_preset"] = "cli_qa"
        gate["backend_feature"] = ["python -m pytest -q"]
        gate["cli_qa"] = ["python -m pytest -q"]
    elif kind == "web":
        policy["bootstrap_commands"] = ["pnpm install --offline || true"]
        policy["default_qa_preset"] = "e2e_qa"
        gate["backend_feature"] = ["pnpm test"]
        gate["cli_qa"] = ["pnpm test"]
    else:
        policy["bootstrap_commands"] = []
        policy["default_qa_preset"] = "cli_qa"
        gate.setdefault("cli_qa", ["python -m pytest -q"])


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


class ProjectSetupMixin:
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
        actor_accounts=None,
        task_storage=None,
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
                actor_accounts,
                task_storage,
            )

    def _repo_token(self):
        """A filesystem-safe token derived from the main repo directory name."""
        name = re.sub(r"[^A-Za-z0-9._-]+", "-", self.repo_root.name).strip("-.")
        return name or "repo"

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
        actor_accounts,
        task_storage,
    ):
        if not content(project_name):
            raise TaskPoolError("Project name required.")
        mode = normalize_mode(mode, self.repo_root)
        if mode not in ("greenfield", "docs_only", "code_brownfield", "brownfield"):
            raise TaskPoolError("Mode must be 'greenfield', 'docs_only', 'code_brownfield' or 'brownfield'.")
        if self.config_path.exists():
            if not force:
                raise TaskPoolError("Task pool already initialized. --force only updates explicit options.")
            cfg, tasks, index = self._load_state()
            stored_mode = cfg.get("project_mode")
            if stored_mode == "brownfield":
                stored_mode = "code_brownfield"
            compare_mode = "code_brownfield" if mode == "brownfield" else mode
            if stored_mode not in (mode, compare_mode) or cfg.get("project_name") != project_name:
                raise TaskPoolError("Existing pool cannot change mode or project via --force.")
            if cfg.get("actor_accounts") and actor is None:
                raise TaskPoolError("Specify the actor for updates to an account-bound project.")
            if "PM" in cfg.get("actor_accounts", {}) and actor != "PM":
                raise TaskPoolError("Only the bound PM may change project configuration.")
            self._authorize(
                cfg, actor if actor is not None else cfg["roles"]["reviewer"]["names"][0], "init"
            )
            if actor_accounts is not None and actor != "PM":
                raise TaskPoolError("Account binding changes require PM.")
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
            self._bind_accounts(cfg, actor_accounts)
            if actor_accounts is not None:
                self._authorize(cfg, actor, "init")
            if task_storage is not None:
                storage_settings(task_storage)
                cfg["task_storage"].update(task_storage)
            self._save_state(tasks, index, {self.config_path: cfg})
            return {
                "status": "updated",
                "open_count": len(tasks),
                "done_count": len(index),
                **self._team(cfg),
            }
        if (
            self.index_path.exists()
            or (self.tasks_dir / "tasks.open.json").exists()
            or any(self.milestones_dir.glob("*/tasks.open.*.json"))
            or self.done_index_path.exists()
            or any(self.archive_dir.glob("done.*.json"))
        ):
            raise TaskPoolError("Orphaned task data detected. Restore its config before initialization.")
        tpl_dir = self.skill_root / "templates"
        cfg = self._read_json(tpl_dir / "tasks.json")
        kind = detect_project_kind(self.repo_root)
        cfg.update(project_name=project_name, project_mode=mode, project_kind=kind)
        apply_project_defaults(cfg, kind)
        if task_storage is not None:
            storage_settings(task_storage)
            cfg["task_storage"].update(task_storage)
        prefix = cfg["workspace_policy"]["worktree_prefix"]
        if "{{repo}}" in prefix:
            cfg["workspace_policy"]["worktree_prefix"] = prefix.replace("{{repo}}", self._repo_token())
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
        self._bind_accounts(cfg, actor_accounts)
        if actor_accounts is not None:
            self._authorize(cfg, actor, "init")
        for d in (self.tasks_dir, self.archive_dir, self.queue_dir):
            d.mkdir(parents=True, exist_ok=True)

        overview = self.architecture_dir / "overview.md"
        audit_name = "M0-docs-audit.md" if mode == "docs_only" else "M0-audit.md"
        audit_doc = self.architecture_dir / audit_name
        existing_wbs = overview.exists() or self.plan_path.exists()
        existing_audit = audit_doc.exists()

        now = utc_now_iso()
        if mode == "greenfield":
            seed = {
                "id": "DES-001",
                "pool": "design",
                "milestone_id": "M0",
                "milestone_title": "总体架构与技术选型",
                "target_doc": "docs/architecture/overview.md",
                "title": "撰写项目总体架构与技术选型",
                "priority": "P0",
                "scope": "M",
                "status": "pending",
                "owner": None,
                "claimed_at": None,
                "lease_hours": cfg["workspace_policy"]["default_lease_hours"],
                "depends_on": [],
                "preset": "system_design",
                "design_kind": "plan",
                "acceptance_criteria": [
                    "完成 docs/architecture/overview.md 总体架构与技术选型",
                    "创建 M1 阶段设计任务（如 DES-002）并明确接口契约范围",
                ],
                "implementation": "写清总体架构、技术选型和里程碑，并创建本阶段契约任务。不要在本任务里改业务代码。",
                "evidence_ref": None,
                "created_at": now,
                "updated_at": now,
                "history": [{"at": now, "actor": actor, "action": "init_seed_greenfield"}],
            }
        elif mode == "docs_only":
            seed = {
                "id": "DES-AUDIT-001",
                "pool": "design",
                "milestone_id": "M0",
                "milestone_title": "存量文档核对",
                "target_doc": "docs/architecture/M0-docs-audit.md",
                "title": "核对现有文档、契约缺口与本阶段范围",
                "priority": "P0",
                "scope": "M",
                "status": "pending",
                "owner": None,
                "claimed_at": None,
                "lease_hours": cfg["workspace_policy"]["default_lease_hours"],
                "depends_on": [],
                "preset": "docs_audit",
                "design_kind": "plan",
                "acceptance_criteria": [
                    "列出已有文档并标明哪些是契约源",
                    "写出文档缺口和本阶段范围",
                    "写出后续契约任务，不另维护第二份实现清单",
                ],
                "implementation": "核对现有文档和缺口，把结论写入 docs/architecture/M0-docs-audit.md，并列出后续契约任务。不要假装扫描代码依赖图。",
                "evidence_ref": None,
                "created_at": now,
                "updated_at": now,
                "history": [{"at": now, "actor": actor, "action": "init_seed_docs_only"}],
            }
        else:
            seed = {
                "id": "DES-AUDIT-001",
                "pool": "design",
                "milestone_id": "M0",
                "milestone_title": "存量架构摸底",
                "target_doc": "docs/architecture/M0-audit.md",
                "title": "核对存量代码边界、高危耦合与兼容策略",
                "priority": "P0",
                "scope": "M",
                "status": "pending",
                "owner": None,
                "claimed_at": None,
                "lease_hours": cfg["workspace_policy"]["default_lease_hours"],
                "depends_on": [],
                "preset": "brownfield_audit",
                "design_kind": "plan",
                "acceptance_criteria": [
                    "记录核心模块边界与高危耦合文件",
                    "列出新旧接口兼容策略",
                    "拆出后续设计任务，实现清单以任务池为准",
                ],
                "implementation": "记录模块边界、高危耦合和兼容策略，并拆出后续设计任务。本任务不改业务代码。",
                "evidence_ref": None,
                "created_at": now,
                "updated_at": now,
                "history": [{"at": now, "actor": actor, "action": "init_seed_brownfield"}],
            }
        target = design_path(self.repo_root, seed)
        seed["template_hash"] = digest(target) if target.is_file() else None

        gitignore = self.repo_root / ".gitignore"
        old = gitignore.read_text("utf8") if gitignore.exists() else ""
        entries = [
            ".lan-collab/state/",
            ".lan-collab/archive/",
            ".lan-collab/baseline/",
            ".lan-collab/migrations/",
            ".worktrees/",
            "__pycache__/",
            ".pytest_cache/",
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
        git_ready = has_initial_commit(self.repo_root)
        commands = cfg["workspace_policy"].get("milestone_exit_commands", [])
        return {
            "status": "initialized",
            **self._team(cfg),
            "repo_root": str(self.repo_root),
            "mode": mode,
            "project_kind": kind,
            "git_ready": git_ready,
            "regression": "configured" if commands else "未配置",
            "task_doc": seed.get("task_doc"),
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
    def _bind_accounts(cfg, bindings):
        if bindings is None:
            bindings = cfg.get("actor_accounts")
        if bindings is None:
            return
        members = {n for role in cfg["roles"].values() for n in role["names"]}
        if (
            not isinstance(bindings, dict)
            or not bindings
            or any(
                name not in members or not content(value) or value != value.strip()
                for name, value in bindings.items()
            )
        ):
            raise TaskPoolError(
                "actor_accounts requires registered actors and non-empty OS account identifiers."
            )
        if not set(cfg.get("actor_accounts", {})).intersection(members).issubset(bindings):
            raise TaskPoolError("Preserve existing bindings for active participants.")
        cfg["actor_accounts"] = bindings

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
