"""Cross-task coordination, recommendations and integration verdicts."""

from __future__ import annotations

import datetime as dt
from typing import Any

from task_checks import TaskPoolError, TaskPoolReclaimRequired, check_merged, content, git, strings, verify_command, worktree_dirty
from task_storage import file_lock, parse_iso, utc_now_iso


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
                if t["status"] in ("pending", "proposed"):
                    action = "claim"
                    candidates = self._prepare_claim(cfg, t, tasks, index, archives=archives)
                    order = hints.get(route, [])
                    if order != [] and not strings(order):
                        raise TaskPoolError(f"Invalid routing_hints for {route}")
                    candidates = [n for n in dict.fromkeys(order + candidates) if n in candidates]
                elif t["status"] == "in_review":
                    action = "merge" if self._needs_merge(cfg, t) else "review"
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
                skipped.append(
                    {
                        "task_id": t["id"],
                        "reason": "No eligible independent member. Ask the orchestrator to adjust staffing.",
                    }
                )
                continue
            if actor and actor not in candidates:
                skipped.append(
                    {"task_id": t["id"], "reason": f"{actor} is not an eligible candidate for this task."}
                )
                continue
            candidates.sort(key=lambda n: (n != actor, n in busy))
            result.append(
                {
                    "task_id": t["id"],
                    "title": t.get("title", ""),
                    "pool": t["pool"],
                    "action": action,
                    "actor": candidates[0],
                }
            )
            busy.add(candidates[0])
            if limit and len(result) == limit:
                break
        if limit:
            return {
                "next": result,
                "skipped": skipped[:limit],
                "limit": limit,
                "next_count": len(result),
                "skipped_count": len(skipped),
            }
        return {"next": result, "skipped": skipped, "next_count": len(result), "skipped_count": len(skipped)}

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
        dirty = worktree_dirty(
            self.repo_root,
            extra_excludes=(
                "--",
                ".",
                ":(exclude)docs/tasks/**",
                ":(exclude).lan-collab/**",
                ":(exclude)docs/queue/**",
                ":(exclude)docs/plan.md",
            ),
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

    def _overlap_ids(self, tasks):
        path_map = {task["id"]: self._write_paths(task) for task in tasks}
        exclusive = {
            task["id"]
            for task in tasks
            if task["pool"] in ("dev", "qa") and not path_map[task["id"]]
        }
        overlapping = set(exclusive)
        ids = list(path_map)
        for index, left in enumerate(ids):
            for right in ids[index + 1 :]:
                if left in exclusive or right in exclusive:
                    overlapping.update((left, right))
                    continue
                if any(
                    self._covers(a, b) or self._covers(b, a)
                    for a in path_map[left]
                    for b in path_map[right]
                ):
                    overlapping.update((left, right))
        return overlapping, path_map

    def _coordination_rows(self, tasks, open_tasks, done_index):
        overlapping, path_map = self._overlap_ids(open_tasks)
        rows = []
        for task in tasks:
            waiting_for = [
                dep
                for dep in task.get("depends_on", [])
                if self._dep_state(dep, open_tasks, done_index, close=task["pool"] == "qa")[0] is None
            ]
            row = {
                "id": task["id"],
                "title": task.get("title", ""),
                "pool": task["pool"],
                "priority": task.get("priority", "P1"),
                "status": task["status"],
                "owner": task.get("owner"),
            }
            if task.get("depends_on"):
                row["depends_on"] = task["depends_on"]
            if waiting_for:
                row["waiting_for"] = waiting_for
            if task["status"] == "blocked":
                row["blocked_reason"] = task["history"][-1].get("reason")
            if task["id"] in overlapping:
                row["reserved_paths"] = sorted(path_map[task["id"]])
            rows.append(row)
        return rows

    def _page_recommend(self, cfg, open_tasks, done_index, milestone_id, actor, pool, limit):
        full = self._recommend(cfg, open_tasks, done_index, milestone_id, actor, pool)
        page_limit = 5 if limit is None else limit
        return {
            "next": full["next"][:page_limit],
            "skipped": full["skipped"][:page_limit],
            "limit": page_limit,
            "next_count": full["next_count"],
            "skipped_count": full["skipped_count"],
        }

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
        offset=0,
    ) -> dict[str, Any]:
        recommend = recommend or actor is not None or pool is not None
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 500):
            raise TaskPoolError("Use limit 1..500.")
        if type(offset) is not int or offset < 0:
            raise TaskPoolError("Use offset >= 0.")
        if recommend and verify_project:
            raise TaskPoolError("Choose either recommendations or project verification.")
        if recommend and offset:
            raise TaskPoolError("Use offset with overview status, not --next.")
        if summary:
            if milestone_id or verify_project or recommend or actor or pool or offset:
                raise TaskPoolError("Use --summary alone. Use list for filters.")
            return self.project_summary()
        if milestone_id and verify_project:
            raise TaskPoolError("Choose either one milestone or the whole project.")
        if not self.config_path.exists() and not self.journal.exists():
            raise TaskPoolError(f"Task pool not initialized in {self.repo_root}.")
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
        if recommend:
            page = self._page_recommend(cfg, open_tasks, done_index, milestone_id, actor, pool, limit)
            with file_lock(self.lock_path):
                if self._load_state() != (cfg, open_tasks, done_index):
                    page.update(next=[], skipped=[], next_count=0, skipped_count=0, snapshot_changed=True)
            return page
        now_dt = dt.datetime.now(dt.timezone.utc)

        expired_leases = []
        for t in open_tasks:
            if t["status"] == "in_progress" and t.get("claimed_at"):
                claimed_dt = parse_iso(t["claimed_at"])
                lease_hours = t.get("lease_hours") or cfg.get("workspace_policy", {}).get("default_lease_hours", 12)
                if (now_dt - claimed_dt).total_seconds() > lease_hours * 3600:
                    expired_leases.append(
                        {"id": t["id"], "owner": t["owner"], "claimed_at": t["claimed_at"]}
                    )

        summary: dict[str, Any] = {
            "project": cfg.get("project_name"),
            "participants": self._team(cfg)["participants"],
            "mode": cfg.get("project_mode"),
            "open_count": len(open_tasks),
            "done_count": len(done_index),
            "open_by_status": {},
        }
        if expired_leases:
            summary["expired_leases"] = expired_leases
        for t in open_tasks:
            st = t["status"]
            summary["open_by_status"][st] = summary["open_by_status"].get(st, 0) + 1

        scoped = (
            [t for t in open_tasks if t.get("milestone_id") == milestone_id]
            if milestone_id
            else open_tasks
        )
        rows = self._coordination_rows(scoped, open_tasks, done_index)
        page_limit = 20 if limit is None else limit
        page = rows[offset : offset + page_limit]
        summary["coordination"] = page
        summary["coordination_total"] = len(rows)
        summary["coordination_offset"] = offset
        summary["coordination_next_offset"] = offset + page_limit if offset + page_limit < len(rows) else None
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
        if checking:
            with file_lock(self.lock_path):
                changed = self._load_state() != (cfg, open_tasks, done_index)
                if integration["commit"] and integration["status"] == "PASSED":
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
                    summary[report_key]["verdict"] = "IN_PROGRESS"
                    if integration["status"] == "PASSED":
                        integration["status"] = "STALE"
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
                    "pools": rc.get("pools", []),
                    "can_merge_shared": rc.get("can_merge_shared", False),
                }
                for name, rc in roles.items()
            },
            "routing_hints": cfg.get("routing_hints", {}),
            "pools": pools,
            "merge_owner": [n for rc in roles.values() if rc.get("can_merge_shared") for n in rc["names"]],
            "milestone_exit_commands": cfg["workspace_policy"].get("milestone_exit_commands", []),
        }

    def batch_next(self, actor=None, pool=None, milestone_id=None, limit=None):
        if not self.config_path.exists() and not self.journal.exists():
            raise TaskPoolError(f"Task pool not initialized in {self.repo_root}.")
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
        rec = self._recommend(cfg, open_tasks, done_index, milestone_id, actor, pool)
        batch = [item for item in rec.get("next", []) if item.get("action") == "claim"]
        skipped = rec.get("skipped", [])
        if limit is not None:
            if type(limit) is not int or not 1 <= limit <= 500:
                raise TaskPoolError("Use limit 1..500.")
            return {
                "batch": batch[:limit],
                "skipped": skipped[:limit],
                "count": min(len(batch), limit),
                "batch_count": len(batch),
                "skipped_count": len(skipped),
                "limit": limit,
            }
        return {"batch": batch, "skipped": skipped, "count": len(batch)}

    def human_status(self):
        if not self.config_path.exists() and not self.journal.exists():
            raise TaskPoolError(f"Task pool not initialized in {self.repo_root}.")
        with file_lock(self.lock_path):
            cfg, open_tasks, done_index = self._load_state()
        git_ready = True
        try:
            git(self.repo_root, "rev-parse", "--verify", "HEAD")
        except TaskPoolError:
            git_ready = False
        commands = cfg["workspace_policy"].get("milestone_exit_commands", [])
        design_open = [t for t in open_tasks if t["pool"] == "design"]
        dev_open = [t for t in open_tasks if t["pool"] == "dev"]
        qa_open = [t for t in open_tasks if t["pool"] == "qa"]
        if not git_ready:
            stage, name = 0, "立项"
        elif design_open:
            stage, name = 1, "契约设计"
        elif dev_open:
            stage, name = 3, "研发实现"
        elif qa_open:
            stage, name = 4, "独立验收"
        else:
            stage, name = 5, "阶段关闭和交付"
        done_items = [f"{tid} {meta.get('pool')}" for tid, meta in done_index.items()]
        done = done_items[:8]
        if len(done_items) > 8:
            done.append(f"还有 {len(done_items) - 8} 项")
        remaining = [f"{t['id']} {t['status']} {t.get('title', '')}".strip() for t in open_tasks[:8]]
        if len(open_tasks) > 8:
            remaining.append(f"还有 {len(open_tasks) - 8} 项")
        nxt = self._recommend(cfg, open_tasks, done_index, None, None, None)
        next_actor = nxt["next"][0]["actor"] if nxt.get("next") else "PM"
        product, process = self._file_kinds()
        participants = [n for n in cfg.get("participants", []) if n != "PM"]
        qa_fallback = (
            "人手不足，独立验收改由用户（PM）亲自做"
            if len(participants) <= 2
            else "按作者回避规则安排未参与开发的测试者"
        )
        text = "\n".join(
            [
                f"现在处于阶段 {stage}：{name}",
                "已完成：" + ("；".join(done) if done else "还没有完成项"),
                "还差：" + ("；".join(remaining) if remaining else "没有未结任务"),
                f"下一步：{next_actor}",
                "产品文件先看：" + ("，".join(product[:8]) if product else "仓库业务目录"),
                "过程文件（账本）：" + "，".join(process[:8]),
                "回归命令：" + ("已配置" if commands else "未配置"),
                qa_fallback,
            ]
        )
        if not git_ready:
            text = "仓库还没有初始提交，先由用户提交现有文件，不要进入研发。\n" + text
        return {
            "stage": stage,
            "stage_name": name,
            "done": done,
            "remaining": remaining,
            "next_actor": next_actor,
            "product_files": product[:8],
            "process_files": process[:8],
            "product_count": len(product),
            "process_count": len(process),
            "qa_fallback": qa_fallback,
            "regression": "configured" if commands else "未配置",
            "git_ready": git_ready,
            "text": text,
        }

    def _file_kinds(self):
        product, process = [], []
        skip = {
            ".git",
            ".worktrees",
            "__pycache__",
            ".pytest_cache",
            ".lan-collab",
            "node_modules",
            "dist",
            "vendor",
            ".venv",
            "venv",
            "build",
        }
        for path in sorted(self.repo_root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(self.repo_root).as_posix()
            if any(part in skip for part in path.relative_to(self.repo_root).parts):
                continue
            if rel.startswith(("docs/tasks/", "docs/queue/", ".lan-collab/")) or rel == "docs/plan.md":
                process.append(rel)
            else:
                product.append(rel)
        return product, process

    ROLE_LABELS = {
        "architect": "编排者",
        "developer": "执行者",
        "reviewer": "复核人",
        "qa": "测试者",
        "product": "产品",
    }
    WAIT_ALLOWED = {
        "architect": ["继续排下一批任务", "检查已入池任务是否缺实施说明", "核对依赖有没有写错"],
        "developer": ["复查自己刚提交的测试和证据", "准备下一项已就绪任务", "当前项被打回时按意见修改"],
        "reviewer": ["看待审队列", "核对提交、测试和范围"],
        "qa": ["等上游开发合入", "先准备样例仓库和验收脚本"],
        "product": ["核对阶段结论", "等待用户决定范围或交付"],
    }

    def _read_waits(self):
        data = self._read_json(self.waits_path, default={})
        if not isinstance(data, dict):
            raise TaskPoolError("Invalid wait ledger.")
        return data

    def _role_names(self, cfg, actor):
        return self._resolve_actor_roles(cfg, actor)

    def _allowed_while_waiting(self, roles):
        allowed = []
        for role in roles:
            for item in self.WAIT_ALLOWED.get(role, []):
                if item not in allowed:
                    allowed.append(item)
        return allowed or ["核对自己已提交的证据"]

    def _needs_merge(self, cfg, task):
        if cfg.get("pools", {}).get(task.get("pool"), {}).get("isolation") != "git_worktree":
            return False
        if not task.get("submitted_commit") or not task.get("base_branch"):
            return True
        try:
            check_merged(self.repo_root, task)
        except TaskPoolError:
            return True
        return False

    def _owned_action(self, cfg, task, tasks, index):
        try:
            self._ready(cfg, task, tasks, index)
        except TaskPoolReclaimRequired:
            return "reclaim"
        except TaskPoolError:
            pass
        return "resume"

    def _primary_ready(self, cfg, tasks, index, actor):
        ready = []
        for task in tasks:
            if task.get("owner") == actor and task["status"] == "in_progress":
                ready.append(
                    {
                        "action": self._owned_action(cfg, task, tasks, index),
                        "task_id": task["id"],
                        "pool": task["pool"],
                        "lease_id": task.get("lease_id"),
                        "title": task.get("title", ""),
                    }
                )
        roles = self._role_names(cfg, actor)
        if self._can_add_batch(cfg, roles) and not any(item.get("action") in ("resume", "reclaim") for item in ready):
            ready.append(
                {
                    "action": "add_batch",
                    "task_id": "",
                    "pool": "",
                    "title": "排入下一批任务",
                }
            )
        recommended = self._recommend(cfg, tasks, index, None, actor, None)
        seen = {item["task_id"] for item in ready if item.get("task_id")}
        for item in recommended.get("next", []):
            if item["task_id"] in seen:
                continue
            ready.append(
                {
                    "action": item["action"],
                    "task_id": item["task_id"],
                    "pool": item["pool"],
                    "title": item.get("title", ""),
                }
            )
            seen.add(item["task_id"])
        if "architect" in roles or "reviewer" in roles or "product" in roles:
            for task in tasks:
                if task["id"] in seen:
                    continue
                if task["status"] in ("pending", "deferred") and not content(task.get("implementation")):
                    ready.append(
                        {
                            "action": "fix_notes",
                            "task_id": task["id"],
                            "pool": task["pool"],
                            "title": task.get("title", ""),
                        }
                    )
        return ready

    def _can_add_batch(self, cfg, roles):
        commands = cfg.get("roles", {}).get("architect", {}).get("commands", [])
        return "architect" in roles and "add" in commands

    def _watch_ready(self, ready):
        visible = list(ready[:5])
        batch = next((item for item in ready if item.get("action") == "add_batch"), None)
        if batch and batch not in visible:
            kept = [item for item in ready if item.get("action") in ("resume", "reclaim")]
            rest = [item for item in ready if item is not batch and item not in kept]
            visible = (kept + [batch] + rest)[:5]
        return visible

    def _wait_satisfied(self, cfg, record, tasks, index):
        until = record.get("until") or "done"
        waiting_on = record.get("waiting_on") or []
        if until == "user":
            return False
        if not waiting_on:
            return bool(tasks)
        open_map = {task["id"]: task for task in tasks}
        for tid in waiting_on:
            task = open_map.get(tid)
            if until == "settled":
                if tid in index:
                    continue
                if task and task["status"] != "in_review":
                    continue
                return False
            if until == "done":
                if tid not in index:
                    return False
            elif until == "merged":
                if tid not in index:
                    return False
                meta = index[tid]
                if meta.get("submitted_commit"):
                    try:
                        check_merged(self.repo_root, meta)
                    except TaskPoolError:
                        return False
            elif until == "claimable":
                if not task or task["status"] not in ("pending", "proposed"):
                    return False
                try:
                    self._prepare_claim(cfg, task, tasks, index)
                except (TaskPoolError, TypeError, KeyError):
                    return False
            else:
                raise TaskPoolError(f"Unknown wait condition: {until}")
        return True

    def _infer_wait(self, cfg, tasks, index, actor, roles):
        reviewers = []
        for role in cfg.get("roles", {}).values():
            if "done" in role.get("commands", []):
                reviewers.extend(role.get("names", []))
        reviewers = [name for name in dict.fromkeys(reviewers) if name != actor]
        own_blocked = [task["id"] for task in tasks if task["status"] == "blocked" and task.get("owner") == actor]
        if own_blocked:
            return {
                "actor": actor,
                "status": "waiting",
                "waiting_on": own_blocked,
                "until": "settled",
                "because": "任务已阻塞，等待解阻后再继续",
                "waiting_for": "复核人或产品负责人",
                "allowed": self._allowed_while_waiting(roles),
                "resume_when": "阻塞任务被 unblock",
            }
        own_review = [
            task["id"]
            for task in tasks
            if task["status"] == "in_review" and task.get("owner") == actor
        ]
        if own_review:
            who = "、".join(reviewers) or "复核人"
            return {
                "actor": actor,
                "status": "waiting",
                "waiting_on": own_review,
                "until": "settled",
                "because": "已提交，等待复核通过或打回",
                "waiting_for": who,
                "allowed": self._allowed_while_waiting(roles),
                "resume_when": "、".join(f"{tid} 变为 done 或被 reject" for tid in own_review),
            }
        blocked_deps = []
        for task in tasks:
            if task["status"] not in ("pending", "proposed"):
                continue
            try:
                self._authorize(cfg, actor, "claim", task["pool"])
            except TaskPoolError:
                continue
            unmet = [
                dep
                for dep in task.get("depends_on", [])
                if self._dep_state(dep, tasks, index, close=task["pool"] == "qa")[0] is None
            ]
            if unmet:
                blocked_deps.append((task, unmet))
        if blocked_deps:
            waiting_on = sorted({dep for _, unmet in blocked_deps for dep in unmet})
            downstream = "、".join(task["id"] for task, _ in blocked_deps)
            until = "done" if any(task["pool"] == "qa" for task, _ in blocked_deps) else "done"
            return {
                "actor": actor,
                "status": "waiting",
                "waiting_on": waiting_on,
                "until": until,
                "because": f"下游 {downstream} 依赖这些前置任务",
                "waiting_for": "上游任务负责人或复核人",
                "allowed": self._allowed_while_waiting(roles),
                "resume_when": "、".join(f"{tid} 进入完成索引" for tid in waiting_on),
            }
        pending_review = [task["id"] for task in tasks if task["status"] == "in_review"]
        if "reviewer" in roles and not pending_review and tasks:
            return {
                "actor": actor,
                "status": "waiting",
                "waiting_on": [task["id"] for task in tasks if task["status"] == "in_progress"],
                "until": "settled",
                "because": "当前没有待审项",
                "waiting_for": "执行者提交",
                "allowed": self._allowed_while_waiting(roles),
                "resume_when": "出现 in_review 任务",
            }
        if tasks:
            return {
                "actor": actor,
                "status": "waiting",
                "waiting_on": [task["id"] for task in tasks],
                "until": "done",
                "because": "当前没有属于本人角色且已就绪的工作",
                "waiting_for": "其他成员完成当前步骤",
                "allowed": self._allowed_while_waiting(roles),
                "resume_when": "出现可领取或待复核任务",
            }
        return None

    def _idle_wait(self, cfg, tasks, index, actor, roles):
        record = self._infer_wait(cfg, tasks, index, actor, roles)
        if record:
            return record
        architects = cfg.get("roles", {}).get("architect", {}).get("names") or []
        who = "、".join(architects) or "编排者"
        return {
            "actor": actor,
            "status": "waiting",
            "waiting_on": [],
            "until": "done",
            "because": "当前没有未结任务，等待编排者排入下一批；阶段关闭仍由用户决定",
            "waiting_for": who,
            "allowed": self._allowed_while_waiting(roles),
            "resume_when": "出现未结任务",
        }

    def _watch_text(self, action, actor, roles, ready, wait, reason):
        labels = "、".join(self.ROLE_LABELS.get(role, role) for role in roles) or "成员"
        if action == "continue":
            parts = []
            for item in ready[:5]:
                task_id = item.get("task_id") or ""
                parts.append(f"{item['action']} {task_id}".strip() if task_id else item.get("title") or item["action"])
            current = "、".join(parts) or "继续当前工作"
            return f"{actor} 是{labels}，现在可以继续：{current}。"
        if action == "waiting":
            who = wait.get("waiting_for") or "其他成员"
            what = "、".join(wait.get("waiting_on") or []) or "前置条件"
            resume = wait.get("resume_when") or "条件满足"
            return f"{actor} 在等 {who} 处理 {what}，{resume} 后继续。"
        return f"{actor} 现在缺条件或缺决定：{reason}。这件事需要用户处理。"

    def wait_for(self, actor, waiting_on=None, until=None, because="", allowed=None):
        if not self.config_path.exists() and not self.journal.exists():
            raise TaskPoolError(f"Task pool not initialized in {self.repo_root}.")
        waiting_on = [item for item in (waiting_on or []) if item]
        with file_lock(self.lock_path):
            cfg, tasks, index = self._load_state()
            roles = self._role_names(cfg, actor)
            self._authorize(cfg, actor, "status")
            known = {task["id"] for task in tasks} | set(index)
            missing = [tid for tid in waiting_on if tid not in known]
            if missing:
                raise TaskPoolError(f"Unknown wait target: {missing}")
            if until is None:
                until = (
                    "settled"
                    if any(task["id"] in waiting_on and task["status"] == "in_review" for task in tasks)
                    else "done"
                )
            if until not in {"done", "settled", "merged", "claimable", "user"}:
                raise TaskPoolError("Wait until must be done, settled, merged, claimable or user.")
            reviewers = []
            for role in cfg.get("roles", {}).values():
                if "done" in role.get("commands", []):
                    reviewers.extend(name for name in role.get("names", []) if name != actor)
            waiting_for = "用户" if until == "user" else ("、".join(dict.fromkeys(reviewers)) or "其他成员")
            record = {
                "actor": actor,
                "status": "waiting",
                "waiting_on": waiting_on,
                "until": until,
                "because": because or "等待前置条件满足",
                "waiting_for": waiting_for,
                "allowed": allowed or self._allowed_while_waiting(roles),
                "resume_when": (
                    "用户给出决定"
                    if until == "user"
                    else "、".join(f"{tid} 满足 {until}" for tid in waiting_on) or "条件满足"
                ),
                "roles": roles,
                "since": utc_now_iso(),
            }
            waits = self._read_waits()
            waits[actor] = record
            self._save_state(tasks, index, {self.waits_path: waits})
            return record

    def clear_wait(self, actor):
        if not actor:
            raise TaskPoolError("Clearing a wait requires --actor.")
        if not self.config_path.exists() and not self.journal.exists():
            raise TaskPoolError(f"Task pool not initialized in {self.repo_root}.")
        with file_lock(self.lock_path):
            cfg, tasks, index = self._load_state()
            self._authorize(cfg, actor, "status")
            waits = self._read_waits()
            record = waits.pop(actor, None)
            if record is not None:
                self._save_state(tasks, index, {self.waits_path: waits})
            return {"status": "cleared" if record else "noop", "actor": actor, "wait": record}

    def watch(self, actor):
        if not actor:
            raise TaskPoolError("Watch requires --actor.")
        if not self.config_path.exists() and not self.journal.exists():
            raise TaskPoolError(f"Task pool not initialized in {self.repo_root}.")
        # Phase 1: consistent snapshot and authorization under a short lock.
        with file_lock(self.lock_path):
            cfg, tasks, index = self._load_state()
            roles = self._role_names(cfg, actor)
            self._authorize(cfg, actor, "status")
            record = self._read_waits().get(actor)
        # Phase 2: no lock held; every git check and computation runs on the snapshot.
        ready = self._primary_ready(cfg, tasks, index, actor)
        git_ready = True
        try:
            git(self.repo_root, "rev-parse", "--verify", "HEAD")
        except TaskPoolError:
            git_ready = False
        cleared = None
        if record and record.get("until") == "user":
            action, reason = "blocked", record.get("because") or "等待用户决定"
        elif not git_ready and any(item.get("pool") in ("dev", "qa") for item in ready):
            action, reason, ready = "blocked", "仓库还没有初始提交", []
        else:
            if record and self._wait_satisfied(cfg, record, tasks, index):
                cleared = record
                record = None
            if ready:
                action, reason = "continue", ""
            elif record:
                action, reason = "waiting", record.get("because") or ""
            else:
                record = self._idle_wait(cfg, tasks, index, actor, roles)
                action, reason = "waiting", record.get("because") or ""
        # Phase 3: persist a satisfied wait clear under a second short lock. State is
        # reloaded so shard writes use fresh content, and a changed record is kept.
        if cleared is not None:
            with file_lock(self.lock_path):
                _, fresh_tasks, fresh_index = self._load_state()
                fresh_waits = self._read_waits()
                if fresh_waits.get(actor) == cleared:
                    fresh_waits.pop(actor, None)
                    self._save_state(fresh_tasks, fresh_index, {self.waits_path: fresh_waits})
        ready_count = len(ready)
        visible = self._watch_ready(ready)
        return {
            "action": action,
            "actor": actor,
            "roles": roles,
            "ready": visible,
            "ready_count": ready_count,
            "wait": record,
            "allowed": (record or {}).get("allowed") or self._allowed_while_waiting(roles),
            "reason": reason,
            "text": self._watch_text(action, actor, roles, visible, record or {}, reason),
        }

    def register_idle_wait(self, actor, task_id):
        with file_lock(self.lock_path):
            cfg, tasks, index = self._load_state()
        # Ready computation and its git checks run outside the lock; wait_for
        # re-loads under its own lock and watch re-evaluates every cycle.
        ready = [item for item in self._primary_ready(cfg, tasks, index, actor) if item.get("action") != "add_batch"]
        if ready:
            return None
        waiting_on = [
            task["id"]
            for task in tasks
            if task.get("owner") == actor and task["status"] == "in_review"
        ] or [task_id]
        return self.wait_for(
            actor,
            waiting_on=waiting_on,
            until="settled",
            because="已提交，等待复核通过或打回",
        )
