"""Shared fakes for RT-004 phase-zero unit tests.

Provides a fake ``task_pool.py`` CLI (a real Python script executed by
``runtime.ledger.LedgerClient`` through ``subprocess``) whose behaviour is
driven by a JSON config file written next to the script:

- ``delay_sec``: seconds to sleep before responding (timeout tests)
- ``fail_commands``: subcommands that answer with a CLI error (stderr JSON
  ``{"error": ...}`` + non-zero exit code)
- ``fail_actors``: ``status --actor <X> --watch`` calls that fail
- ``fail``: ``{"error_text": ..., "exit_code": ...}`` payload for failures
- ``empty_output_commands``: subcommands that exit 0 with no output
- ``raw_stdout_commands``: subcommand -> plain (non-JSON) stdout text
- ``responses``: canned payloads keyed by ``team`` / ``status_human`` /
  ``status_summary`` / ``status_next`` / ``watch`` (actor-keyed) / ``list`` /
  ``show`` (task_id-keyed); ``list_pages`` maps ``--offset`` strings to page
  payloads for paging tests

Every invocation is appended to ``invocations.jsonl`` next to the script so
tests can assert exact argv (e.g. ``--repo`` placement, mandatory
``--watch``, and that PM is never watched).
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.ledger import LedgerClient  # noqa: E402


FAKE_TASK_POOL_SOURCE = r'''"""Fake task_pool.py for LanCollab runtime tests (see tests/runtime/helpers.py)."""
import json
import os
import sys
import time


def _here():
    return os.path.dirname(os.path.abspath(__file__))


def _load_config():
    path = os.path.join(_here(), "fake_pool_config.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _record(argv):
    path = os.path.join(_here(), "invocations.jsonl")
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"argv": [str(a) for a in argv]}, ensure_ascii=False) + "\n")


def _fail(config):
    fail = config.get("fail", {}) or {}
    error_text = str(fail.get("error_text") or "fake pool error")
    sys.stderr.write(json.dumps({"error": error_text}, ensure_ascii=False) + "\n")
    sys.stderr.flush()
    sys.exit(int(fail.get("exit_code", 1) or 1))


def _emit(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    config = _load_config()
    _record(sys.argv[1:])

    delay = float(config.get("delay_sec", 0) or 0)
    if delay > 0:
        time.sleep(delay)

    rest = []
    index = 0
    args = sys.argv[1:]
    while index < len(args):
        arg = args[index]
        if arg == "--repo" and index + 1 < len(args):
            index += 2
            continue
        rest.append(arg)
        index += 1

    command = rest[0] if rest else ""
    responses = config.get("responses", {}) or {}

    if command in (config.get("fail_commands") or []):
        _fail(config)
    if command in (config.get("empty_output_commands") or []):
        sys.exit(0)
    raw_map = config.get("raw_stdout_commands", {}) or {}
    if command in raw_map:
        sys.stdout.write(str(raw_map[command]) + "\n")
        sys.stdout.flush()
        sys.exit(0)

    if command == "team":
        _emit(responses.get("team", {"participants": [], "roles": {}, "pools": {}, "merge_owner": [], "project": ""}))
    elif command == "status":
        if "--human" in rest:
            sys.stdout.write(str(responses.get("status_human", "阶段：空闲\n")) + "\n")
            sys.stdout.flush()
            return
        if "--summary" in rest:
            _emit(responses.get("status_summary", {"open_count": 0, "done_count": 0, "open_by_status": {}}))
        elif "--next" in rest:
            _emit(responses.get("status_next", {"next": [], "skipped": [], "next_count": 0, "skipped_count": 0}))
        elif "--actor" in rest and "--watch" in rest:
            actor_index = rest.index("--actor")
            actor = rest[actor_index + 1] if actor_index + 1 < len(rest) else ""
            if actor in (config.get("fail_actors") or []):
                _fail(config)
            watch_map = responses.get("watch", {}) or {}
            _emit(watch_map.get(actor, {"action": "continue", "ready": [], "ready_count": 0}))
        else:
            _emit({"action": "continue", "ready": [], "ready_count": 0})
    elif command == "list":
        pages = config.get("list_pages")
        if isinstance(pages, dict):
            if "--offset" in rest:
                offset_index = rest.index("--offset")
                offset = rest[offset_index + 1] if offset_index + 1 < len(rest) else "0"
            else:
                offset = "0"
            _emit(pages.get(offset, {"tasks": [], "next_offset": None}))
        else:
            _emit(responses.get("list", {"tasks": [], "next_offset": None}))
    elif command == "show":
        task_id = rest[1] if len(rest) > 1 else ""
        show_map = responses.get("show", {}) or {}
        _emit(show_map.get(task_id, {"id": task_id}))
    else:
        sys.stderr.write(json.dumps({"error": "unknown command: " + command}, ensure_ascii=False) + "\n")
        sys.stderr.flush()
        sys.exit(2)


if __name__ == "__main__":
    main()
'''


def default_config() -> dict:
    """Baseline fake-CLI config with a benign two-member team."""
    return {
        "delay_sec": 0,
        "fail_commands": [],
        "fail_actors": [],
        "fail": {"error_text": "fake pool error", "exit_code": 1},
        "empty_output_commands": [],
        "raw_stdout_commands": {},
        "responses": {
            "team": {
                "participants": ["Cursor", "CodeBuddy"],
                "roles": {"Cursor": "dev", "CodeBuddy": "dev"},
                "pools": {},
                "merge_owner": ["PM"],
                "project": "Demo",
            },
            "status_human": "阶段：空闲",
            "status_summary": {"open_count": 0, "done_count": 0, "open_by_status": {}},
            "status_next": {"next": [], "skipped": [], "next_count": 0, "skipped_count": 0},
            "watch": {},
            "list": {"tasks": [], "next_offset": None},
            "show": {},
        },
    }


def write_fake_task_pool(directory, config=None) -> Path:
    """Write the fake task_pool.py + its config into ``directory``.

    Returns the script path (suitable for ``LedgerClient``'s
    ``task_pool_path``).
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "task_pool.py"
    script.write_text(FAKE_TASK_POOL_SOURCE, encoding="utf-8")
    cfg = default_config() if config is None else config
    (directory / "fake_pool_config.json").write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return script


