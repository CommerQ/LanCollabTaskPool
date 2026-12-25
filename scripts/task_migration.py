"""Reviewable, additive import. A migration never assigns a lease or certifies completion."""

from __future__ import annotations

from collections import defaultdict
from graphlib import CycleError, TopologicalSorter
from inspect import signature

from task_baseline import counts, excerpt, page, report_id, report_path
from task_checks import TaskPoolError, content, design_path, strings
from task_storage import enforce_account, file_lock, utc_now_iso


def proposals(items, mapped, requested, brownfield):
    """Support splits and merges. Without explicit tasks, create scoped design follow-ups."""
    remaining = {
        r["id"]: r for r in items if r["id"] not in mapped and r["status"] not in {"VERIFIED", "OBSOLETE"}
    }
    if requested is None:
        grouped = defaultdict(list)
        for cid, r in remaining.items():
            grouped[r["source"], r["legacy_id"], r["milestone_id"]].append(cid)
        requested = []
        for (_, legacy, mid), group in grouped.items():
            for start in range(0, len(group), 10):
                ids = group[start : start + 10]
                suffix = f" ({start // 10 + 1})" if len(group) > 10 else ""
                tid = report_id("DES-BASE", sorted(ids))
                requested.append(
                    {
                        "id": tid,
                        "pool": "design",
                        "milestone_id": mid,
                        "criteria": ids,
                        "title": f"核对 {excerpt(legacy, 80)} 并拆分未完成事项{suffix}",
                        "target_doc": f"docs/architecture/{tid}.md",
                        "depends_on": ["DES-AUDIT-001"] if brownfield else [],
                        "acceptance_criteria": [
                            f"核对并记录后续任务或补验结论 · {remaining[key]['criterion']}" for key in ids
                        ],
                    }
                )
    if not isinstance(requested, list):
        raise TaskPoolError("Expected an array of task proposals.")
    by_id = {}
    for row in requested:
        if not isinstance(row, dict) or not content(row.get("id")) or not strings(row.get("criteria")):
            raise TaskPoolError("Each proposed task needs id and criteria IDs.")
        tid = row["id"]
        refs = row["criteria"]
        if tid in by_id or len(set(refs)) != len(refs) or set(refs) - remaining.keys():
            raise TaskPoolError(f"Duplicate target or invalid criterion mapping: {tid}")
        deps = row.get("depends_on", [])
        if deps != [] and not strings(deps):
            raise TaskPoolError("Expected dependency IDs.")
        if not content(row.get("pool")) or row["pool"] not in ("design", "dev", "qa"):
            raise TaskPoolError("Specify a design, dev or qa pool.")
        allowed = {
            "id",
            "pool",
            "criteria",
            "title",
            "priority",
            "milestone_id",
            "milestone_title",
            "depends_on",
            "scope",
            "target_doc",
            "spec_doc",
            "milestone_doc",
            "files_likely_touched",
            "preset",
            "acceptance_criteria",
        }
        if set(row) - allowed:
            raise TaskPoolError(f"Unexpected migration fields for {tid}: {sorted(set(row) - allowed)}")
        for key in set(row) - {"criteria", "depends_on", "files_likely_touched", "acceptance_criteria"}:
            if not content(row[key]):
                raise TaskPoolError(f"Expected nonempty text for {key}")
        by_id[tid] = dict(row)
        by_id[tid].setdefault("acceptance_criteria", [remaining[c]["criterion"] for c in refs])
        for cid in refs:
            mapped.setdefault(cid, []).append(tid)
    if remaining.keys() - mapped.keys():
        raise TaskPoolError("Unmapped work remains. Cover every outstanding criterion.")
    graph = {tid: [d for d in row.get("depends_on", []) if d in by_id] for tid, row in by_id.items()}
    try:
        return [by_id[tid] for tid in TopologicalSorter(graph).static_order()]
    except CycleError as exc:
        raise TaskPoolError("Migration dependency cycle.") from exc


