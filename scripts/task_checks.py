"""Git snapshots, evidence validation and verification commands for the task pool."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import signal
import subprocess
import tempfile
from pathlib import Path


class TaskPoolError(Exception):
    """The requested operation violates the task pool contract."""


class TaskPoolReclaimRequired(TaskPoolError):
    """Recorded dependency versions or design hashes went stale: release and claim again."""


def hidden_console_kwargs():
    """Keep Git, shells and helper tools from opening a Windows console window."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def git(root, *args):
    try:
        result = subprocess.run(
            ["git", *args],
            check=False,
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
            encoding="utf-8",
            errors="replace",
            **hidden_console_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TaskPoolError(f"Git failed in {root}: {exc}") from exc
    if result.returncode:
        raise TaskPoolError(
            f"git {' '.join(args)} failed: {result.stderr.strip() or 'revision not merged or missing'}"
        )
    return result.stdout.rstrip("\n")


def verify_command(root, cmd, timeout):
    """Bound subprocess lifetime and retained output, including shell children."""
    if not isinstance(timeout, (int, float)) or not 0 < timeout <= 86400:
        raise TaskPoolError("verify_timeout_seconds must be in (0, 86400].")
    with tempfile.TemporaryFile() as log:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        with subprocess.Popen(
            cmd,
            cwd=root,
            shell=True,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
            env=env,
            **hidden_console_kwargs(),
        ) as process:
            try:
                code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        check=False,
                        **hidden_console_kwargs(),
                    )
                else:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                process.kill()
                raise TaskPoolError(f"Verification timed out after {timeout}s: {cmd}") from exc
        log.seek(max(0, log.tell() - 1600))
        return code, log.read().decode("utf-8", "replace")[-600:]


def local_path(root, name):
    if (
        not isinstance(name, str)
        or not name.strip()
        or Path(name).is_absolute()
        or ".." in Path(name).parts
    ):
        raise TaskPoolError(f"Expected a relative project path: {name!r}")
    path = (root / name).resolve()
    if not path.is_relative_to(root) or path == root:
        raise TaskPoolError(f"Outside project: {name}")
    return path


def digest(path):
    if not path.is_file() or not path.stat().st_size:
        raise TaskPoolError(f"Missing or empty file: {path}")
    with path.open("rb") as stream:
        h = hashlib.sha256()
        for chunk in iter(lambda: stream.read(65536), b""):
            h.update(chunk)
        return h.hexdigest()


def design_path(root, task):
    rel = task.get("target_doc") or task.get("milestone_doc")
    path = local_path(root, rel)
    if path.suffix.lower() != ".md":
        raise TaskPoolError("Design requires a Markdown target_doc or milestone_doc.")
    return path


def content(value):
    return isinstance(value, str) and bool(value.strip())


def strings(values):
    return isinstance(values, list) and bool(values) and all(content(v) for v in values)


