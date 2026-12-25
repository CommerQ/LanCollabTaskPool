"""Default tool receipts stay small enough for agent context."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from task_pool_core import TaskPoolEngine, TaskPoolError


def git_init(repo, files=None):
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for name, text in (files or {"README.md": "# demo\n"}).items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "init"],
        check=True,
    )


def design(task_id, target=None):
    return {
        "id": task_id,
        "pool": "design",
        "target_doc": target or f"docs/architecture/{task_id}.md",
        "acceptance_criteria": [task_id],
        "implementation": f"Write {task_id}.",
    }


class OutputProjectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "app"
        git_init(self.repo, {"README.md": "# demo\n", "app.py": "x=1\n"})
        self.engine = TaskPoolEngine(self.repo)
        self.engine.init_project("Demo", participants=["Cursor", "OpenCode", "CodeBuddy"], reviewer="OpenCode")

    def fill_design(self, count):
        for index in range(2, count + 1):
            self.engine.add_task("Cursor", design(f"DES-{index:03d}"))

    def test_default_status_pages_coordination_and_omits_team_matrix(self):
        self.fill_design(25)
        status = self.engine.get_status()
        self.assertNotIn("role_members", status)
        self.assertNotIn("milestone_exit_commands", status)
        self.assertEqual(status["open_count"], 25)
        self.assertEqual(len(status["coordination"]), 20)
        self.assertEqual(status["coordination_total"], 25)
        self.assertEqual(status["coordination_offset"], 0)
        self.assertEqual(status["coordination_next_offset"], 20)
        row = status["coordination"][0]
        self.assertEqual(
            set(row) <= {"id", "title", "pool", "status", "owner", "priority", "depends_on", "waiting_for", "blocked_reason", "reserved_paths"},
            True,
        )
        self.assertNotIn("reserved_paths", row)
        page = self.engine.get_status(limit=20, offset=20)
        self.assertEqual(len(page["coordination"]), 5)
        self.assertIsNone(page["coordination_next_offset"])

    def test_status_shows_reserved_paths_only_on_overlap(self):
        self.engine.add_task(
            "Cursor",
            {
                "id": "DEV-001",
                "depends_on": ["DES-001"],
                "files_likely_touched": ["src/order.py"],
                "acceptance_criteria": ["a"],
                "implementation": "Change order.py.",
            },
        )
        self.engine.add_task(
            "Cursor",
            {
                "id": "DEV-002",
                "depends_on": ["DES-001"],
                "files_likely_touched": ["src/order.py", "tests/test_order.py"],
                "acceptance_criteria": ["b"],
                "implementation": "Change order tests.",
            },
        )
        rows = {item["id"]: item for item in self.engine.get_status()["coordination"]}
        self.assertNotIn("reserved_paths", rows["DES-001"])
        self.assertEqual(rows["DEV-001"]["reserved_paths"], ["src/order.py"])
        self.assertEqual(rows["DEV-002"]["reserved_paths"], ["src/order.py", "tests/test_order.py"])

    def test_recommend_defaults_to_five_projected_items(self):
        self.fill_design(8)
        rec = self.engine.get_status(recommend=True)
        self.assertNotIn("coordination", rec)
        self.assertEqual(rec["limit"], 5)
        self.assertEqual(len(rec["next"]), 5)
        self.assertEqual(rec["next_count"], 8)
        item = rec["next"][0]
        self.assertEqual(set(item), {"task_id", "title", "pool", "action", "actor"})
        self.assertNotIn("candidates", item)
        limited = self.engine.get_status(recommend=True, actor="OpenCode")
        self.assertEqual(limited["next"], [])
        self.assertTrue(limited["skipped"])
        self.assertLessEqual(len(limited["skipped"]), 5)
        self.assertGreaterEqual(limited["skipped_count"], 8)

    def test_claim_receipt_omits_empty_constants_and_duplicate_commit(self):
        claim = self.engine.claim_task("DES-001", "Cursor")
        self.assertNotIn("conflict_warnings", claim)
        self.assertNotIn("skill_fallbacks", claim)
        self.assertNotIn("base_commit", claim)
        self.assertIn("required_skills", claim)
        self.assertNotIn("implementation", claim)
        self.assertNotIn("acceptance_criteria", claim)
        self.assertTrue(claim["task_doc"])
        self.assertIn("写清总体架构、技术选型和里程碑", (self.repo / claim["task_doc"]).read_text("utf8"))

    def test_claim_next_lifts_shared_fields(self):
        self.fill_design(3)
        batch = self.engine.claim_next("Cursor", pool="design", limit=3)
        self.assertEqual(batch["count"], 3)
        self.assertIn("required_skills", batch)
        self.assertEqual(batch["isolation"], "none")
        self.assertEqual(batch["lease_hours"], 12)
        for item in batch["claimed"]:
            self.assertNotIn("required_skills", item)
            self.assertNotIn("isolation", item)
            self.assertNotIn("lease_hours", item)
            self.assertNotIn("conflict_warnings", item)
            self.assertNotIn("skill_fallbacks", item)
            self.assertNotIn("base_commit", item)
            self.assertIn("lease_id", item)
            self.assertIn("task_doc", item)

    def test_show_brief_drops_empty_and_internal_fields(self):
        full = self.engine.show_task("DES-001")
        brief = self.engine.show_task("DES-001", brief=True)
        self.assertGreater(len(full), len(brief))
        self.assertNotIn("history", brief)
        self.assertNotIn("template_hash", brief)
        self.assertNotIn("design_hashes", brief)
        self.assertTrue(all(value not in (None, [], {}, "") for value in brief.values()))
        self.assertEqual(brief["id"], "DES-001")
        self.assertIn("implementation", brief)
        self.assertIn("task_doc", brief)

    def test_cli_show_brief_and_status_limit(self):
        self.fill_design(8)
        brief = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                str(ROOT / "scripts/task_pool.py"),
                "--repo",
                str(self.repo),
                "show",
                "DES-001",
                "--brief",
            ],
            capture_output=True,
            text=True,
            encoding="utf8",
            check=True,
        )
        payload = json.loads(brief.stdout)
        self.assertNotIn("history", payload)
        rec = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                str(ROOT / "scripts/task_pool.py"),
                "--repo",
                str(self.repo),
                "status",
                "--next",
            ],
            capture_output=True,
            text=True,
            encoding="utf8",
            check=True,
        )
        next_payload = json.loads(rec.stdout)
        self.assertEqual(len(next_payload["next"]), 5)
        self.assertNotIn("coordination", next_payload)

    def test_status_limit_without_scope_pages_overview(self):
        self.fill_design(3)
        page = self.engine.get_status(limit=2)
        self.assertEqual(len(page["coordination"]), 2)
        with self.assertRaises(TaskPoolError):
            self.engine.get_status(limit=0)

    def test_add_receipts_return_ids_not_full_records(self):
        added = self.engine.add_task("Cursor", design("DES-002"))
        self.assertEqual(added["task"]["id"], "DES-002")
        self.assertEqual(added["task"]["task_doc"], "docs/queue/DES-002.md")
        self.assertNotIn("implementation", added["task"])
        self.assertNotIn("acceptance_criteria", added["task"])
        self.assertNotIn("history", added["task"])
        batch = self.engine.add_batch("Cursor", [design("DES-003"), design("DES-004")])
        self.assertEqual(batch["task_ids"], ["DES-003", "DES-004"])
        self.assertNotIn("tasks", batch)
        self.assertLess(len(json.dumps(batch, ensure_ascii=False)), 120)

    def test_list_defaults_to_twenty_rows(self):
        self.fill_design(25)
        page = self.engine.list_tasks()
        self.assertEqual(page["total"], 25)
        self.assertEqual(len(page["tasks"]), 20)
        self.assertEqual(page["next_offset"], 20)

    def test_human_status_caps_file_lists_and_skips_vendor_dirs(self):
        extra = {f"src/mod_{index}.py": "x=1\n" for index in range(12)}
        extra["node_modules/pkg/index.js"] = "1"
        extra["dist/bundle.js"] = "1"
        extra["vendor/lib.py"] = "1"
        for name, text in extra.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        human = self.engine.human_status()
        self.assertLessEqual(len(human["product_files"]), 8)
        self.assertLessEqual(len(human["process_files"]), 8)
        self.assertGreater(human["product_count"], 8)
        self.assertTrue(all(not item.startswith(("node_modules/", "dist/", "vendor/")) for item in human["product_files"]))
        blob = json.dumps(human, ensure_ascii=False)
        self.assertNotIn("node_modules", blob)
        self.assertNotIn("dist/bundle.js", blob)
        self.assertNotIn("vendor/lib.py", blob)

    def test_team_omits_command_lists(self):
        team = self.engine.team()
        self.assertIn("names", team["roles"]["architect"])
        self.assertTrue(all("commands" not in role for role in team["roles"].values()))
        self.assertTrue(all("parallel" not in role for role in team["roles"].values()))
        self.assertTrue(all("description" not in pool for pool in team["pools"].values()))

    def test_cli_prints_compact_json(self):
        rec = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                str(ROOT / "scripts/task_pool.py"),
                "--repo",
                str(self.repo),
                "status",
                "--summary",
            ],
            capture_output=True,
            text=True,
            encoding="utf8",
            check=True,
        )
        self.assertNotIn("\n  ", rec.stdout)
        json.loads(rec.stdout)

    def test_docs_match_status_and_list_contracts(self):
        design = (ROOT / "docs/design/design.md").read_text("utf8")
        readme = (ROOT / "README.md").read_text("utf8")
        commands = (ROOT / "references/commands.md").read_text("utf8")
        execution = (ROOT / "references/execution.md").read_text("utf8")
        snippet = (ROOT / "templates/AGENTS-SNIPPET.md").read_text("utf8")
        self.assertNotIn("`status` 回显名单和角色", design)
        self.assertNotIn("`status` 显示当前项目的名单和角色", readme)
        self.assertIn("`status` 显示当前项目的参与名单", readme)
        self.assertIn("角色用 `team`", design)
        self.assertIn("未加 `--watch` 的 `--actor` 或 `--pool` 走推荐页", commands)
        self.assertIn("`list` 默认返回最多 20 条", readme)
        self.assertIn("打开 `task_doc`", execution)
        self.assertIn("show <ID> --brief", snippet)
        self.assertIn("仅当同批相同", design)
        self.assertIn("test_output_projection.py", design)
