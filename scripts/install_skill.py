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

if __package__:
    from .agent_detection import (
        AGENTS,
        SHARED_CLIENTS,
        client_roots,
        discover,
        selection,
    )
else:
    from agent_detection import (
        AGENTS,
        SHARED_CLIENTS,
        client_roots,
        discover,
        selection,
    )

ROOT = Path(__file__).resolve().parents[1]
SKILL = "lan-collab-task-pool"
MARKER = ".lan-collab-install.json"
TARGETS = ("shared", *AGENTS)
FILES = [
    "scripts/install_skill.py",
    "scripts/agent_detection.py",
    "install.ps1",
    "tests/test_install_skill.py",
    "tests/test_cli_examples.py",
    "tests/test_task_pool_core.py",
    "tests/test_phase_model.py",
    "tests/test_two_loops.py",
    "tests/test_layout.py",
    "tests/test_wait_loop.py",
    "tests/test_output_projection.py",
    "SKILL.md",
    "README.md",
    "scripts/task_pool.py",
    "scripts/task_pool_core.py",
    "scripts/task_storage.py",
    "scripts/task_baseline.py",
    "scripts/task_migration.py",
    "references/takeover.md",
    "references/setup.md",
    "references/execution.md",
    "references/commands.md",
    "tests/test_takeover.py",
    "scripts/task_partitions.py",
    "scripts/task_queries.py",
    "tests/test_partitions.py",
    "scripts/task_setup.py",
    "scripts/task_planning.py",
    "scripts/task_status.py",
    "scripts/task_checks.py",
    "scripts/mcp_server.py",
    "docs/design/design.md",
    "references/brownfield-migration-guide.md",
    "references/role-extension-guide.md",
    "references/worktree-bootstrap-guide.md",
    "templates/AGENTS-SNIPPET.md",
    "templates/RULES.md",
    "templates/TASK-00-WBS.md",
    "templates/tasks.json",
    "templates/tasks.index.json",
    "templates/tasks.done.index.json",
    "templates/specs/TASK-SPEC.template.md",
    "templates/milestones/M1-milestone.template.md",
    "templates/milestones/M0-brownfield-audit.template.md",
    "templates/milestones/M0-docs-audit.template.md",
    "templates/dev-task.example.json",
    "templates/split.example.json",
    "templates/design-task.example.json",
    "templates/init.example.json",
    "templates/evidence.template.json",
    "templates/evidence.design.example.json",
]


def locations(home, env=None):
    roots = client_roots(home, env or {})
    return {key: root / "skills" / SKILL for key, root in roots.items()}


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
    if (
        not isinstance(record, dict)
        or record.get("id") != SKILL
        or not isinstance(record.get("files"), dict)
    ):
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
    hidden = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", *args],
        cwd=root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf8",
        errors="replace",
        timeout=240,
        check=False,
        **hidden,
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
            summary = json.loads(run(repo, cli, "status", "--summary"))
            seed_data = json.loads(run(repo, cli, "show", seed))
            if summary["open_count"] != 1 or not (repo / seed_data["task_doc"]).is_file():
                raise RuntimeError("Missing seed task or task document")
            suggestion = json.loads(run(repo, cli, "status", "--next"))["next"][0]
            if suggestion["task_id"] != seed or suggestion["actor"] != "CodeBuddy":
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
                tree = json.loads(run(repo, cli, "tree", seed))
                page = json.loads(run(repo, cli, "list", "--milestone", "M0"))
                if len(tree["nodes"]) != 3 or page["total"] != 3:
                    raise RuntimeError("Unexpected split tree or milestone listing")
                result = json.loads(run(repo, cli, "status", "--next", "--actor", "Cursor"))
                if [t["task_id"] for t in result["next"]] != ["DES-A", "DES-B"]:
                    raise RuntimeError("Unexpected split or recommendation result")


def deploy(action, destinations, root=ROOT, *, split_shared=False, dry_run=False):
    """Stage and verify every copy before publishing. Preserve old versions outside skills/."""
    expected = None if action == "uninstall" else manifest(root)
    plan = []
    retiring = destinations.get("shared") if split_shared else None
    if split_shared and (
        action != "install" or retiring is None or not set(destinations).intersection(SHARED_CLIENTS)
    ):
        raise ValueError("Splitting shared requires individual install targets")
    for name, path in destinations.items():
        old = installed(path)
        if path == retiring and old is None:
            raise ValueError("Shared installation disappeared")
        desired = None if path == retiring else expected
        legacy = path.with_name("LanCollabTaskPool")
        if action != "uninstall" and os.path.lexists(legacy):
            raise ValueError(f"Existing legacy skill, reconcile first: {legacy}")
        if dry_run:
            change = (
                "保留"
                if old == desired
                else ("移至备份" if desired is None else ("更新" if old else "安装"))
            )
            print(f"{change} {name}  {path}")
            continue
        if action == "check":
            if old != expected:
                raise ValueError(f"Missing or outdated: {path}")
            smoke(path)
            print(f"OK {name}: {len(old)} files, both modes passed, {path}")
        elif old != desired:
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
            if expected is not None and path != retiring:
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
            if expected is not None and path != retiring:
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
        print(f"{'retired' if path == retiring else action}: {path}")