def validate_evidence(root, task, ref, skills, policy):
    path = local_path(root, ref)
    files = {ref: digest(path)}
    try:
        ev = json.loads(path.read_text("utf-8-sig"))
    except (ValueError, OSError) as exc:
        raise TaskPoolError(f"Invalid evidence {ref}: {exc}") from exc
    if not isinstance(ev, dict) or ev.get("task_id") != task["id"] or ev.get("actor") != task["owner"]:
        raise TaskPoolError("Evidence task_id or actor mismatch.")
    checks = ev.get("criteria_checks")
    expected = task["acceptance_criteria"]
    if not isinstance(checks, list) or len(checks) != len(expected):
        raise TaskPoolError("criteria_checks count must match acceptance_criteria.")

    def record(name):
        file = local_path(root, name)
        files[name] = digest(file)
        return file

    for criterion, check in zip(expected, checks):
        if (
            not isinstance(check, dict)
            or check.get("criterion") != criterion
            or check.get("status") != "passed"
            or not content(check.get("proof"))
        ):
            raise TaskPoolError(f"Invalid criterion, status or proof: {criterion}")
        proof = check["proof"].split("::")[0].split("#")[0]
        if re.fullmatch(r"[^\r\n]+[.][a-zA-Z0-9]{1,10}", proof) and "://" not in proof:
            record(proof)
    artifacts = ev.get("skill_artifacts")
    if artifacts in (None, {}):
        artifacts = {}
    elif not isinstance(artifacts, dict):
        raise TaskPoolError("skill_artifacts must be an object.")
    required = skills.get("required_evidence_keys") or []
    missing = [key for key in required if not content(artifacts.get(key) if isinstance(artifacts.get(key), str) else "")]
    if missing:
        raise TaskPoolError(f"skill_artifacts missing required_evidence_keys: {missing}")
    for key, value in artifacts.items():
        if key.endswith(("_path", "_log", "_report")) and content(value):
            record(value)
    if task["pool"] == "design":
        target = design_path(root, task)
        doc_path = artifacts.get("doc_path")
        proofs = [check.get("proof", "").split("::")[0].split("#")[0] for check in checks]
        if content(doc_path):
            if record(doc_path) != target:
                raise TaskPoolError("doc_path must identify the assigned design document.")
        elif not any(
            content(proof) and local_path(root, proof) == target
            for proof in proofs
            if re.fullmatch(r"[^\r\n]+[.][a-zA-Z0-9]{1,10}", proof) and "://" not in proof
        ):
            raise TaskPoolError("Design evidence must point at the assigned design document.")
    if ev.get("verify_command") is not None and not content(str(ev.get("verify_command"))):
        raise TaskPoolError("verify_command must be nonempty when provided.")
    if ev.get("result_summary") is not None and not content(str(ev.get("result_summary"))):
        raise TaskPoolError("result_summary must be nonempty when provided.")
    runs = ev.get("skill_runs")
    if runs in (None, []):
        return files
    required = [
        (stage, name) for stage in ("plan", "analyze", "implement", "verify") for name in skills[stage]
    ]
    if not isinstance(runs, list):
        raise TaskPoolError("skill_runs must be a list when provided.")
    if required and len(runs) != len(required):
        raise TaskPoolError(f"Expected ordered skill_runs: {required}")
    expected = required or [(item.get("stage"), item.get("skill")) for item in runs if isinstance(item, dict)]
    for item, (stage, name) in zip(runs, expected):
        if (
            not isinstance(item, dict)
            or item.get("stage") != stage
            or item.get("skill") != name
            or not content(item.get("proof"))
        ):
            raise TaskPoolError(f"Expected skill_runs entry with proof for {stage}/{name}")
        if item.get("fallback"):
            allowed = policy.get("skill_fallbacks", {}).get(name)
            if allowed and item["fallback"] != allowed:
                raise TaskPoolError(f"Unapproved or unexplained fallback for {name}")
            if not content(item.get("reason")):
                raise TaskPoolError(f"Unapproved or unexplained fallback for {name}")
    return files


def worktree_root(repo, invocation, explicit, task, cfg):
    prefix = cfg["workspace_policy"]["worktree_prefix"]
    if explicit:
        root = Path(explicit).resolve()
    elif not invocation.is_relative_to(repo) or any(
        (p / ".git").is_file() for p in [invocation, *invocation.parents] if p != repo
    ):
        root = Path(git(invocation, "rev-parse", "--show-toplevel")).resolve()
    else:
        root = (repo / f"{prefix}{task.get('worktree_slot', task['id'])}").resolve()
    if root == repo or not root.is_dir() or not (root / ".git").is_file():
        raise TaskPoolError(f"Expected a separate linked worktree: {root}")
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if (
        common.resolve() != (repo / ".git").resolve()
        or git(root, "branch", "--show-current") != task["worktree_branch"]
    ):
        raise TaskPoolError("Wrong repository or worktree branch.")
    return root


# Token comparison is a noise filter, not a proof of behavioral equivalence.
_STRINGS = r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|\x60(?:\\.|[^\x60\\])*\x60'
_C_COMMENTS = r"//[^\n]*|/\*[\s\S]*?\*/"
_MARKUP = r"<!--[\s\S]*?-->"
_SQL_COMMENTS = r"--[^\n]*|/\*[\s\S]*?\*/"


def source_signature(path, text):
    suffix = Path(path).suffix.lower()
    if suffix in (".py", ".pyi"):
        try:
            tree = ast.parse(text.lstrip("\ufeff"))
        except (SyntaxError, ValueError, RecursionError):
            # Unsupported grammar or a previously invalid source file.
            pass
        else:
            return ast.dump(tree, include_attributes=False)
    if suffix in (".py", ".pyi", ".rb", ".r", ".ps1", ".sh", ".ex", ".exs", ".jl"):
        comments = r"\#[^\n]*"
    elif suffix in (".html", ".xml", ".xaml"):
        comments = _MARKUP
    elif suffix in (".vue", ".svelte"):
        comments = _MARKUP + "|" + _C_COMMENTS
    elif suffix in (".sql", ".lua"):
        comments = _SQL_COMMENTS
    elif suffix == ".css":
        comments = r"/\*[\s\S]*?\*/"
    else:
        comments = _C_COMMENTS
    # Preserve quoted whitespace, token boundaries and adjacent compound operators.
    pattern = rf"(?:{_STRINGS})|(?P<comment>{comments})|\w+|===|!==|==|!=|=>|>=|<=|\+\+|--|&&|\|\||\S"
    return tuple(m.group() for m in re.finditer(pattern, text) if m.lastgroup != "comment")