def preview(plan):
    lines = [
        "# 迁移预览",
        "",
        f"对账报告 {plan['report_id']} · 提议人 {plan['author']}",
        "",
        "仅新增待领取任务。保留已有任务、历史和验收记录。",
        "",
        "## 新任务",
        "",
    ]
    for row in plan["tasks"]:
        lines.append(
            f"- {row['id']} · {row.get('title', row['pool'])} · 依赖 {', '.join(row.get('depends_on', [])) or '无'}"
        )
    lines += ["", "## 来源与处理", ""]
    for row in plan["mapping"]:
        lines.append(
            f"- {row['legacy_id']} / {row['id']} · {row['criterion']} · {row['status']}（{row['reason']}） → {', '.join(row['targets']) or '仅保留证据与结论'}"
        )
    return "\n".join(lines) + "\n"


class MigrationMixin:
    def takeover(self, operation, options):
        handler = {
            "scan": self.baseline_scan,
            "reconcile": self.baseline_reconcile,
            "plan": self.migrate_plan,
            "apply": self.migrate_apply,
        }.get(operation)
        if handler is None:
            raise TaskPoolError("Unknown takeover operation.")
        try:
            signature(handler).bind(**options)
        except TypeError as exc:
            raise TaskPoolError(str(exc)) from exc
        return handler(**options)

    def _migration_tasks(self, plan, cfg, tasks, done, executor=None):
        existing = {t["id"] for t in tasks} | set(done)
        batch = list(tasks)
        pid = report_id("MIG", plan)
        design_docs = {design_path(self.repo_root, t) for t in tasks if t["pool"] == "design"}
        for row in plan["tasks"]:
            if executor:
                self._authorize(cfg, executor, "add", row["pool"])
            missing = set(row.get("depends_on", [])) - existing
            if missing:
                raise TaskPoolError(f"Unknown migration dependencies: {sorted(missing)}")
            payload = dict(row)
            if not self._implementation_text(payload):
                payload["implementation"] = payload.get("title") or "; ".join(
                    payload.get("acceptance_criteria") or ["完成迁移任务"]
                )
            task = self._build_task(
                cfg, plan["author"], payload, batch, done, design_docs=design_docs, require_scope=False
            )
            task["migration_refs"] = row["criteria"]
            if executor:
                task["history"][-1].update(actor=executor, action="migrate", plan_id=pid)
            batch.append(task)
            existing.add(task["id"])
        if self._detect_dependency_cycles(batch):
            raise TaskPoolError("Dependency cycle in the combined task pool.")
        # Reuse the exact partition, document collision and identifier checks without publishing.
        self._partition_writes(cfg, batch, done, {})
        return batch

    def migrate_plan(self, report, actor, proposed=None):
        with file_lock(self.lock_path):
            cfg, tasks, done = self._load_state()
            self._authorize(cfg, actor, "status")
            record = self._load_report(report, "REC")
            if actor != record["actor"] or actor == "PM":
                raise TaskPoolError("The analyzing agent must author the plan.")
            self._require_snapshot(record["scan_id"])
            mapped = {}
            cache = {}
            for task in tasks + [self._archived(tid, m, cache) for tid, m in done.items()]:
                for cid in task.get("migration_refs", []):
                    mapped.setdefault(cid, []).append(task["id"])
            for item in record["items"]:
                if item["current"]:
                    mapped[item["id"]] = [item["current"]]
            rows = proposals(record["items"], mapped, proposed, cfg["project_mode"] == "brownfield")
            mapping = [
                {k: item[k] for k in ("id", "source", "legacy_id", "status", "current")}
                | {"criterion": excerpt(item["criterion"]), "reason": excerpt(item.get("reason", "未核对"))}
                | {"targets": mapped.get(item["id"], [])}
                for item in record["items"]
            ]
            plan = {
                "author": actor,
                "report_id": report,
                "scan_id": record["scan_id"],
                "tasks": rows,
                "mapping": mapping,
            }
            self._migration_tasks(plan, cfg, tasks, done)
            pid = report_id("MIG", plan)
            folder = report_path(self.pool_root / "migrations", pid, "MIG")
            self._write_json(folder / "mapping.json", mapping)
            self._write_text(folder / "preview.md", preview(plan))
            self._write_json(folder / "plan.json", plan)
            return {
                "plan_id": pid,
                "new": len(rows),
                **counts(mapping),
                "preview": (folder / "preview.md").relative_to(self.repo_root).as_posix(),
                "next": "review" if len(self._team(cfg)["participants"]) > 1 else "approve",
            }

    def migrate_apply(
        self, plan_id, actor, decision="apply", notes=None, pm_confirmation=None, offset=0, limit=5
    ):
        folder = report_path(self.pool_root / "migrations", plan_id, "MIG")
        with file_lock(self.lock_path):
            if decision == "inspect":
                cfg = self._read_json(self.config_path)
            else:
                cfg, tasks, done = self._load_state()
            self._authorize(cfg, actor, "status")
            plan = self._read_json(folder / "plan.json")
            if (
                report_id("MIG", plan) != plan_id
                or self._read_json(folder / "mapping.json") != plan["mapping"]
                or (folder / "preview.md").read_text("utf8") != preview(plan)
            ):
                raise TaskPoolError("Migration plan or preview changed. Regenerate before approval.")
            if decision == "inspect":
                return {
                    "plan_id": plan_id,
                    "new": len(plan["tasks"]),
                    **page(plan["mapping"], offset, limit),
                }
            result_file = folder / "result.json"
            if result_file.exists():
                result = self._read_json(result_file)
                return {"status": "already_applied", "plan_id": plan_id, "created": len(result["created"])}
            report = self._load_report(plan["report_id"], "REC")
            if report["scan_id"] != plan["scan_id"] or report["actor"] != plan["author"]:
                raise TaskPoolError("Inconsistent reconciliation.")
            self._require_snapshot(plan["scan_id"])
            participants = self._team(cfg)["participants"]
            solo = len(participants) == 1
            approval_file = folder / "approval.json"
            approval = self._read_json(approval_file, default={"plan_id": plan_id})
            if approval.get("plan_id") != plan_id:
                raise TaskPoolError("Approval is for another plan.")
            entry = {"actor": actor, "at": utc_now_iso(), "notes": notes}
            if decision in ("reject", "review"):
                if not content(notes):
                    raise TaskPoolError("Review notes required.")
                if actor == plan["author"] or (actor not in participants and actor != "PM"):
                    raise TaskPoolError("Independent review required.")
                if decision == "review" and actor == "PM" and not solo:
                    raise TaskPoolError("Another participating agent must review before PM confirmation.")
                approval = {"plan_id": plan_id, decision: entry}
                self._write_json(approval_file, approval)
                return {"status": decision, "plan_id": plan_id}
            reviewer = approval.get("review", {}).get("actor")
            if "reject" in approval or (
                not solo and (reviewer not in participants or reviewer == plan["author"])
            ):
                raise TaskPoolError("Independent review required before PM approval.")
            if decision == "approve":
                if not content(pm_confirmation) or not content(notes):
                    raise TaskPoolError("Record the human PM's explicit confirmation and review notes.")
                enforce_account(cfg, "PM")
                approval["pm"] = {**entry, "confirmation": pm_confirmation}
                self._write_json(approval_file, approval)
                return {"status": "approved", "plan_id": plan_id, "recorded_by": actor}
            if decision != "apply" or not content(approval.get("pm", {}).get("confirmation")):
                raise TaskPoolError("PM confirmation required for this plan.")
            batch = self._migration_tasks(plan, cfg, tasks, done, actor)
            result = {
                "status": "applied",
                "plan_id": plan_id,
                "actor": actor,
                "at": utc_now_iso(),
                "created": [t["id"] for t in batch[len(tasks) :]],
                "approval": approval,
            }
            self._require_snapshot(plan["scan_id"])
            self._save_state(batch, done, {result_file: result})
            return {
                "status": "applied",
                "plan_id": plan_id,
                "created": len(result["created"]),
                "next": "status --verify-project",
            }
