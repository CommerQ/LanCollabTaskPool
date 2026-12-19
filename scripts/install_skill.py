"""Local per-user installer. Use install.ps1 on Windows. Never edits agent settings."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = "lan-collab-task-pool"
MARKER = ".lan-collab-install.json"
TARGETS = ("shared", "workbuddy", "codebuddy")
FILES = [
    "scripts/install_skill.py",
    "install.ps1",
    "tests/test_install_skill.py",
    "tests/test_cli_examples.py",
    "tests/test_task_pool_core.py",
    "SKILL.md",
    "README.md",
    "scripts/task_pool.py",
    "scripts/task_pool_core.py",
    "scripts/task_storage.py",
    "scripts/task_setup.py",
    "scripts/task_planning.py",
    "scripts/task_status.py",
    "scripts/task_checks.py",
    "scripts/mcp_server.py",
    "docs/design/design.md",
    "references/brownfield-migration-guide.md",
    "references/role-extension-guide.md",
    "references/worktree-bootstrap-guide.md",
    "templates/AGENTS.md",
    "templates/AGENTS-SNIPPET.md",
    "templates/RULES.md",
    "templates/TASK-00-WBS.md",
    "templates/tasks.json",
    "templates/tasks.open.json",
    "templates/tasks.done.index.json",
    "templates/specs/TASK-SPEC.template.md",
    "templates/milestones/M1-milestone.template.md",
    "templates/milestones/M0-brownfield-audit.template.md",
    "templates/dev-task.example.json",
    "templates/split.example.json",
    "templates/design-task.example.json",
    "templates/init.example.json",
    "templates/evidence.template.json",
    "templates/evidence.design.example.json",
]


def locations(home):
    return {
        key: root / "skills" / SKILL
        for key, root in {
            "shared": home / ".agents",
            "workbuddy": home / ".workbuddy",
            "codebuddy": home / ".codebuddy",
        }.items()
    }


def is_link(path):
    return path.is_symlink() or bool(
        getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def manifest(root):
    results = {}
    for rel in FILES:
        path = root / rel
        if not path.is_file() or is_link(path):
            raise ValueError(f"Missing or linked package file: {path}")
        data = path.read_bytes()
        text = data.decode("utf-8")
        if not text.strip():
            raise ValueError(f"Empty file: {rel}")
        if path.suffix == ".json":
            json.loads(text)
        if path.suffix == ".py":
            compile(text, str(path), "exec")
        if path.suffix == ".md":
            for ref in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", text):
                if "://" not in ref and not (path.parent / ref).is_file():
                    raise ValueError(f"Broken reference: {rel} -> {ref}")
        results[rel] = hashlib.sha256(data).hexdigest()
    header = (root / "SKILL.md").read_text("utf8").split("---", 2)
    if (
        len(header) != 3
        or header[0]
        or f"name: {SKILL}" not in header[1].splitlines()
        or not re.search(r"^description: \S", header[1], re.MULTILINE)
    ):
        raise ValueError("Invalid skill name or description")
    return results


def installed(path):
    if not os.path.lexists(path):
        return None
    if is_link(path) or not path.is_dir() or not (path / MARKER).is_file():
        raise ValueError(f"Refusing to replace unmanaged directory: {path}")
    record = json.loads((path / MARKER).read_text("utf8"))
    if record.get("id") != SKILL or not isinstance(record.get("files"), dict):
        raise ValueError(f"Invalid installation marker: {path}")
    actual = {}
    for item in path.rglob("*"):
        rel = item.relative_to(path)
        if is_link(item):
            raise ValueError(f"Unexpected link: {item}")
        if (
            item.is_file()
            and rel.as_posix() != MARKER
            and not ("__pycache__" in rel.parts and item.suffix == ".pyc")
        ):
            actual[rel.as_posix()] = hashlib.sha256(item.read_bytes()).hexdigest()
    if actual != record["files"]:
        changed = sorted(
            rel for rel in set(actual) | set(record["files"]) if actual.get(rel) != record["files"].get(rel)
        )
        raise ValueError(f"Local edits or missing files in {path}: {changed}. Nothing overwritten.")
    return actual


def run(root, *args):
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", *args],
        cwd=root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf8",
        errors="replace",
        timeout=240,
        check=False,
    )
    if result.returncode:
        raise RuntimeError((result.stdout + result.stderr)[-2400:])
    return result.stdout


def smoke(root):
    cli = str(root / "scripts/task_pool.py")
    with tempfile.TemporaryDirectory(prefix="lan-collab-smoke-") as d:
        for mode, seed in (("greenfield", "DES-001"), ("brownfield", "DES-AUDIT-001")):
            repo = Path(d) / mode
            repo.mkdir()
            info = json.loads(
                run(
                    repo,
                    cli,
                    "init",
                    "--project",
                    "Smoke",
                    "--mode",
                    mode,
                    "--participants",
                    "CodeBuddy" if mode == "brownfield" else "all",
                )
            )
            if info["seed_task"] != seed or Path(info["repo_root"]) != repo.resolve():
                raise RuntimeError("Unexpected project root or seed")
            if mode == "brownfield" and (
                info["participants"] != ["CodeBuddy"] or info["role_members"]["reviewer"] != ["PM"]
            ):
                raise RuntimeError("Unexpected solo approval policy")
            suggestion = json.loads(run(repo, cli, "status", "--next"))["next"][0]
            if (
                suggestion["task_id"] != seed
                or suggestion["actor"] != "CodeBuddy"
                or "Codex" in suggestion["candidates"]
            ):
                raise RuntimeError("Unexpected design routing")
            result = json.loads(run(repo, cli, "claim", seed, "--actor", "CodeBuddy"))
            if result["status"] != "in_progress" or json.loads(run(repo, cli, "status"))["open_count"] != 1:
                raise RuntimeError("Unexpected task status")
            if mode == "greenfield":
                payload = repo / "children.json"
                payload.write_text(
                    json.dumps(
                        [
                            {"id": f"DES-{n}", "target_doc": f"{n}.md", "acceptance_criteria": ["ok"]}
                            for n in ("A", "B")
                        ]
                    ),
                    encoding="utf8",
                )
                run(
                    repo,
                    cli,
                    "split",
                    seed,
                    "--actor",
                    "CodeBuddy",
                    "--lease-id",
                    result["lease_id"],
                    "--file",
                    str(payload),
                )
                result = json.loads(run(repo, cli, "status", "--next", "--actor", "Cursor"))
                if [t["task_id"] for t in result["next"]] != ["DES-A", "DES-B"]:
                    raise RuntimeError("Unexpected split or recommendation result")


def deploy(action, destinations, root=ROOT):
    """Stage and verify every copy before publishing. Preserve old versions outside skills/."""
    expected = None if action == "uninstall" else manifest(root)
    plan = []
    for name, path in destinations.items():
        old = installed(path)
        legacy = path.with_name("LanCollabTaskPool")
        if action != "uninstall" and os.path.lexists(legacy):
            raise ValueError(f"Existing legacy skill, reconcile first: {legacy}")
        if action == "check":
            if old != expected:
                raise ValueError(f"Missing or outdated: {path}")
            smoke(path)
            print(f"OK {name}: {len(old)} files, both modes passed, {path}")
        elif old != expected:
            plan.append((name, path, old))
        else:
            print(f"Unchanged {name}: {path}")
    if not plan:
        return
    txn = uuid.uuid4().hex
    staged = []
    moved = []
    published = []
    try:
        for name, path, old in plan:
            path.parent.mkdir(parents=True, exist_ok=True)
            area = (
                path.parent.parent
                / ".lan-collab-backups"
                / (txn if name in TARGETS else f"{txn}-{len(staged)}")
            )
            area.mkdir(parents=True, exist_ok=False)
            stage = area / "stage"
            backup = area / "previous"
            staged.append((path, old, stage, backup))
            if expected is not None:
                for rel in FILES:
                    (stage / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(root / rel, stage / rel)
                if manifest(stage) != expected:
                    raise ValueError("Source changed during staging")
                (stage / MARKER).write_text(
                    json.dumps({"id": SKILL, "files": expected}, indent=2), encoding="utf8"
                )
                smoke(stage)
        for path, old, stage, backup in staged:
            if installed(path) != old:
                raise ValueError(f"Installation changed concurrently: {path}")
            if old is not None:
                path.rename(backup)
                moved.append((backup, path))
            if expected is not None:
                stage.rename(path)
                published.append((path, stage))
                if installed(path) != expected:
                    raise ValueError(f"Verification failed: {path}")
                smoke(path)
    except BaseException:
        for path, stage in reversed(published):
            path.rename(stage)
        for backup, path in reversed(moved):
            backup.rename(path)
        raise
    for path, old, stage, backup in staged:
        if old is None:
            backup.parent.rmdir()
        else:
            print(f"Backup: {backup}")
        print(f"{action}: {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "check", "update", "uninstall"), type=str.lower)
    parser.add_argument("targets", nargs="*", type=str.lower)
    parser.add_argument(
        "--skills-dir",
        action="append",
        type=Path,
        default=[],
        help="Agent skills parent directory (repeatable)",
    )
    args = parser.parse_args()
    if sys.version_info < (3, 9):  # noqa: UP036 - check the host interpreter at entry
        raise RuntimeError("Python 3.9+ required")
    home = Path.home()
    if not args.targets and not args.skills_dir:
        args.targets = [
            key
            for key, path in locations(home).items()
            if (path.parent.is_dir() if args.action == "install" else (path / MARKER).is_file())
        ]
        if not args.targets:
            parser.error(
                "Specify --skills-dir PATH or a named target. No existing managed destination found."
            )
    if set(args.targets) - {"all", *TARGETS}:
        parser.error("Invalid target. Use --skills-dir for a custom directory.")
    paths = {k: v for k, v in locations(home).items() if "all" in args.targets or k in args.targets}
    for i, folder in enumerate(args.skills_dir):
        parent = folder.expanduser().resolve()
        if parent.name.casefold() == SKILL or (parent / "SKILL.md").is_file():
            parser.error("Pass the parent skills directory, not a single skill.")
        target = parent / SKILL
        if target not in paths.values():
            paths[f"custom-{i + 1}"] = target
    if args.action in {"install", "update"}:
        if not shutil.which("git"):
            raise RuntimeError("Git is required for the workflow tests")
        manifest(ROOT)
        print("Running acceptance tests before installation...", flush=True)
        run(ROOT, "-m", "unittest", "discover", "-s", "tests")
    deploy(args.action, paths)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        sys.exit(f"Error: {exc}")
