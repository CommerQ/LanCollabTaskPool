"""Read-only views. Only show needs a task partition or archive."""

from __future__ import annotations

from collections import Counter

from task_checks import TaskPoolError
from task_partitions import index_entry
from task_storage import file_lock


def _row(tid, meta):
    return {"id": tid, **index_entry(meta)}


class QueryMixin:
    def project_summary(self):
        with file_lock(self.lock_path):
            cfg, active, done = self._indexes()
        stages = {}
        for entries, field in ((active, "open_count"), (done, "done_count")):
            for meta in entries.values():
                stage = stages.setdefault(meta["milestone_id"], {"open_count": 0, "done_count": 0})
                stage[field] += 1
        return {
            "project": cfg["project_name"],
            "open_count": len(active),
            "done_count": len(done),
            "open_by_status": dict(Counter(t["status"] for t in active.values())),
            "milestones": stages,
        }

    def list_tasks(self, milestone_id=None, pool=None, include_done=False, offset=0, limit=20):
        if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 500:
            raise TaskPoolError("Expected offset >= 0 and limit between 1 and 500.")
        with file_lock(self.lock_path):
            _, active, done = self._indexes()
        rows = []
        total = 0
        for entries in (active, done) if include_done else (active,):
            for tid, meta in entries.items():
                if milestone_id and meta["milestone_id"] != milestone_id:
                    continue
                if pool and meta["pool"] != pool:
                    continue
                if offset <= total < offset + limit:
                    rows.append(_row(tid, meta))
                total += 1
        return {
            "total": total,
            "offset": offset,
            "tasks": rows,
            "next_offset": offset + limit if offset + limit < total else None,
        }

    def show_task(self, task_id, brief=False):
        with file_lock(self.lock_path):
            _, active, done = self._indexes()
            if task_id in done:
                task = self._archived(task_id, done[task_id], {})
            elif task_id not in active:
                raise TaskPoolError(f"Unknown task: {task_id}")
            else:
                meta = active[task_id]
                tasks = self._read_part(meta["milestone_id"], meta["part"], active)
                if task_id not in tasks:
                    raise TaskPoolError(f"Missing task in partition: {task_id}")
                task = tasks[task_id]
        if not brief:
            return task
        hidden = {
            "history",
            "template_hash",
            "design_hashes",
            "dependency_versions",
            "worktree_slot",
            "lease_version",
            "custom_skills",
        }
        return {
            key: value
            for key, value in task.items()
            if key not in hidden and value not in (None, [], {}, "")
        }

    def task_tree(self, task_id):
        with file_lock(self.lock_path):
            _, active, done = self._indexes()
        entries = {**active, **done}
        if task_id not in entries:
            raise TaskPoolError(f"Unknown task: {task_id}")
        # Preorder with depth also supports deeply nested splits without Python recursion.
        stack, seen, nodes = [(task_id, 0)], set(), []
        while stack:
            tid, depth = stack.pop()
            if tid in seen:
                raise TaskPoolError(f"Cycle or duplicate child: {tid}")
            seen.add(tid)
            meta = entries[tid]
            nodes.append({**_row(tid, meta), "depth": depth})
            for child in reversed(meta.get("child_ids", [])):
                if entries.get(child, {}).get("parent_id") != tid:
                    raise TaskPoolError(f"Missing or inconsistent child: {child}")
                stack.append((child, depth + 1))
        return {"root": task_id, "nodes": nodes}
