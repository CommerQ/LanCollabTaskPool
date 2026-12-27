"""LanCollab Runtime — sidecar desktop operator for the LanCollab task pool.

Physically isolated from ``scripts/task_pool.py``: the runtime only reads the
ledger through the read-only CLI protocol (design.md section 4) and never
invokes pool write commands. See ``docs/monitor/design.md`` (v3.20) for the
locked product rules this package implements.
"""

__all__ = [
    "snapshot",
    "store",
    "ledger",
    "identity",
    "windows",
    "observe",
    "observe_tools",
    "analyst",
    "inject",
    "scheduler",
    "app",
]