def show_clients(paths, detected):
    def state(path):
        if not os.path.lexists(path):
            return "未安装技能"
        try:
            installed(path)
        except (ValueError, OSError):
            return "冲突或本地修改"
        return "已有受管副本"

    print(f"检测到 {len(detected)} 个客户端。未检测到的也可按编号手动选择。")
    shared = paths["shared"]
    shared_exists = os.path.lexists(shared)
    if shared_exists:
        print(f"共享目录  {state(shared)}  {shared}  （Codex、Cursor、OpenCode）")
    for i, (key, label) in enumerate(AGENTS.items(), 1):
        path = paths[key]
        hint = "仅有目录，未确认安装" if path.parent.parent.is_dir() else "未检测到"
        status = state(path)
        if key in SHARED_CLIENTS and shared_exists:
            status = "共享与独立副本并存" if os.path.lexists(path) else "使用上方共享目录"
        print(f"  {i}. {label}  {detected.get(key, hint)}\n     {status}  独立目录 {path.parent}")


def choose(detected):
    while True:
        answer = input("选择编号或名称（如 1,3，all 选择检测到的客户端，回车取消）> ")
        try:
            return selection(answer, detected)
        except ValueError as exc:
            print(exc)


def resolve_targets(action, targets, folders, paths, split_shared=False):
    if set(targets) - {"all", *TARGETS}:
        raise ValueError("Invalid target. Use --skills-dir for a custom directory.")
    if "all" in targets and len(targets) > 1:
        raise ValueError("Use all or individual client names")
    if "all" in targets and action == "install":
        targets = list(AGENTS)
    if "all" in targets or (not targets and not folders):
        if action == "install":
            raise ValueError("Choose at least one client")
        targets = [key for key, path in paths.items() if (path / MARKER).is_file()]
        if not targets:
            raise ValueError("No managed installations found. For a custom path pass --skills-dir.")
    selected = {key: paths[key] for key in targets}
    for i, folder in enumerate(folders):
        parent = folder.expanduser().resolve()
        if parent.name.casefold() == SKILL or (parent / "SKILL.md").is_file():
            raise ValueError("Pass the parent skills directory, not a single skill.")
        dest = parent / SKILL
        key = next((k for k, path in paths.items() if path == dest), f"custom-{i + 1}")
        selected[key] = dest

    shared = paths["shared"]
    members = set(selected).intersection(SHARED_CLIENTS)
    existing = {k for k in SHARED_CLIENTS if os.path.lexists(paths[k])}
    if split_shared:
        if action != "install" or not members or "shared" in selected or not os.path.lexists(shared):
            raise ValueError("拆分需要已有共享副本，并明确选择 Codex、Cursor 或 OpenCode。")
        selected["shared"] = shared
    elif action != "uninstall" and "shared" in selected and (members or existing):
        raise ValueError("共享与独立目录重复，请先处理重复副本。")
    elif "shared" not in selected and members and os.path.lexists(shared):
        if (members == set(SHARED_CLIENTS) or action == "check") and not existing:
            for key in members:
                del selected[key]
            selected["shared"] = shared
        elif action != "uninstall" or not members.issubset(existing):
            raise ValueError(
                "已有共享副本。请指定 shared 操作全部三端，或用 install --split-shared 显式拆分。"
            )
    for key, path in selected.items():
        for other, preset in paths.items():
            if key != other and path.parent.resolve() == preset.parent.resolve():
                raise ValueError(f"{key} and {other} resolve to the same skills directory")
        if action == "update" and not os.path.lexists(path):
            raise ValueError(f"Missing installation, use install: {path}")
    return selected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("detect", "install", "check", "update", "uninstall"), type=str.lower
    )
    parser.add_argument("targets", nargs="*", type=str.lower, help=", ".join((*TARGETS, "all")))
    parser.add_argument(
        "--skills-dir", action="append", type=Path, default=[], help="Custom skills directory (repeatable)"
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview an install without writing files")
    parser.add_argument(
        "--split-shared",
        action="store_true",
        help="Back up and retire shared after installing selected clients",
    )
    args = parser.parse_args()
    if sys.version_info < (3, 9):  # noqa: UP036 - check the host interpreter at entry
        raise RuntimeError("Python 3.9+ required")
    paths = locations(Path.home(), os.environ)
    if args.action != "install" and (args.dry_run or args.split_shared):
        parser.error("--dry-run and --split-shared require install")
    interactive = args.action == "install" and not args.targets and not args.skills_dir
    if args.action == "detect" and (args.targets or args.skills_dir):
        parser.error("detect lists all clients and takes no targets")
    if args.action == "detect" or interactive:
        detected = discover()
        show_clients(paths, detected)
        if args.action == "detect":
            return
        if not sys.stdin or not sys.stdin.isatty():
            parser.error("非交互安装请明确指定客户端名称或 --skills-dir。")
        args.targets = choose(detected)
        if not args.targets:
            print("已取消。")
            return
        members = set(args.targets).intersection(SHARED_CLIENTS)
        if members and len(members) < len(SHARED_CLIENTS) and os.path.lexists(paths["shared"]):
            args.split_shared = True
    selected = resolve_targets(args.action, args.targets, args.skills_dir, paths, args.split_shared)
    if args.action == "install":
        if args.split_shared:
            print("将备份并移走共享副本，未选客户端将无法再通过该目录使用技能。")
        elif "shared" in selected:
            print("共享目录同时影响 Codex、Cursor、OpenCode。")
        deploy("install", selected, split_shared=args.split_shared, dry_run=True)
        if args.dry_run:
            return
        if interactive:
            word = "split" if args.split_shared else "y"
            if input(f"输入 {word} 确认以上操作，回车取消 > ").strip().lower() != word:
                print("已取消。")
                return
    if args.action in {"install", "update"}:
        if not shutil.which("git"):
            raise RuntimeError("Git is required for the workflow tests")
        manifest(ROOT)
        print("Running acceptance tests before installation...", flush=True)
        run(ROOT, "-m", "unittest", "discover", "-s", "tests")
    deploy(args.action, selected, split_shared=args.split_shared)


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        sys.exit("已取消。")
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        sys.exit(f"Error: {exc}")
