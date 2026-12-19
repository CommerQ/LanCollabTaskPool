"""Public task pool engine and task lifecycle transitions."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import uuid
from typing import Any

from task_baseline import BaselineMixin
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
from task_migration import MigrationMixin
from task_partitions import index_entry
from task_planning import PlanningMixin
from task_queries import QueryMixin
from task_setup import (
    PARTICIPANT_CHOICES,
    ProjectSetupMixin,
    configure_participants,
    normalize_participants,
)
from task_status import StatusMixin
from task_storage import (
    TaskStorage,
    enforce_account,
    file_lock,
    find_main_repo_root,
    parse_iso,
    utc_now_iso,
)

__all__ = [
    "PARTICIPANT_CHOICES",
    "TaskPoolEngine",
    "TaskPoolError",
    "configure_participants",
    "file_lock",
    "find_main_repo_root",
    "normalize_participants",
    "parse_iso",
    "utc_now_iso",
]


class TaskPoolEngine(
    ProjectSetupMixin, PlanningMixin, StatusMixin, QueryMixin, BaselineMixin, MigrationMixin, TaskStorage
):
    def _resolve_actor_roles(self, cfg: dict[str, Any], actor: str) -> list[str]:
        enforce_account(cfg, actor)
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
                "task_doc": task.get("task_doc"),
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
            if t != task or self._policy_hash(cfg, task) != self._policy_hash(current, t):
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
                review_policy=self._policy_hash(cfg, t),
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

    def _policy_hash(self, cfg, task=None):
        """Use the original full snapshot only for records submitted before scoped policies."""
        if task is None:
            return hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
        pool = task["pool"]
        skills = self._effective_skills(cfg, task)
        relevant = {
            s
            for phase in ("plan", "analyze", "implement", "verify", "review")
            for s in skills.get(phase, [])
        }
        policy = cfg["workspace_policy"]
        gate = cfg["completeness_gate"]
        permissions = {
            cmd: sorted(self._members(cfg, pool, cmd)) for cmd in ("claim", "submit", "done", "reject")
        }
        actors = set().union(*permissions.values())
        isolated = cfg["pools"][pool]["isolation"] == "git_worktree"
        workspace_keys = ["base_branch", "branch_prefix", "worktree_prefix"] if isolated else []
        gate_keys = ["verify_timeout_seconds", "require_criteria_1to1_match"]
        if isolated:
            gate_keys.extend(["forbid_task_json_modification_in_branch", "forbidden_diff_patterns"])
        if pool == "dev":
            workspace_keys.extend(["require_frozen_design_dep", "max_dev_task_scope"])
            gate_keys.extend(["source_extensions", "require_non_empty_code_diff_for_dev"])
        payload = {
            "schema": cfg.get("schema_version"),
            "mode": cfg["project_mode"],
            "pool": {k: v for k, v in cfg["pools"][pool].items() if k != "description"},
            "roles": permissions,
            "merge": sorted(
                {
                    n
                    for r in cfg["roles"].values()
                    if pool in r["pools"] and r.get("can_merge_shared")
                    for n in r["names"]
                }
            ),
            "accounts": {n: v for n, v in cfg.get("actor_accounts", {}).items() if n in actors},
            "skills": skills,
            "fallbacks": {k: v for k, v in policy.get("skill_fallbacks", {}).items() if k in relevant},
            "commands": self._commands(cfg, task),
            "gate": {k: gate.get(k) for k in gate_keys},
            "workspace": {k: policy.get(k) for k in workspace_keys},
        }
        return "v2:" + hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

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
            stored = t.get("review_policy")
            scoped = isinstance(stored, str) and stored.startswith("v2:")
            if stored != self._policy_hash(cfg, t if scoped else None):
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
                **index_entry(t),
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
