#!/usr/bin/env python3
"""
Stateless local stdio MCP Server for LanCollabTaskPool.
Delegates all operations directly to TaskPoolEngine (SSOT JSON + file lock).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

try:
    from mcp.server import MCPServer
except ImportError:
    try:
        from mcp.server.fastmcp import FastMCP as MCPServer
    except ImportError as exc:
        raise SystemExit(f"Install a compatible MCP SDK (mcp>=1.30,<3): {exc}") from exc
from task_pool_core import TaskPoolEngine

mcp = MCPServer("LanCollabTaskPool")


def _engine(repo_path: str | None = None) -> TaskPoolEngine:
    return TaskPoolEngine(repo_root=Path(repo_path) if repo_path else None)


@mcp.tool()
def task_takeover(
    operation: str, options: dict[str, Any] | None = None, repo_path: str | None = None
) -> dict[str, Any]:
    """scan(kind?, offset?, limit?, scan_id?), reconcile(scan_id,actor,items?,previous?), plan(report,actor,proposed?), apply(plan_id,actor,decision?,notes?,pm_confirmation?). Read takeover guide first. Explicit human PM confirmation required."""
    return _engine(repo_path).takeover(operation, options or {})


@mcp.tool()
def task_init(
    project_name: str,
    mode: str = "greenfield",
    actor: str | None = None,
    repo_path: str | None = None,
    roles: dict[str, list[str]] | None = None,
    verify_commands: dict[str, list[str]] | None = None,
    skill_fallbacks: dict[str, str] | None = None,
    force: bool = False,
    participants: list[str] | None = None,
    reviewer: str | None = None,
    milestone_exit_commands: list[str] | None = None,
    actor_accounts: dict[str, str] | None = None,
    task_storage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Choose actual tool names, optionally a reviewer and project-wide milestone_exit_commands. PM is automatic. If needs_participants is returned, ask the user and retry with participants. Only the human PM approves a solo tool's work."""
    return _engine(repo_path).init_from_settings(
        participants=participants,
        reviewer=reviewer,
        milestone_exit_commands=milestone_exit_commands,
        actor_accounts=actor_accounts,
        task_storage=task_storage,
        project_name=project_name,
        mode=mode,
        actor=actor,
        roles=roles,
        verify_commands=verify_commands,
        skill_fallbacks=skill_fallbacks,
        force=force,
    )


@mcp.tool()
def task_add(
    actor: str,
    task_payload: dict[str, Any],
    repo_path: str | None = None,
) -> dict[str, Any]:
    """Add a ready task into design/dev/qa. Architects may enqueue design, development and QA work."""
    return _engine(repo_path).add_task(actor=actor, task_payload=task_payload)


@mcp.tool()
def task_add_batch(
    actor: str,
    tasks: list[dict[str, Any]],
    repo_path: str | None = None,
) -> dict[str, Any]:
    """Add a batch of ready tasks. Review does not gate enqueue."""
    return _engine(repo_path).add_batch(actor=actor, tasks=tasks)


