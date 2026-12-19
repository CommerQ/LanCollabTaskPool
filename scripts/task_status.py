"""Cross-task coordination, recommendations and integration verdicts."""

from __future__ import annotations

import datetime as dt
from typing import Any

from task_checks import TaskPoolError, git, strings, verify_command
from task_storage import file_lock, parse_iso


class StatusMixin:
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

    def _recommend(self, cfg, tasks, index, milestone, actor, pool, limit=None):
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
            if limit and len(result) == limit:
                break
        if limit:
            return {"next": result, "skipped": skipped[:limit], "limit": limit}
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
        summary=False,
        limit=None,
    ) -> dict[str, Any]:
        if limit is not None and (
            type(limit) is not int
            or not 1 <= limit <= 500
            or not (recommend or actor or pool)
            or verify_project
        ):
            raise TaskPoolError("Use limit 1..500 with --next and without --verify-project.")
        if summary:
            if milestone_id or verify_project or recommend or actor or pool:
                raise TaskPoolError("Use --summary alone. Use list for filters.")
            return self.project_summary()
        if milestone_id and verify_project:
            raise TaskPoolError("Choose either one milestone or the whole project.")
        if not self.config_path.exists() and not self.journal.exists():
            raise TaskPoolError(f"Task pool not initialized in {self.repo_root}.")
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
        if limit is not None:
            return self._recommend(cfg, open_tasks, done_index, milestone_id, actor, pool, limit)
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

    def team(self) -> dict[str, Any]:
        """项目实际分工的只读 JSON 视图，全部从当前配置推导，不写死任何工具名。"""
        if not self.config_path.exists() and not self.journal.exists():
            raise TaskPoolError(f"Task pool not initialized in {self.repo_root}.")
        with file_lock(self.lock_path):
            cfg, _, _ = self._load_state()
        roles = cfg["roles"]
        pools: dict[str, Any] = {}
        for pool, pcfg in cfg["pools"].items():
            members: list[str] = []
            approvers: list[str] = []
            for rc in roles.values():
                if pool not in rc.get("pools", []):
                    continue
                for name in rc["names"]:
                    if name not in members:
                        members.append(name)
                    if "done" in rc.get("commands", []) and name not in approvers:
                        approvers.append(name)
            pools[pool] = {
                "description": pcfg.get("description"),
                "isolation": pcfg.get("isolation"),
                "members": members,
                "approvers": approvers,
            }
        return {
            "status": "ok",
            "project": cfg.get("project_name"),
            "mode": cfg.get("project_mode"),
            "participants": self._team(cfg)["participants"],
            "roles": {
                name: {
                    "names": rc["names"],
                    "parallel": rc.get("parallel"),
                    "pools": rc.get("pools", []),
                    "commands": rc.get("commands", []),
                    "can_merge_shared": rc.get("can_merge_shared", False),
                }
                for name, rc in roles.items()
            },
            "routing_hints": cfg.get("routing_hints", {}),
            "pools": pools,
            "merge_owner": [n for rc in roles.values() if rc.get("can_merge_shared") for n in rc["names"]],
            "milestone_exit_commands": cfg["workspace_policy"].get("milestone_exit_commands", []),
        }