def substantive_change(root, base, head, files):
    diff = git(
        root, "--literal-pathspecs", "diff", "--no-renames", "--name-status", "-z", base, head, "--", *files
    )
    items = iter(diff.rstrip("\0").split("\0"))
    for kind, name in zip(items, items):
        before = "" if kind == "A" else git(root, "show", f"{base}:{name}")
        after = "" if kind == "D" else git(root, "show", f"{head}:{name}")
        if source_signature(name, before) != source_signature(name, after):
            return True
    return False


RUNTIME_NOISE = {
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".coverage",
    "htmlcov",
}


def worktree_dirty(root, extra_excludes=()):
    status = git(root, "status", "--porcelain", "--untracked-files=all", *extra_excludes)
    dirty = []
    for line in status.splitlines():
        path = line[3:].strip().strip('"').replace("\\", "/")
        parts = Path(path).parts
        if any(part in RUNTIME_NOISE or part.endswith((".pyc", ".pyo")) for part in parts):
            continue
        dirty.append(line)
    return dirty


def git_snapshot(root, task, gate, files):
    head = git(root, "rev-parse", "HEAD")
    base = git(root, "merge-base", task["base_commit"], head)
    if base != task["base_commit"]:
        raise TaskPoolError("Task worktree must include the claimed mainline revision.")
    changed = git(root, "diff", "--no-renames", "--name-only", "-z", base, "--").strip("\0").split("\0")
    process = (".lan-collab/", "docs/queue/", "docs/plan.md", "docs/tasks/")
    evidence = (".lan-collab/evidence/", "docs/tasks/evidence/")
    if any(
        (f.startswith(process) or f in process)
        and not f.startswith(evidence)
        for f in changed
        if f
    ):
        raise TaskPoolError("Branch must not modify SSOT task state files or design documents.")
    diff = git(
        root,
        "diff",
        "--no-ext-diff",
        "--no-renames",
        "-U0",
        base,
        "--",
        ":(exclude).lan-collab/evidence/**",
        ":(exclude)docs/tasks/evidence/**",
    )
    for line in diff.splitlines():
        if line.startswith("+") and not line.startswith("+++ "):
            for marker in gate["forbidden_diff_patterns"]:
                if marker in line:
                    raise TaskPoolError(f"Forbidden incomplete marker '{marker}': {line[:120]}")
    if task["pool"] == "dev":
        extensions = gate.get(
            "source_extensions",
            [
                ".py",
                ".pyi",
                ".js",
                ".jsx",
                ".ts",
                ".tsx",
                ".mjs",
                ".cjs",
                ".vue",
                ".svelte",
                ".css",
                ".scss",
                ".less",
                ".html",
                ".go",
                ".java",
                ".kt",
                ".kts",
                ".scala",
                ".sql",
                ".rs",
                ".c",
                ".cc",
                ".cpp",
                ".h",
                ".hpp",
                ".cs",
                ".fs",
                ".php",
                ".rb",
                ".swift",
                ".m",
                ".dart",
                ".lua",
                ".sh",
                ".ps1",
                ".ex",
                ".exs",
                ".r",
                ".jl",
                ".xml",
                ".xaml",
                ".proto",
                ".sol",
                ".zig",
            ],
        )
        evidence_path = Path(next(iter(files))).as_posix()
        code = [
            f
            for f in changed
            if f != evidence_path and not f.startswith("docs/") and Path(f).suffix.lower() in extensions
        ]
        if not code:
            raise TaskPoolError("Dev task has no non-doc source code changes.")
        if not substantive_change(root, base, head, code):
            raise TaskPoolError("No substantive source changes.")
    if worktree_dirty(root):
        raise TaskPoolError("Commit all changes and evidence before submit; worktree must be clean.")
    paths = [local_path(root, name).relative_to(root).as_posix() for name in files]
    git(root, "--literal-pathspecs", "ls-files", "--error-unmatch", "--", *paths)
    return head


def check_merged(repo, task):
    if git(repo, "branch", "--show-current") != task["base_branch"]:
        raise TaskPoolError(f"Switch primary checkout to {task['base_branch']}.")
    git(repo, "merge-base", "--is-ancestor", task["submitted_commit"], "HEAD")
    if task.get("changed_paths"):
        try:
            git(
                repo,
                "--literal-pathspecs",
                "diff",
                "--quiet",
                task["submitted_commit"],
                "HEAD",
                "--",
                *task["changed_paths"],
            )
            git(repo, "--literal-pathspecs", "diff", "--quiet", "HEAD", "--", *task["changed_paths"])
        except TaskPoolError as exc:
            raise TaskPoolError(
                "Merged files differ from the reviewed revision. Recheck the integration."
            ) from exc