@mcp.tool()
def task_status(
    milestone_id: str | None = None,
    repo_path: str | None = None,
    recommend: bool = False,
    actor: str | None = None,
    pool: str | None = None,
    verify_project: bool = False,
    summary: bool = False,
    human: bool = False,
    batch: bool = False,
    watch: bool = False,
    limit: int | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    """Use summary alone for counts. human=true returns stage progress with capped file samples. batch=true lists claimable work. watch=true needs actor and returns continue, waiting or blocked. Architect watch may include add_batch even when claimable work exists. Review may appear as merge until the submitted commit is on the integration branch. actor or pool without watch returns the recommend page. Overview pages 20 rows; recommend defaults to 5."""
    engine = _engine(repo_path)
    if human:
        return engine.human_status()
    if watch:
        return engine.watch(actor)
    if batch:
        return engine.batch_next(actor=actor, pool=pool, milestone_id=milestone_id, limit=5 if limit is None else limit)
    return engine.get_status(
        milestone_id=milestone_id,
        verify_project=verify_project,
        summary=summary,
        limit=limit,
        offset=offset,
        recommend=recommend or bool(actor or pool),
        actor=actor,
        pool=pool,
    )


@mcp.tool()
def task_list(
    milestone_id: str | None = None,
    pool: str | None = None,
    include_done: bool = False,
    offset: int = 0,
    limit: int = 20,
    repo_path: str | None = None,
) -> dict[str, Any]:
    """Page through task metadata in one milestone or pool. Active only by default. Default page size is 20."""
    return _engine(repo_path).list_tasks(milestone_id, pool, include_done, offset, limit)


@mcp.tool()
def task_show(task_id: str, brief: bool = False, repo_path: str | None = None) -> dict[str, Any]:
    """Load a single open or archived task and its task_doc path. brief=true drops empty and internal fields."""
    return _engine(repo_path).show_task(task_id, brief=brief)


@mcp.tool()
def task_tree(task_id: str, repo_path: str | None = None) -> dict[str, Any]:
    """Return a split tree in preorder with depth, including archived children."""
    return _engine(repo_path).task_tree(task_id)


@mcp.tool()
def task_team(repo_path: str | None = None) -> dict[str, Any]:
    """Get the project's actual division of labor as JSON: participants, role members and pools, per-pool members and approvers, routing hints, merge owner and milestone exit commands. Derived from the current config, never hardcoded."""
    return _engine(repo_path).team()


@mcp.tool()
def task_split(
    task_id: str,
    actor: str,
    children: list[dict[str, Any]],
    repo_path: str | None = None,
    lease_id: str | None = None,
) -> dict[str, Any]:
    """Split an owned design/dev task. Supply at least two child definitions."""
    return _engine(repo_path).split_task(task_id, actor, children, lease_id=lease_id)


@mcp.tool()
def task_renew(
    task_id: str,
    actor: str,
    repo_path: str | None = None,
    lease_id: str | None = None,
) -> dict[str, Any]:
    """Renew the current owner's in-progress lease."""
    return _engine(repo_path).renew_task(task_id, actor, lease_id=lease_id)


@mcp.tool()
def task_approve(
    actor: str,
    notes: str,
    task_ids: list[str] | None = None,
    repo_path: str | None = None,
) -> dict[str, Any]:
    """Approve proposed DEV/QA tasks so they become pending."""
    return _engine(repo_path).approve_plan(actor, notes=notes, task_ids=task_ids)


@mcp.tool()
def task_claim(
    task_id: str,
    actor: str,
    repo_path: str | None = None,
) -> dict[str, Any]:
    """Claim a pending task, validate dependencies, and return worktree & skill instructions."""
    return _engine(repo_path).claim_task(task_id=task_id, actor=actor)


@mcp.tool()
def task_claim_next(
    actor: str,
    repo_path: str | None = None,
    pool: str | None = None,
    milestone_id: str | None = None,
    limit: int | None = 5,
) -> dict[str, Any]:
    """Claim the next ready, non-conflicting tasks for this actor."""
    return _engine(repo_path).claim_next(actor, pool=pool, milestone_id=milestone_id, limit=limit)


@mcp.tool()
def task_release(
    task_id: str,
    actor: str,
    reason: str = "",
    repo_path: str | None = None,
    lease_id: str | None = None,
) -> dict[str, Any]:
    """Voluntarily release or force-reclaim an expired in_progress task back to pending."""
    return _engine(repo_path).release_task(task_id=task_id, actor=actor, reason=reason, lease_id=lease_id)


@mcp.tool()
def task_reclaim_expired(
    actor: str,
    repo_path: str | None = None,
) -> dict[str, Any]:
    """Force-reclaim all lease-expired in_progress tasks back to pending (reviewer only)."""
    return _engine(repo_path).reclaim_expired_leases(actor=actor)


@mcp.tool()
def task_block(
    task_id: str,
    actor: str,
    reason: str,
    repo_path: str | None = None,
    lease_id: str | None = None,
) -> dict[str, Any]:
    """Mark an in_progress task as blocked with an explicit reason."""
    return _engine(repo_path).block_task(task_id=task_id, actor=actor, reason=reason, lease_id=lease_id)


@mcp.tool()
def task_unblock(
    task_id: str,
    actor: str,
    note: str = "",
    repo_path: str | None = None,
) -> dict[str, Any]:
    """Unblock a blocked task back to in_progress."""
    return _engine(repo_path).unblock_task(task_id=task_id, actor=actor, note=note)


@mcp.tool()
def task_triage(
    task_id: str,
    actor: str,
    priority: str | None = None,
    defer: bool | None = None,
    depends_on: list[str] | None = None,
    repo_path: str | None = None,
    files: list[str] | None = None,
) -> dict[str, Any]:
    """Revise priority, deferral, reserved files or dependencies of a pending/deferred task."""
    return _engine(repo_path).triage_task(task_id, actor, priority, defer, depends_on, files)


@mcp.tool()
def task_submit(
    task_id: str,
    actor: str,
    evidence_path: str,
    worktree_dir: str | None = None,
    repo_path: str | None = None,
    lease_id: str | None = None,
) -> dict[str, Any]:
    """Submit an in_progress task for review after passing L1+L2 completeness gates."""
    return _engine(repo_path).submit_task(
        task_id=task_id,
        actor=actor,
        evidence_path=evidence_path,
        worktree_dir=worktree_dir,
        lease_id=lease_id,
    )


@mcp.tool()
def task_done(
    task_id: str,
    actor: str,
    notes: str,
    repo_path: str | None = None,
) -> dict[str, Any]:
    """Approve an in_review task, auto-freeze design doc, archive to cold JSON, and spawn QA."""
    return _engine(repo_path).done_task(task_id=task_id, actor=actor, notes=notes)


@mcp.tool()
def task_wait(
    actor: str,
    waiting_on: list[str] | None = None,
    until: str | None = None,
    because: str = "",
    clear: bool = False,
    repo_path: str | None = None,
) -> dict[str, Any]:
    """Register that this actor is waiting for ledger conditions. until is done, settled, merged, claimable or user. clear=true removes this actor's wait after the user decides."""
    engine = _engine(repo_path)
    if clear:
        return engine.clear_wait(actor)
    return engine.wait_for(actor, waiting_on=waiting_on, until=until, because=because)


@mcp.tool()
def task_reject(
    task_id: str,
    actor: str,
    reason: str,
    repo_path: str | None = None,
) -> dict[str, Any]:
    """Reject an in_review task back to in_progress or reopen a completed task from archive."""
    return _engine(repo_path).reject_task(task_id=task_id, actor=actor, reason=reason)


if __name__ == "__main__":
    mcp.run(transport="stdio")