def set_response(directory, key: str, payload) -> None:
    """Merge ``payload`` into the fake CLI config's responses map."""
    path = Path(directory) / "fake_pool_config.json"
    cfg = json.loads(path.read_text(encoding="utf-8"))
    cfg.setdefault("responses", {})[key] = payload
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def set_config_value(directory, key: str, value) -> None:
    """Set a top-level fake CLI config value (e.g. fail_commands)."""
    path = Path(directory) / "fake_pool_config.json"
    cfg = json.loads(path.read_text(encoding="utf-8"))
    cfg[key] = value
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def load_invocations(directory) -> list:
    """Return every recorded argv list (in call order)."""
    path = Path(directory) / "invocations.jsonl"
    if not path.is_file():
        return []
    rows = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def invocation_args(directory) -> list:
    """Return [[argv...], ...] for every recorded CLI invocation."""
    return [row.get("argv", []) for row in load_invocations(directory)]


def make_ledger_client(repo_path, script_dir, *, timeout_sec=15.0, env=None) -> LedgerClient:
    """LedgerClient wired to the fake CLI in ``script_dir``."""
    script = Path(script_dir) / "task_pool.py"
    return LedgerClient(str(repo_path), sys.executable, script, timeout_sec=timeout_sec, env=env)


# -- payload builders --------------------------------------------------------

def team_payload(participants, *, roles=None, pools=None, merge_owner=None, project="") -> dict:
    return {
        "participants": list(participants),
        "roles": dict(roles or {}),
        "pools": dict(pools or {}),
        "merge_owner": list(merge_owner or []),
        "project": project,
    }


def ready_item(action: str, task_id: str = "") -> dict:
    return {"action": action, "task_id": task_id}


def watch_payload(ready_items, *, ready_count=None, action="continue", wait=None,
                  allowed=None, reason="", text="") -> dict:
    """Build a ``status --actor X --watch`` response payload."""
    ready_items = list(ready_items or [])
    return {
        "action": action,
        "ready": ready_items,
        "ready_count": len(ready_items) if ready_count is None else ready_count,
        "wait": wait,
        "allowed": list(allowed or []),
        "reason": reason,
        "text": text,
    }


def next_payload(next_items, skipped_items=None, *, next_count=None,
                 skipped_count=None, snapshot_changed=False) -> dict:
    """Build a ``status --next`` response payload."""
    next_items = list(next_items or [])
    skipped_items = list(skipped_items or [])
    return {
        "next": next_items,
        "skipped": skipped_items,
        "next_count": len(next_items) if next_count is None else next_count,
        "skipped_count": len(skipped_items) if skipped_count is None else skipped_count,
        "snapshot_changed": bool(snapshot_changed),
    }
