"""Local, content-addressed inventory and criterion-level reconciliation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections import Counter
from pathlib import Path

from task_checks import TaskPoolError, content, git, strings
from task_storage import file_lock

STATES = {"VERIFIED", "PARTIAL", "UNVERIFIED", "MISSING", "CONFLICT", "UNKNOWN", "OBSOLETE"}
SKIP = {
    ".git",
    ".codegraph",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "dist",
    "build",
    "target",
    "coverage",
    ".next",
    ".idea",
    ".cache",
}
CODE = {
    ".py",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".java",
    ".cs",
    ".go",
    ".rs",
    ".c",
    ".cc",
    ".cpp",
    ".h",
    ".hpp",
    ".vue",
    ".svelte",
    ".kt",
    ".scala",
    ".swift",
    ".rb",
    ".php",
    ".dart",
    ".sql",
    ".html",
    ".css",
    ".sh",
    ".ps1",
    ".lua",
    ".m",
    ".ex",
    ".r",
    ".zig",
}


def fingerprint(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def report_id(prefix, value):
    return prefix + "-" + fingerprint(value)[:24]


def report_path(root, identifier, prefix):
    if not isinstance(identifier, str) or not re.fullmatch(prefix + "-[a-f0-9]{24}", identifier):
        raise TaskPoolError(f"Expected {prefix} report ID.")
    path = root / identifier
    if path.resolve() != path:
        raise TaskPoolError(f"Linked report directory: {path}")
    return path


def excerpt(value, size=160):
    return value if len(value) <= size else value[:size] + "…"


def counts(rows):
    history, current = Counter(), Counter()
    for row in rows:
        (current if row["current"] else history)[row["status"]] += 1
    return {"counts": dict(history), "current_counts": dict(current)}


def page(rows, offset, limit):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 50:
        raise TaskPoolError("Use offset >= 0 and limit 1..50.")
    items = []
    used = 0
    for row in rows[offset : offset + limit]:
        if isinstance(row, str):
            item = excerpt(row, 256)
        else:
            item = {
                key: excerpt(value) if isinstance(value, str) else value
                for key, value in row.items()
                if key not in {"evidence", "targets"}
            }
            for key in ("evidence", "targets"):
                if key in row:
                    item[key] = [excerpt(s) for s in row[key][:3]]
            if item != row:
                item["truncated"] = True
        size = len(json.dumps(item, ensure_ascii=False))
        if items and used + size > 3000:
            break
        items.append(item)
        used += size
    end = offset + len(items)
    return {"items": items, "total": len(rows), "next_offset": end if end < len(rows) else None}


def classify(path):
    name = path.name.lower()
    ext = path.suffix.lower()
    if "evidence" in path.parts or ext in {".log", ".xml", ".trx"}:
        return "evidence"
    if any(
        part.lower() in {"tests", "test", "spec", "__tests__", "e2e"} for part in path.parts[:-1]
    ) or re.search(r"(^test_|[._-](test|spec)[.]|test[.](java|kt)$)", name):
        return "test"
    if ext in CODE:
        return "code"
    if name.startswith(("tasks.", "done.", "backlog", "issues")) or "tasks" in path.parts or "task" in name:
        return "history"
    if ext in {".md", ".rst", ".txt", ".adoc", ".mdx"}:
        return "design"
    return "other"


def criterion(source, legacy_id, text, milestone="M1", current=None):
    if not all(content(x) for x in (source, legacy_id, text, milestone)):
        raise TaskPoolError("Expected source, legacy_id, criterion and milestone strings.")
    return {
        "id": report_id("C", [current or source, legacy_id, text]),
        "source": source,
        "legacy_id": legacy_id,
        "criterion": text,
        "milestone_id": milestone,
        "current": current,
    }


def extract(path, name):
    """Checklist marks and historical status labels do not establish acceptance."""
    rows = []
    if path.suffix.lower() not in {".md", ".txt", ".json"} or path.stat().st_size > 4_000_000:
        return rows
    try:
        text = path.read_text("utf-8-sig")
        if path.suffix.lower() != ".json":
            section = name
            occurrences = Counter()
            for line in text.splitlines():
                if heading := re.match(r"^#{1,6}\s+(.+)", line):
                    section = f"{name}#{heading[1].strip()}"
                match = re.match(r"^\s*[-*+]\s+\[[ xX]\]\s+(.+)", line)
                if match and match[1].strip():
                    check = match[1].strip()
                    occurrences[section, check] += 1
                    row = criterion(name, section, check)
                    occurrence = occurrences[section, check]
                    if occurrence > 1:
                        row["id"] = report_id("C", [row["id"], occurrence])
                    rows.append(row)
            return rows
        data = json.loads(text)
    except (ValueError, RecursionError):
        return rows
    if isinstance(data, dict):
        data = data.get("tasks", [data])
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict) or not strings(item.get("acceptance_criteria")):
                continue
            tid = str(item.get("id") or name)
            for check in item["acceptance_criteria"]:
                rows.append(criterion(name, tid, check, str(item.get("milestone_id") or "M1")))
    return rows


def inventory(root):
    """Include uncommitted files. Do not run repository commands or follow links."""
    files = {}

    def fail(error):
        raise error

    for base, dirs, names in os.walk(root, onerror=fail):
        parent = Path(base)

        def regular(name, parent=parent):
            path = parent / name
            info = path.lstat()
            return not (
                stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            )

        dirs[:] = sorted(
            name
            for name in dirs
            if name.lower() not in SKIP
            and regular(name)
            and (parent / name).relative_to(root).as_posix()
            not in {
                "docs/tasks/baseline",
                "docs/tasks/migrations",
                ".lan-collab/baseline",
                ".lan-collab/migrations",
                ".lan-collab/state",
                ".lan-collab/archive",
            }
        )
        for name in sorted(names):
            path = parent / name
            rel = path.relative_to(root)
            key = rel.as_posix()
            if (
                name.lower().startswith((".env", ".git-"))
                or name.lower() in {".git", ".npmrc", ".pypirc", "credentials.json", "secrets.json"}
                or path.suffix.lower() in {".pem", ".key", ".pfx", ".pyc", ".tmp"}
                or key
                in {
                    "docs/tasks/tasks.lock",
                    "docs/tasks/tasks.transaction.json",
                    ".lan-collab/state/tasks.lock",
                    ".lan-collab/state/tasks.transaction.json",
                }
                or not regular(name)
                or not path.is_file()
            ):
                continue
            h = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(256 * 1024), b""):
                    h.update(chunk)
            files[key] = {"kind": classify(rel), "sha256": h.hexdigest()}
    head = None
    if (root / ".git").exists():
        try:
            head = git(root, "rev-parse", "--verify", "HEAD")
        except TaskPoolError:
            if (
                git(root, "rev-parse", "--is-inside-work-tree") != "true"
                or git(root, "branch", "--show-current") == ""
            ):
                raise
    return {"head": head, "files": files}


class BaselineMixin:
    @property
    def baseline_root(self):
        return self.pool_root / "baseline"

    def _snapshot(self):
        if self.journal.exists():
            raise TaskPoolError("Pending task transaction. Run status for recovery before scanning.")
        data = inventory(self.repo_root)
        return report_id("BASE", data), data

    def _load_report(self, identifier, prefix):
        folder = report_path(self.baseline_root, identifier, prefix)
        record = self._read_json(folder / "index.json")
        if report_id(prefix, record) != identifier:
            raise TaskPoolError("Baseline report changed. Scan again.")
        return record

    def baseline_scan(self, kind=None, offset=0, limit=10, scan_id=None):
        with file_lock(self.lock_path):
            if scan_id is None:
                sid, snapshot = self._snapshot()
            else:
                sid, snapshot = scan_id, self._load_report(scan_id, "BASE")
            base = report_path(self.baseline_root, sid, "BASE")
            files = snapshot["files"]
            managed = (
                self.config_path.exists() and self._read_json(self.config_path).get("schema_version") == 4
            )
            cached = (base / "index.json").exists() and (base / "criteria.json").exists()
            if scan_id and not cached:
                raise TaskPoolError("Incomplete saved scan.")
            if cached:
                self._load_report(sid, "BASE")
                rows = self._read_json(base / "criteria.json")
                if self._read_json(base / "criteria.digest.json") != fingerprint(rows):
                    raise TaskPoolError("Changed baseline criteria. Recreate the scan.")
            else:
                rows = {}
                for name, meta in files.items():
                    if managed and name.startswith(("docs/tasks/", "docs/queue/", ".lan-collab/")):
                        continue
                    if meta["kind"] in {"design", "history", "other"}:
                        for row in extract(self.repo_root / name, name):
                            rows[row["id"]] = row
                if managed:
                    _, tasks, done = self._load_state()
                    cache = {}
                    for task in tasks + [self._archived(tid, meta, cache) for tid, meta in done.items()]:
                        for check in task["acceptance_criteria"]:
                            row = criterion(
                                self.config_path.relative_to(self.repo_root).as_posix(),
                                task["id"],
                                check,
                                task["milestone_id"],
                                task["id"],
                            )
                            rows[row["id"]] = row
                rows = list(rows.values())
                self._write_json(base / "criteria.json", rows)
                self._write_json(base / "criteria.digest.json", fingerprint(rows))
                self._write_json(base / "index.json", snapshot)
            counts = Counter(x["kind"] for x in files.values())
            mode = (
                "existing_pool"
                if managed
                else "brownfield"
                if counts["code"] or counts["history"] or counts["test"] or rows
                else "greenfield"
            )
            result = {
                "scan_id": sid,
                "mode": mode,
                "counts": dict(counts),
                "criteria": len(rows),
                "cached": cached,
                "report": base.relative_to(self.repo_root).as_posix(),
                "next": "baseline reconcile" if managed or mode == "brownfield" else "init",
            }
            if kind:
                if kind != "criteria" and kind not in {
                    "design",
                    "history",
                    "test",
                    "code",
                    "evidence",
                    "other",
                }:
                    raise TaskPoolError("Unknown inventory kind.")
                selected = (
                    rows if kind == "criteria" else [n for n, m in files.items() if m["kind"] == kind]
                )
                result.update(page(selected, offset, limit))
            return result

    def _require_snapshot(self, sid):
        record = self._load_report(sid, "BASE")
        if self._snapshot()[0] != sid:
            raise TaskPoolError("Stale baseline. Scan and reconcile again.")
        return record["files"]

    def baseline_reconcile(self, scan_id, actor, items=None, previous=None, offset=0, limit=None):
        """Agent supplies semantic judgments. Bind each assessment to its source and evidence."""
        if not content(actor) or (items is not None and not isinstance(items, list)):
            raise TaskPoolError("Expected actor and an array of observations.")
        with file_lock(self.lock_path):
            files = self._require_snapshot(scan_id)
            if self.config_path.exists():
                cfg = self._read_json(self.config_path)
                if cfg.get("schema_version") == 4:
                    self._authorize(cfg, actor, "status")
            base = self.baseline_root / scan_id
            original = self._read_json(base / "criteria.json")
            if self._read_json(base / "criteria.digest.json") != fingerprint(original):
                raise TaskPoolError("Changed baseline criteria.")
            rows = {r["id"]: dict(r, status="UNKNOWN") for r in original}
            if previous:
                prior = self._load_report(previous, "REC")
                if prior["scan_id"] != scan_id or prior["actor"] != actor:
                    raise TaskPoolError("Prior report must have the same scan and author.")
                rows.update({r["id"]: r for r in prior["items"]})
            seen = set()
            for item in items or []:
                if (
                    not isinstance(item, dict)
                    or not content(item.get("reason"))
                    or item.get("status") not in tuple(STATES)
                ):
                    raise TaskPoolError("Each observation needs a valid status and reason.")
                cid = item.get("id")
                if cid is None:
                    row = criterion(
                        item.get("source"),
                        item.get("legacy_id"),
                        item.get("criterion"),
                        item.get("milestone_id", "M1"),
                    )
                    if row["source"] not in files:
                        raise TaskPoolError("Criterion source is missing from scan.")
                    cid = row["id"]
                elif not content(cid) or cid not in rows:
                    raise TaskPoolError(f"Unknown criterion: {cid}")
                else:
                    row = rows[cid]
                if cid in seen:
                    raise TaskPoolError(f"Duplicate assessment: {cid}")
                seen.add(cid)
                evidence = item.get("evidence", [])
                if (evidence != [] and not strings(evidence)) or any(n not in files for n in evidence):
                    raise TaskPoolError("Evidence must use scanned repository paths.")
                state = item["status"]
                if state in {"PARTIAL", "UNVERIFIED", "CONFLICT", "VERIFIED"} and not evidence:
                    raise TaskPoolError(f"{state} requires evidence.")
                if state == "VERIFIED" and not any(
                    files[n]["kind"] == "evidence" and (self.repo_root / n).stat().st_size for n in evidence
                ):
                    raise TaskPoolError(
                        "VERIFIED needs a nonempty verification artifact, not just code or a test."
                    )
                rows[cid] = dict(row, status=state, reason=item["reason"], evidence=evidence)
            record = {"scan_id": scan_id, "actor": actor, "items": list(rows.values())}
            rid = report_id("REC", record)
            dest = report_path(self.baseline_root, rid, "REC")
            if not (dest / "index.json").exists():
                self._write_json(dest / "index.json", record)
            else:
                self._load_report(rid, "REC")
            result = {
                "report_id": rid,
                **counts(rows.values()),
                "report": dest.relative_to(self.repo_root).as_posix(),
                "next": "migrate plan",
            }
            if limit is not None:
                result.update(page(record["items"], offset, limit))
            return result
