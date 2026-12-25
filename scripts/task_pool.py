#!/usr/bin/env python3
"""
CLI entrypoint for LanCollabTaskPool (zero third-party dependencies).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from task_pool_core import TaskPoolEngine, TaskPoolError
from task_storage import current_account


def split_names(values):
    return [n for raw in values for n in re.split(r"[,，、]+", raw.strip()) if n]


def select_tools(choices):
    print("请选择项目参与工具，可多选。PM 自动保留，单工具由 PM 手动复核。", file=sys.stderr)
    print("可直接输入任意 IDE 或代理名。以下仅为可选示例。", file=sys.stderr)
    print("  ".join(f"{i}. {n}" for i, n in enumerate(choices, 1)), file=sys.stderr)
    print("输入名称或编号，多个名称用逗号分隔。all 选择上面五个，回车取消。", file=sys.stderr, flush=True)
    try:
        raw = input().strip()
        names = raw.split() if re.fullmatch(r"[1-5](?:\s+[1-5])*", raw) else split_names([raw])
    except (EOFError, KeyboardInterrupt):
        names = []
    if not names:
        raise TaskPoolError("Cancelled. No project was initialized.")
    numbers = {str(i): name for i, name in enumerate(choices, 1)}
    return [numbers.get(n, n) for n in names]


def main() -> int:
    parser = argparse.ArgumentParser(description="Multi-Agent Collaborative Task Pool CLI")
    parser.add_argument(
        "--repo", default=None, help="Target repository path (auto-detected via git-common-dir)"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("whoami", help="Print the effective OS account for optional actor bindings")
    for group, commands in (("baseline", ("scan", "reconcile")), ("migrate", ("plan", "apply"))):
        operations = sub.add_parser(group).add_subparsers(dest="operation", required=True)
        for operation in commands:
            command = operations.add_parser(operation)
            if operation != "scan":
                command.add_argument("--actor", required=True)
            if operation in ("scan", "reconcile"):
                command.add_argument("--offset", type=int, default=0)
                command.add_argument("--limit", type=int)
            if operation in ("reconcile", "plan"):
                command.add_argument("--file", help="JSON array of observations or proposed tasks")
            if operation == "scan":
                command.add_argument("--scan-id", help="Page through a saved inventory")
                command.add_argument(
                    "--kind", choices=("criteria", "design", "code", "test", "history", "evidence", "other")
                )
            elif operation == "reconcile":
                command.add_argument("scan_id")
                command.add_argument("--previous")
            elif operation == "plan":
                command.add_argument("report")
            else:
                command.add_argument("plan_id")
                command.add_argument("--offset", type=int, default=0)
                command.add_argument("--limit", type=int, default=5)
                command.add_argument(
                    "--decision",
                    choices=("inspect", "review", "approve", "reject", "apply"),
                    default="apply",
                )
                command.add_argument("--notes")
                command.add_argument("--pm-confirmation")

    # init
    p_init = sub.add_parser("init", help="Bootstrap .lan-collab ledger, docs/queue briefs and seed task")
    p_init.add_argument("--project", required=True, help="Project name")
    p_init.add_argument(
        "--mode",
        choices=["greenfield", "brownfield", "docs_only", "code_brownfield", "auto"],
        default="greenfield",
    )
    p_init.add_argument("--actor")
    p_init.add_argument("--reviewer", help="Selected participant responsible for independent review")
    p_init.add_argument(
        "--exit-command",
        action="append",
        help="Project-wide integration test command, repeat for multiple checks",
    )
    p_init.add_argument(
        "--participants",
        nargs="+",
        metavar="TOOL",
        help="One or more tools, comma or space separated, or all. PM is included automatically.",
    )
    p_init.add_argument(
        "--force", action="store_true", help="Update explicit options only, preserving all existing tasks"
    )
    p_init.add_argument(
        "--config", help="UTF-8 JSON with participants or roles, verify_commands and/or skill_fallbacks"
    )

    # add
    p_add = sub.add_parser("add", help="Add a new task from JSON file")
    p_add.add_argument("--actor", required=True)
    p_add.add_argument("--file", required=True, help="Path to JSON file containing task definition")

    p_add_batch = sub.add_parser("add-batch", help="Add a batch of ready tasks from a JSON array")
    p_add_batch.add_argument("--actor", required=True)
    p_add_batch.add_argument("--file", required=True, help="Path to JSON array of task definitions")

    # status
    p_status = sub.add_parser("status", help="Show task pool summary & milestone readiness")
    p_status.add_argument(
        "--verify-project",
        action="store_true",
        help="Verify all milestones and run integration checks on the combined revision",
    )
    p_status.add_argument("--summary", action="store_true", help="Counts from global indexes only")
    p_status.add_argument("--human", action="store_true", help="User-facing stage progress in plain language")
    p_status.add_argument("--batch", action="store_true", help="List the next batch of claimable tasks")
    p_status.add_argument("--watch", action="store_true", help="Return continue, waiting or blocked for one actor; architect may get add_batch, unmerged review may get merge")
    p_status.add_argument("--offset", type=int, default=0, help="Overview page offset; default page size is 20")
    listing = sub.add_parser("list", help="Page through task metadata")
    listing.add_argument("--milestone")
    listing.add_argument("--pool", choices=["design", "dev", "qa"])
    listing.add_argument("--include-done", action="store_true")
    listing.add_argument("--offset", type=int, default=0)
    listing.add_argument("--limit", type=int, default=20)
    p_show = sub.add_parser("show", help="Read one task")
    p_show.add_argument("task_id")
    p_show.add_argument("--brief", action="store_true", help="Drop empty and internal fields")
    sub.add_parser("tree", help="Read a split tree").add_argument("task_id")

    p_status.add_argument("--limit", type=int, help="Overview page size, or --next recommendation count")
    p_status.add_argument("--milestone", default=None, help="Milestone ID (e.g., M1)")

    p_status.add_argument(
        "--next", action="store_true", help="Suggest eligible owners or reviewers without claiming"
    )
    p_status.add_argument("--actor", help="With --watch: wait state. Otherwise: recommend page for this actor")
    p_status.add_argument("--pool", choices=["design", "dev", "qa"], help="Filter status; without --watch this returns the recommend page")

    sub.add_parser(
        "team", help="Show the actual division of labor derived from the current config (read-only JSON)"
    )

    p_split = sub.add_parser("split", help="Split an owned design/dev task into two or more children")
    p_split.add_argument("task_id")
    p_split.add_argument("--actor", required=True)
    p_split.add_argument("--file", required=True, help="JSON array of child task definitions")

    # claim
    p_claim = sub.add_parser("claim", help="Claim a pending task")
    p_claim.add_argument("task_id")
    p_claim.add_argument("--actor", required=True)

    p_claim_next = sub.add_parser("claim-next", help="Claim the next ready non-conflicting tasks")
    p_claim_next.add_argument("--actor", required=True)
    p_claim_next.add_argument("--pool", choices=["design", "dev", "qa"])
    p_claim_next.add_argument("--milestone")
    p_claim_next.add_argument("--limit", type=int, default=5)

    p_renew = sub.add_parser("renew", help="Renew the current owner's lease")
    p_renew.add_argument("task_id")
    p_renew.add_argument("--actor", required=True)

    p_approve = sub.add_parser("approve", help="Approve proposed DEV/QA tasks into pending")
    p_approve.add_argument("--actor", required=True)
    p_approve.add_argument("--notes", required=True)
    p_approve.add_argument("--task", action="append", dest="task_ids")

    # release
    p_rel = sub.add_parser("release", help="Release or force-reclaim an in_progress task")
    p_rel.add_argument("task_id")
    p_rel.add_argument("--actor", required=True)
    p_rel.add_argument("--reason", default="")

    # reclaim
    p_reclaim = sub.add_parser("reclaim", help="Force-reclaim all lease-expired tasks back to pending")
    p_reclaim.add_argument("--actor", required=True)

    # block / unblock
    p_blk = sub.add_parser("block", help="Mark an in_progress task as blocked")
    p_blk.add_argument("task_id")
    p_blk.add_argument("--actor", required=True)
    p_blk.add_argument("--reason", required=True)

    p_ublk = sub.add_parser("unblock", help="Unblock a blocked task")
    p_ublk.add_argument("task_id")
    p_ublk.add_argument("--actor", required=True)
    p_ublk.add_argument("--note", default="")

    # triage
    p_tri = sub.add_parser("triage", help="Update priority, dependencies, or defer status")
    p_tri.add_argument("task_id")
    p_tri.add_argument("--actor", required=True)
    p_tri.add_argument("--priority", default=None)
    p_tri.add_argument("--defer", choices=["true", "false"], default=None)
    p_tri.add_argument(
        "--files", nargs="+", help="Reserve project-relative files or directories for a pending task"
    )
    p_tri.add_argument("--depends-on", default=None, help="Comma-separated task IDs")

    # submit
    p_sub = sub.add_parser("submit", help="Submit task with 4-tier completeness gate")
    p_sub.add_argument("task_id")
    p_sub.add_argument("--actor", required=True)
    p_sub.add_argument("--evidence", required=True, help="Path to evidence JSON file")
    p_sub.add_argument("--worktree", default=None, help="Explicit path to task git worktree")

    # done
    p_done = sub.add_parser("done", help="Approve task, freeze design doc, archive & spawn QA")
    p_done.add_argument("task_id")
    p_done.add_argument("--actor", required=True)
    p_done.add_argument("--notes", required=True)

    # reject
    p_rej = sub.add_parser("reject", help="Reject task in review or reopen from archive")
    p_rej.add_argument("task_id")
    p_rej.add_argument("--actor", required=True)
    p_rej.add_argument("--reason", required=True)

    p_wait = sub.add_parser("wait", help="Register that this actor is waiting for ledger conditions")
    p_wait.add_argument("--actor", required=True)
    p_wait.add_argument("--for", dest="waiting_on", action="append", default=[], help="Task ID being waited on")
    p_wait.add_argument("--until", choices=["done", "settled", "merged", "claimable", "user"])
    p_wait.add_argument("--because", default="")
    p_wait.add_argument("--clear", action="store_true", help="Clear this actor's wait record after the user decides")

    for command in (p_split, p_rel, p_blk, p_sub, p_renew):
        command.add_argument("--lease-id", help="Lease ID returned by claim (required for repeat claims)")
    args = parser.parse_args()
    try:
        if args.cmd == "whoami":
            print(json.dumps({"account": current_account()}, ensure_ascii=False))
            return 0
        engine = TaskPoolEngine(repo_root=Path(args.repo) if args.repo else None)
        if args.cmd in ("baseline", "migrate"):
            options = {
                k: v
                for k, v in vars(args).items()
                if k not in {"cmd", "operation", "repo", "file"} and v is not None
            }
            if getattr(args, "file", None):
                options["items" if args.operation == "reconcile" else "proposed"] = json.loads(
                    Path(args.file).read_text("utf-8-sig")
                )
            res = engine.takeover(args.operation, options)
        elif args.cmd == "init":
            options = json.loads(Path(args.config).read_text("utf-8-sig")) if args.config else {}
            if not isinstance(options, dict) or set(options) - {
                "roles",
                "participants",
                "reviewer",
                "milestone_exit_commands",
                "verify_commands",
                "skill_fallbacks",
                "actor_accounts",
                "task_storage",
            }:
                raise TaskPoolError("Unknown initialization options.")
            if args.exit_command:
                options["milestone_exit_commands"] = args.exit_command
            if args.reviewer:
                options["reviewer"] = args.reviewer
            if args.participants is not None:
                options["participants"] = split_names(args.participants)
            res = engine.init_from_settings(
                args.project,
                mode=args.mode,
                actor=args.actor,
                force=args.force,
                prompt=select_tools if sys.stdin.isatty() else None,
                **options,
            )
        elif args.cmd == "add":
            payload = json.loads(Path(args.file).read_text(encoding="utf-8-sig"))
            res = engine.add_task(args.actor, payload)
        elif args.cmd == "add-batch":
            payload = json.loads(Path(args.file).read_text(encoding="utf-8-sig"))
            res = engine.add_batch(args.actor, payload)
        elif args.cmd == "status":
            if args.human:
                res = engine.human_status()
                print(res["text"])
                return 0
            if args.watch:
                res = engine.watch(args.actor)
            elif args.batch:
                res = engine.batch_next(
                    actor=args.actor,
                    pool=args.pool,
                    milestone_id=args.milestone,
                    limit=5 if args.limit is None else args.limit,
                )
            else:
                res = engine.get_status(
                    summary=args.summary,
                    limit=args.limit,
                    offset=args.offset,
                    milestone_id=args.milestone,
                    verify_project=args.verify_project,
                    recommend=args.next or bool(args.actor or args.pool),
                    actor=args.actor,
                    pool=args.pool,
                )
        elif args.cmd == "list":
            res = engine.list_tasks(args.milestone, args.pool, args.include_done, args.offset, args.limit)
        elif args.cmd == "show":
            res = engine.show_task(args.task_id, brief=args.brief)
        elif args.cmd == "tree":
            res = engine.task_tree(args.task_id)
        elif args.cmd == "team":
            res = engine.team()
        elif args.cmd == "split":
            children = json.loads(Path(args.file).read_text(encoding="utf-8-sig"))
            res = engine.split_task(args.task_id, args.actor, children, lease_id=args.lease_id)
        elif args.cmd == "claim":
            res = engine.claim_task(args.task_id, args.actor)
        elif args.cmd == "claim-next":
            res = engine.claim_next(
                args.actor, pool=args.pool, milestone_id=args.milestone, limit=args.limit
            )
        elif args.cmd == "renew":
            res = engine.renew_task(args.task_id, args.actor, lease_id=args.lease_id)
        elif args.cmd == "approve":
            res = engine.approve_plan(args.actor, notes=args.notes, task_ids=args.task_ids)
        elif args.cmd == "release":
            res = engine.release_task(args.task_id, args.actor, reason=args.reason, lease_id=args.lease_id)
        elif args.cmd == "reclaim":
            res = engine.reclaim_expired_leases(args.actor)
        elif args.cmd == "block":
            res = engine.block_task(args.task_id, args.actor, reason=args.reason, lease_id=args.lease_id)
        elif args.cmd == "unblock":
            res = engine.unblock_task(args.task_id, args.actor, note=args.note)
        elif args.cmd == "triage":
            defer_val = None if args.defer is None else (args.defer == "true")
            deps = (
                None
                if args.depends_on is None
                else [d.strip() for d in args.depends_on.split(",") if d.strip()]
            )
            res = engine.triage_task(
                args.task_id,
                args.actor,
                priority=args.priority,
                defer=defer_val,
                depends_on=deps,
                files=args.files,
            )
        elif args.cmd == "submit":
            res = engine.submit_task(
                args.task_id, args.actor, args.evidence, worktree_dir=args.worktree, lease_id=args.lease_id
            )
        elif args.cmd == "done":
            res = engine.done_task(args.task_id, args.actor, notes=args.notes)
        elif args.cmd == "reject":
            res = engine.reject_task(args.task_id, args.actor, reason=args.reason)
        elif args.cmd == "wait":
            if args.clear:
                res = engine.clear_wait(args.actor)
            else:
                res = engine.wait_for(
                    args.actor, waiting_on=args.waiting_on, until=args.until, because=args.because
                )
        else:
            raise TaskPoolError(f"Unsupported command: {args.cmd}")

        print(json.dumps(res, ensure_ascii=False, separators=(",", ":")))
        if "project_check" in res and res["project_check"]["verdict"] != "READY_TO_CLOSE":
            return 1
        return 2 if res.get("status") == "needs_participants" else 0
    except (TaskPoolError, OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False, separators=(",", ":")), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
