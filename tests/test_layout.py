"""Product docs, queue briefs and the hidden ledger stay in separate layers."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from task_pool_core import TaskPoolEngine, TaskPoolError


def git_init(repo):
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "init"],
        check=True,
    )


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "app"
        git_init(self.repo)
        self.engine = TaskPoolEngine(self.repo)

    def test_init_hides_ledger_and_skips_empty_process_dirs(self):
        self.engine.init_project("Demo", participants=["Cursor", "OpenCode"], reviewer="OpenCode")
        self.assertFalse((self.repo / "docs/tasks").exists())
        self.assertTrue((self.repo / ".lan-collab/state/tasks.json").is_file())
        self.assertFalse((self.repo / ".lan-collab/evidence/screenshots").exists())
        self.assertFalse((self.repo / ".lan-collab/evidence/logs").exists())
        self.assertFalse((self.repo / "docs/specs").exists())
        ignore = (self.repo / ".gitignore").read_text("utf8")
        self.assertIn(".lan-collab/state/", ignore)
        self.assertIn(".lan-collab/archive/", ignore)
        brief = (self.repo / "docs/queue/DES-001.md").read_text("utf8")
        self.assertIn("说明：", brief)
        self.assertNotIn("show DES-001", brief)
        self.assertNotIn("待编排者补充", brief)
        self.assertTrue((self.repo / "docs/plan.md").is_file())

    def test_add_creates_one_brief_and_done_leaves_the_queue(self):
        self.engine.init_project("Demo", participants=["Cursor", "OpenCode"], reviewer="OpenCode")
        added = self.engine.add_task(
            "Cursor",
            {
                "id": "DES-002",
                "pool": "design",
                "target_doc": "docs/architecture/m1.md",
                "acceptance_criteria": ["contract"],
                "implementation": "Write the M1 contract only.",
                "out_of_scope": "Do not edit CLI code.",
            },
        )
        brief_path = self.repo / added["task"]["task_doc"]
        self.assertEqual(added["task"]["task_doc"], "docs/queue/DES-002.md")
        text = brief_path.read_text("utf8")
        self.assertIn("Write the M1 contract only.", text)
        self.assertIn("Do not edit CLI code.", text)
        self.engine.claim_task("DES-001", "Cursor")
        overview = self.repo / "docs/architecture/overview.md"
        overview.parent.mkdir(parents=True, exist_ok=True)
        overview.write_text("# overview\n", encoding="utf8")
        seed = self.engine.show_task("DES-001")
        evidence = {
            "task_id": "DES-001",
            "actor": "Cursor",
            "criteria_checks": [
                {"criterion": item, "status": "passed", "proof": "docs/architecture/overview.md"}
                for item in seed["acceptance_criteria"]
            ],
            "verify_command": "none",
            "result_summary": "overview written",
            "skill_artifacts": {
                "doc_path": "docs/architecture/overview.md",
                "api_contract_check": "ok",
            },
        }
        (self.repo / ".lan-collab/evidence").mkdir(parents=True, exist_ok=True)
        (self.repo / ".lan-collab/evidence/DES-001.json").write_text(json.dumps(evidence), encoding="utf8")
        self.engine.submit_task("DES-001", "Cursor", ".lan-collab/evidence/DES-001.json")
        self.engine.done_task("DES-001", "OpenCode", "accepted")
        self.assertFalse((self.repo / "docs/queue/DES-001.md").exists())
        self.assertTrue((self.repo / "docs/queue/DES-002.md").exists())

    def test_submit_requires_preset_evidence_keys_but_not_skill_runs(self):
        self.engine.init_project("Demo", participants=["Cursor", "OpenCode"], reviewer="OpenCode")
        self.engine.claim_task("DES-001", "Cursor")
        overview = self.repo / "docs/architecture/overview.md"
        overview.parent.mkdir(parents=True, exist_ok=True)
        overview.write_text("# overview\n", encoding="utf8")
        self.engine.add_task(
            "Cursor",
            {
                "id": "DES-002",
                "pool": "design",
                "milestone_id": "M1",
                "target_doc": "docs/architecture/m1.md",
                "acceptance_criteria": ["contract"],
                "implementation": "Write the M1 contract.",
            },
        )
        seed = self.engine.show_task("DES-001")
        evidence = {
            "task_id": "DES-001",
            "actor": "Cursor",
            "criteria_checks": [
                {"criterion": item, "status": "passed", "proof": "docs/architecture/overview.md"}
                for item in seed["acceptance_criteria"]
            ],
            "verify_command": "none",
            "result_summary": "done",
        }
        path = self.repo / "evidence.json"
        path.write_text(json.dumps(evidence), encoding="utf8")
        with self.assertRaisesRegex(TaskPoolError, "required_evidence_keys|skill_artifacts"):
            self.engine.submit_task("DES-001", "Cursor", "evidence.json")
        evidence["skill_artifacts"] = {
            "doc_path": "docs/architecture/overview.md",
            "api_contract_check": "ok",
        }
        path.write_text(json.dumps(evidence), encoding="utf8")
        submitted = self.engine.submit_task("DES-001", "Cursor", "evidence.json")
        self.assertEqual(submitted["status"], "in_review")


if __name__ == "__main__":
    unittest.main()
