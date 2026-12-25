"""Task definitions, dependency checks, write reservations and claim eligibility."""

from __future__ import annotations

import json
import re
from typing import Any

from task_checks import (
    TaskPoolError,
    TaskPoolReclaimRequired,
    check_merged,
    content,
    design_path,
    digest,
    git,
    local_path,
    strings,
)
from task_storage import file_lock, utc_now_iso


class PlanningMixin:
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
        raise TaskPoolError(f"Active task '{task_id}' not found in the active task index.")

    def add_task(self, actor: str, task_payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(task_payload, dict):
            raise TaskPoolError("Task payload must be an object.")
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
            pool = task_payload.get("pool", "dev")
            if not content(pool) or pool not in cfg.get("pools", {}):
                raise TaskPoolError(f"Unknown pool '{pool}'.")
            self._authorize_add(cfg, actor, pool)

            task = self._build_task(cfg, actor, task_payload, open_tasks, done_index)
            open_tasks.append(task)
            self._save_state(open_tasks, done_index)
            return {"status": "added", "task": self._added_receipt(task)}

    def add_batch(self, actor: str, tasks: list[dict[str, Any]]) -> dict[str, Any]:
        if not isinstance(tasks, list) or not tasks or any(not isinstance(item, dict) for item in tasks):
            raise TaskPoolError("Provide a non-empty JSON array of task definitions.")
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
            built = []
            pending = list(open_tasks)
            for payload in tasks:
                pool = payload.get("pool", "dev")
                if not content(pool) or pool not in cfg.get("pools", {}):
                    raise TaskPoolError(f"Unknown pool '{pool}'.")
                self._authorize_add(cfg, actor, pool)
                task = self._build_task(cfg, actor, payload, pending, done_index)
                pending.append(task)
                built.append(task)
            built_ids = {item["id"] for item in built}
            if any(built_ids.intersection(cycle) for cycle in self._detect_dependency_cycles(pending)):
                raise TaskPoolError("Batch introduces a dependency cycle.")
            open_tasks.extend(built)
            self._save_state(open_tasks, done_index)
            return {"status": "added", "task_ids": [task["id"] for task in built], "count": len(built)}

    @staticmethod
    def _added_receipt(task):
        row = {key: task[key] for key in ("id", "status", "pool") if key in task}
        if task.get("title"):
            row["title"] = task["title"]
        if task.get("task_doc"):
            row["task_doc"] = task["task_doc"]
        return row

    def _authorize_add(self, cfg, actor, pool):
        try:
            return self._authorize(cfg, actor, "add", pool=pool)
        except TaskPoolError:
            roles = self._resolve_actor_roles(cfg, actor)
            if "architect" in roles and "add" in cfg["roles"]["architect"].get("commands", []):
                return "architect"
            raise

    @staticmethod
    def _implementation_text(task_payload):
        raw = task_payload.get("implementation")
        if raw is None:
            raw = task_payload.get("implementation_notes")
        if raw is None:
            raw = task_payload.get("notes")
        if isinstance(raw, list) and raw and all(isinstance(item, str) and item.strip() for item in raw):
            return "\n".join(f"- {item.strip()}" for item in raw)
        if isinstance(raw, str):
            return raw.strip()
        return ""

    def _build_task(
        self,
        cfg,
        actor,
        task_payload,
        open_tasks,
        done_index,
        *,
        design_docs=None,
        publish=None,
        require_notes=True,
        require_scope=True,
    ):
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
                f"Task '{tid}' has scope '{scope}'. Dev tasks use scope S or M as a size hint, not a file-count cap."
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
                {
                    "design": "system_design",
                    "dev": "backend_feature",
                    "qa": cfg.get("workspace_policy", {}).get("default_qa_preset", "cli_qa"),
                }.get(pool, "general_task"),
            ),
            "implementation": self._implementation_text(task_payload),
            "out_of_scope": task_payload.get("out_of_scope") or task_payload.get("non_goals") or "",
            "design_kind": task_payload.get(
                "design_kind",
                "plan"
                if pool == "design"
                and str(task_payload.get("target_doc") or "").replace("\\", "/").endswith(
                    ("TASK-00-WBS.md", "README.md", "plan.md", "overview.md")
                )
                else ("contract" if pool == "design" else None),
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
        if require_notes and not content(task["implementation"]):
            raise TaskPoolError(f"Task '{tid}' must define implementation notes.")

        self._validate_definition(cfg, task, open_tasks, done_index, design_docs=design_docs)
        if require_scope and pool in ("dev", "qa") and not strings(task["files_likely_touched"]):
            raise TaskPoolError(f"Task '{tid}' must declare files_likely_touched.")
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
                if not self._implementation_text(data):
                    data["implementation"] = parent.get("implementation") or parent.get("title") or (
                        "按验收标准完成 " + str(child.get("id", "child"))
                    )
                t = self._build_task(cfg, actor, data, tasks, index, publish=True)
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

    def _validate_definition(self, cfg, task, tasks, index, *, design_docs=None):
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
            if getattr(self, "layout", "legacy") != "legacy" and (
                doc.is_relative_to(self.queue_dir) or doc.is_relative_to(self.pool_root)
            ):
                raise TaskPoolError("Task briefs and ledger files cannot be design targets.")
            if doc.is_relative_to(self.milestones_dir):
                parts = doc.relative_to(self.milestones_dir).parts
                if len(parts) == 3 and parts[1].lower() in ("design", "dev", "qa"):
                    raise TaskPoolError(
                        "Task brief directories are reserved. Choose a separate design document."
                    )
            if doc.is_relative_to(self.pool_root / "baseline") or doc.is_relative_to(
                self.pool_root / "migrations"
            ):
                raise TaskPoolError("Baseline and migration reports cannot be design targets.")
            if design_docs is None:
                assigned = any(
                    t["pool"] == "design" and t["id"] != tid and design_path(self.repo_root, t) == doc
                    for t in tasks
                )
            else:
                assigned = doc in design_docs
                design_docs.add(doc)
            if assigned:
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
            if task["scope"] not in ("S", "M"):
                raise TaskPoolError("Split oversized DEV task.")
            design_ids = {t["id"] for t in tasks if t["pool"] == "design"} | {
                k for k, v in index.items() if v["pool"] == "design"
            }
            if not design_ids.intersection(deps):
                raise TaskPoolError("A DEV task must depend on an existing DES-* task.")
            if cfg.get("project_mode") in ("brownfield", "code_brownfield", "docs_only"):
                if "DES-AUDIT-001" not in index and not any(t["id"] == "DES-AUDIT-001" for t in tasks):
                    raise TaskPoolError("Brownfield DEV requires DES-AUDIT-001.")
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
        if meta.get("design_kind") == "plan" or meta.get("freeze_level") == "plan":
            return path
        if digest(path) != meta.get("doc_hash") or "Status: FROZEN" not in path.read_text("utf8"):
            raise TaskPoolError(f"Frozen design changed: {path}")
        return path

    def _archived(self, tid, meta, cache):
        name = meta.get("archive_file")
        if not name or name != f"archive/done.{meta.get('milestone_id')}.json":
            raise TaskPoolError(f"Missing archive reference: {tid}")
        if name not in cache:
            records = self._read_json(self.pool_root / name, default=[])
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
                    "task_doc",
                    "child_ids",
                    "parent_id",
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
    def _open_task(tasks, tid):
        return next((item for item in tasks if item["id"] == tid), None)

    def _dep_state(self, tid, tasks, index, *, close=False):
        if tid in index:
            return index[tid], "done"
        task = self._open_task(tasks, tid)
        if not close and task and task.get("status") == "in_review":
            return task, "review"
        return None, None

    @staticmethod
    def _versions_changed(recorded, current):
        for dep, expected in recorded.items():
            actual = current.get(dep)
            if actual is None:
                return True
            if (
                isinstance(expected, str)
                and expected.startswith("review:")
                and isinstance(actual, str)
                and actual.startswith("done:")
            ):
                continue
            if actual != expected:
                return True
        return False

    @staticmethod
    def _evidence_token(meta):
        hashes = meta.get("evidence_hashes")
        if isinstance(hashes, dict) and hashes:
            return json.dumps(hashes, sort_keys=True, separators=(",", ":"))
        return None

    def _versions(self, task, index, tasks=None):
        versions = {}
        tasks = tasks or []
        for dep in task.get("depends_on", []):
            if dep in index:
                meta = index[dep]
                token = (
                    meta.get("completion_id")
                    or meta.get("submitted_commit")
                    or meta.get("doc_hash")
                    or meta.get("finished_at")
                )
                versions[dep] = f"done:{token}"
                continue
            open_task = self._open_task(tasks, dep)
            if open_task and open_task.get("status") == "in_review":
                token = (
                    open_task.get("submitted_commit")
                    or self._evidence_token(open_task)
                    or open_task.get("updated_at")
                )
                versions[dep] = f"review:{token}"
        return versions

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
                raise TaskPoolReclaimRequired(f"Reopened dependency: {tid}")
            visited.add(tid)
            meta = index[tid]
            if meta["pool"] == "design":
                self._require_frozen(meta)
            for dep, expected in meta.get("design_hashes", {}).items():
                if index.get(dep, {}).get("doc_hash") != expected:
                    raise TaskPoolReclaimRequired(f"Design changed or reopened: {dep}")
            if "dependency_versions" in meta and self._versions_changed(
                meta["dependency_versions"], self._versions(meta, index)
            ):
                raise TaskPoolReclaimRequired(f"Upstream completion changed: {tid}")
            pending.extend(meta.get("depends_on", []))
        for tid in visited:
            self._archived(tid, index[tid], archives)
        checked.update(visited)

    def _ready(self, cfg, task, tasks, index, archives=None, close=False):
        self._validate_definition(cfg, task, tasks, index)
        close = close or task["pool"] == "qa"
        unmet = [d for d in task["depends_on"] if self._dep_state(d, tasks, index, close=close)[0] is None]
        if unmet:
            message = f"Cannot use {task['id']}: unmet dependencies {unmet}"
            if task.get("status") == "in_progress":
                raise TaskPoolReclaimRequired(message)
            raise TaskPoolError(message)
        done_deps = [d for d in task["depends_on"] if d in index]
        if done_deps:
            self._check_completions(done_deps, index, set(), archives)
        for dep in task["depends_on"]:
            meta, kind = self._dep_state(dep, tasks, index, close=close)
            if kind == "done" and meta.get("pool") == "design":
                self._require_frozen(meta)
        if "dependency_versions" in task and self._versions_changed(
            task["dependency_versions"], self._versions(task, index, tasks)
        ):
            raise TaskPoolReclaimRequired("Upstream completion changed. Release and claim again.")
        docs = set()
        for dep in task["depends_on"]:
            meta, kind = self._dep_state(dep, tasks, index, close=close)
            if not meta or meta.get("pool") != "design":
                continue
            if kind == "done" and meta.get("frozen_doc"):
                docs.add(local_path(self.repo_root, meta["frozen_doc"]))
            elif kind == "review":
                docs.add(design_path(self.repo_root, meta))
        if (
            task["pool"] == "dev"
            and task.get("milestone_doc")
            and local_path(self.repo_root, task["milestone_doc"]) not in docs
        ):
            raise TaskPoolError("milestone_doc must correspond to a frozen dependency.")
        if task.get("design_hashes") is not None:
            current = self._design_hashes(task, index)
            if any(current.get(dep) != expected for dep, expected in task["design_hashes"].items()):
                raise TaskPoolReclaimRequired("Design changed. Release and claim again.")

    @staticmethod
    def _design_hashes(task, index):
        return {
            dep: index[dep]["doc_hash"]
            for dep in task["depends_on"]
            if dep in index
            and index[dep]["pool"] == "design"
            and index[dep].get("design_kind", "contract") != "plan"
        }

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
                    and not any(p.startswith(prefix) for prefix in self.evidence_prefixes())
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
                if dep in done_index and done_index[dep].get("submitted_commit"):
                    check_merged(self.repo_root, done_index[dep])
        return eligible
