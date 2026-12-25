"""Milestone partitions and task briefs. Caller holds the global task lock."""

from __future__ import annotations

import re
from collections import defaultdict

from task_checks import TaskPoolError, local_path

DEFAULT_STORAGE = {"max_tasks_per_file": 50, "auto_partition": True, "auto_create_task_doc": True}
INDEX_FIELDS = (
    "pool",
    "milestone_id",
    "title",
    "priority",
    "status",
    "owner",
    "parent_id",
    "child_ids",
    "task_doc",
)
PART_PATTERN = r"milestones/[A-Za-z0-9_-]+/tasks\.open\.[0-9]{3,}\.json"


def storage_settings(options):
    if not isinstance(options, dict) or set(options) - DEFAULT_STORAGE.keys():
        raise TaskPoolError("Invalid task_storage settings.")
    result = {**DEFAULT_STORAGE, **options}
    size = result["max_tasks_per_file"]
    if type(size) is not int or size < 1:
        raise TaskPoolError("max_tasks_per_file must be a positive integer.")
    if any(type(result[k]) is not bool for k in ("auto_partition", "auto_create_task_doc")):
        raise TaskPoolError("auto_partition and auto_create_task_doc must be booleans.")
    return result


def index_entry(task):
    return {key: task[key] for key in INDEX_FIELDS if key in task}


def validate_keys(tid, milestone):
    for key in (tid, milestone):
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]+", key)
            or re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", key, re.IGNORECASE)
        ):
            raise TaskPoolError(f"Invalid task or milestone ID: {key!r}")


def task_brief(task):
    files = task.get("files_likely_touched") or []
    writable = ", ".join(files) if files else (task.get("target_doc") or "按实施说明")
    blocked = task.get("out_of_scope") or "未声明的范围不要改"
    if isinstance(blocked, list):
        blocked = "、".join(str(item) for item in blocked)
    return "\n".join(
        [
            f"# {task['id']} {task.get('title') or task['id']}",
            f"依赖：{', '.join(task['depends_on']) or '无'}",
            f"可改：{writable}",
            f"不做：{blocked}",
            "验收：" + "；".join(task["acceptance_criteria"]),
            f"说明：{task.get('implementation') or ''}",
            "",
        ]
    )


class PartitionMixin:
    def _indexes(self):
        self._recover()
        cfg = self._read_json(self.config_path)
        if (
            not isinstance(cfg, dict)
            or cfg.get("schema_version") != 4
            or (self.tasks_dir / "tasks.open.json").exists()
        ):
            raise TaskPoolError(
                "Expected a v4 task pool. Legacy single-file pools cannot be used or migrated."
            )
        storage_settings(cfg.get("task_storage"))
        active = self._read_json(self.index_path)
        done = self._read_json(self.done_index_path)
        if not isinstance(active, dict) or not isinstance(done, dict):
            raise TaskPoolError("Invalid task indexes.")
        self._validate_keys(active, done)
        return cfg, active, done

    @staticmethod
    def _validate_keys(active, done):
        seen, milestones = set(), {}
        for entries in (active, done):
            for tid, meta in entries.items():
                if not isinstance(meta, dict) or meta.get("pool") not in ("design", "dev", "qa"):
                    raise TaskPoolError(f"Invalid index entry: {tid}")
                mid = meta.get("milestone_id")
                validate_keys(tid, mid)
                if tid.lower() in seen or milestones.setdefault(mid.lower(), mid) != mid:
                    raise TaskPoolError(f"Duplicate or case-conflicting task or milestone ID: {mid}/{tid}")
                seen.add(tid.lower())
                valid = (
                    ("proposed", "pending", "in_progress", "blocked", "in_review", "deferred")
                    if entries is active
                    else ("done",)
                )
                if meta.get("status") not in valid:
                    raise TaskPoolError(f"Invalid indexed status for {tid}")
                if entries is active and (type(meta.get("part")) is not int or meta["part"] < 1):
                    raise TaskPoolError(f"Invalid partition number for {tid}")

    def _part_path(self, mid, part):
        return self.milestones_dir / mid / f"tasks.open.{part:03d}.json"

    def _read_part(self, mid, part, active):
        path = self._part_path(mid, part)
        rows = self._read_json(path)
        if not isinstance(rows, list):
            raise TaskPoolError(f"Invalid task partition: {path}")
        found = {}
        for task in rows:
            tid = task.get("id") if isinstance(task, dict) else None
            if (
                not isinstance(tid, str)
                or tid in found
                or task.get("milestone_id") != mid
                or active.get(tid) != dict(index_entry(task), part=part)
            ):
                raise TaskPoolError(f"Inconsistent task partition: {path} ({tid})")
            found[tid] = task
        return found

    def _load_state(self):
        cfg, active, done = self._indexes()
        parts = {(t["milestone_id"], t["part"]) for t in active.values()}
        if set(self.milestones_dir.glob("*/tasks.open.*.json")) != {self._part_path(*p) for p in parts}:
            raise TaskPoolError("Missing or unindexed task partition.")
        records = {}
        for mid, part in parts:
            records.update(self._read_part(mid, part, active))
        if records.keys() != active.keys():
            raise TaskPoolError("Task partition and index disagree.")
        return cfg, [records[tid] for tid in active], done

    def _create_brief(self, task, writes):
        if getattr(self, "layout", "legacy") == "legacy":
            rel = f"docs/tasks/milestones/{task['milestone_id']}/{task['pool']}/{task['id']}.md"
        else:
            rel = f"docs/queue/{task['id']}.md"
        path = local_path(self.repo_root, rel)
        if path.exists() or path in writes:
            raise TaskPoolError(f"Task document already exists: {rel}")
        task["task_doc"] = rel
        writes[path] = task_brief(task)

    def _partition_writes(self, cfg, tasks, done, writes):
        options = storage_settings(cfg["task_storage"])
        limit = options["max_tasks_per_file"] if options["auto_partition"] else len(tasks) + 1
        old = self._read_json(self.index_path, default={})
        active = {t["id"]: dict(index_entry(t), part=1) for t in tasks}
        if len(active) != len(tasks):
            raise TaskPoolError("Duplicate active task ID.")
        self._validate_keys(active, done)
        groups = defaultdict(list)
        pending = []
        # Preserve existing slots so completing one task doesn't renumber later files.
        for task in tasks:
            tid, mid = task["id"], task["milestone_id"]
            part = old.get(tid, {}).get("part", 1)
            if not options["auto_partition"]:
                part = 1
            if tid in old and len(groups[mid, part]) < limit:
                groups[mid, part].append(task)
                active[tid]["part"] = part
            else:
                pending.append(task)
        cursor = defaultdict(lambda: 1)
        for task in pending:
            tid, mid = task["id"], task["milestone_id"]
            if tid not in old and not task.get("task_doc") and options["auto_create_task_doc"]:
                self._create_brief(task, writes)
                active[tid]["task_doc"] = task["task_doc"]
            while len(groups[mid, cursor[mid]]) >= limit:
                cursor[mid] += 1
            active[tid]["part"] = cursor[mid]
            groups[mid, cursor[mid]].append(task)
        previous = {(t["milestone_id"], t["part"]) for t in old.values()}
        for key, rows in groups.items():
            path = self._part_path(*key)
            if key not in previous or rows != self._read_json(path):
                writes[path] = rows
        for key in previous - groups.keys():
            writes[self._part_path(*key)] = None
        if active != old or not self.index_path.exists():
            writes[self.index_path] = active
