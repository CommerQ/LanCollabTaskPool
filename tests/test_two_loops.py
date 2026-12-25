"""Orchestrator and executor loops run in parallel; review is not a queue gate."""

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


class TwoLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "app"
        git_init(self.repo)
        self.engine = TaskPoolEngine(self.repo)
        self.engine.init_project("Demo", participants=["Cursor", "OpenCode"], reviewer="OpenCode")

    def test_architect_batch_enqueues_ready_dev_without_waiting_for_review(self):
        result = self.engine.add_batch(
            "Cursor",
            [
                {
                    "id": "DES-002",
                    "pool": "design",
                    "target_doc": "contract.md",
                    "depends_on": ["DES-001"],
                    "acceptance_criteria": ["contract"],
                    "implementation": "Write the Phase 1 contract only.",
                },
                {
                    "id": "DEV-101",
                    "pool": "dev",
                    "depends_on": ["DES-001"],
                    "files_likely_touched": ["src/protocol.py", "tests/test_protocol.py"],
                    "acceptance_criteria": ["protocol encodes a frame"],
                    "implementation": "Implement protocol.py and its tests. Do not edit design docs.",
                },
            ],
        )
        self.assertEqual(result["task_ids"], ["DES-002", "DEV-101"])
        self.assertEqual(self.engine.show_task("DEV-101")["status"], "pending")
        brief = (self.repo / self.engine.show_task("DEV-101")["task_doc"]).read_text("utf8")
        self.assertIn("Implement protocol.py", brief)

    def test_submitted_upstream_unlocks_downstream_claim_without_done(self):
        self.engine.claim_task("DES-001", "Cursor")
        wbs = self.repo / "docs/architecture/overview.md"
        wbs.parent.mkdir(parents=True, exist_ok=True)
        previous = wbs.read_text("utf8") if wbs.exists() else "# overview\n"
        wbs.write_text(previous + "\nplan\n", encoding="utf8")
        m1 = self.repo / "docs/architecture/M1.md"
        m1.parent.mkdir(parents=True, exist_ok=True)
        m1.write_text("# m1\n", encoding="utf8")
        self.engine.add_task(
            "Cursor",
            {
                "id": "DES-002",
                "pool": "design",
                "target_doc": "docs/architecture/M1.md",
                "depends_on": ["DES-001"],
                "acceptance_criteria": ["m1"],
                "implementation": "Finish M1 scope.",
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
            "skill_artifacts": {"doc_path": "docs/architecture/overview.md", "api_contract_check": "ok"},
        }
        (self.repo / "evidence.json").write_text(json.dumps(evidence), encoding="utf8")
        self.engine.submit_task("DES-001", "Cursor", "evidence.json")
        self.assertEqual(self.engine.show_task("DES-001")["status"], "in_review")
        self.engine.add_task(
            "Cursor",
            {
                "id": "DEV-101",
                "depends_on": ["DES-001"],
                "files_likely_touched": ["app.py"],
                "acceptance_criteria": ["works"],
                "implementation": "Change app.py only.",
            },
        )
        claimed = self.engine.claim_task("DEV-101", "Cursor")
        self.assertEqual(claimed["status"], "in_progress")
        self.assertNotIn("implementation", claimed)
        self.assertIn("Change app.py only.", (self.repo / claimed["task_doc"]).read_text("utf8"))

    def test_claim_next_takes_ready_batch_and_skips_blocked_items(self):
        self.engine.add_batch(
            "OpenCode",
            [
                {
                    "id": "DES-002",
                    "pool": "design",
                    "target_doc": "a.md",
                    "acceptance_criteria": ["a"],
                    "implementation": "Write a.md",
                },
                {
                    "id": "DES-003",
                    "pool": "design",
                    "target_doc": "b.md",
                    "acceptance_criteria": ["b"],
                    "implementation": "Write b.md",
                },
                {
                    "id": "DEV-404",
                    "depends_on": ["DES-001"],
                    "acceptance_criteria": ["no"],
                    "implementation": "blocked until DES-001 is submitted",
                    "files_likely_touched": ["x.py"],
                },
            ],
        )
        result = self.engine.claim_next("Cursor", pool="design", limit=5)
        self.assertEqual(sorted(item["task_id"] for item in result["claimed"]), ["DES-001", "DES-002", "DES-003"])
        blocked = self.engine.claim_next("Cursor")
        skipped = {item["task_id"]: item["reason"] for item in blocked["skipped"]}
        self.assertIn("DEV-404", skipped)
        self.assertIn("unmet dependencies", skipped["DEV-404"])
        again = self.engine.claim_next("Cursor", pool="design")
        self.assertEqual(again["claimed"], [])

    def test_reject_one_task_does_not_stop_unrelated_work(self):
        self.engine.add_batch(
            "OpenCode",
            [
                {
                    "id": "DES-002",
                    "pool": "design",
                    "target_doc": "a.md",
                    "acceptance_criteria": ["a"],
                    "implementation": "Write a.md",
                },
                {
                    "id": "DES-003",
                    "pool": "design",
                    "target_doc": "b.md",
                    "acceptance_criteria": ["b"],
                    "implementation": "Write b.md",
                },
            ],
        )
        self.engine.claim_task("DES-002", "Cursor")
        self.engine.claim_task("DES-003", "Cursor")
        (self.repo / "a.md").write_text("# a\n", encoding="utf8")
        evidence = {
            "task_id": "DES-002",
            "actor": "Cursor",
            "criteria_checks": [{"criterion": "a", "status": "passed", "proof": "a.md"}],
            "skill_artifacts": {"doc_path": "a.md", "api_contract_check": "ok"},
        }
        (self.repo / "a.json").write_text(json.dumps(evidence), encoding="utf8")
        self.engine.submit_task("DES-002", "Cursor", "a.json")
        self.engine.reject_task("DES-002", "OpenCode", "needs a clearer contract")
        self.assertEqual(self.engine.show_task("DES-002")["status"], "in_progress")
        self.assertEqual(self.engine.show_task("DES-003")["status"], "in_progress")
        queued = self.engine.add_task(
            "Cursor",
            {
                "id": "DES-004",
                "pool": "design",
                "target_doc": "c.md",
                "acceptance_criteria": ["c"],
                "implementation": "Write c.md",
            },
        )
        self.assertEqual(queued["task"]["status"], "pending")

    def test_dev_add_requires_implementation_notes(self):
        with self.assertRaisesRegex(TaskPoolError, "implementation"):
            self.engine.add_task(
                "Cursor",
                {
                    "id": "DEV-101",
                    "depends_on": ["DES-001"],
                    "acceptance_criteria": ["works"],
                    "files_likely_touched": ["app.py"],
                },
            )

    def test_dev_add_requires_declared_write_scope(self):
        with self.assertRaisesRegex(TaskPoolError, "files_likely_touched"):
            self.engine.add_task(
                "Cursor",
                {
                    "id": "DEV-101",
                    "depends_on": ["DES-001"],
                    "acceptance_criteria": ["works"],
                    "implementation": "Change app.py only.",
                },
            )

    def test_claim_next_defaults_to_five_and_reports_actor_mismatch(self):
        payloads = []
        for index in range(6):
            payloads.append(
                {
                    "id": f"DES-1{index}",
                    "pool": "design",
                    "target_doc": f"docs/architecture/part-{index}.md",
                    "acceptance_criteria": [f"part {index}"],
                    "implementation": f"Write part {index}.",
                }
            )
        self.engine.add_batch("Cursor", payloads)
        claimed = self.engine.claim_next("Cursor", pool="design")
        self.assertEqual(claimed["count"], 5)
        leftover = self.engine.claim_next("OpenCode", pool="design")
        self.assertEqual(leftover["claimed"], [])
        self.assertTrue(leftover["skipped"])
        self.assertTrue(any("OpenCode" in item["reason"] for item in leftover["skipped"]))

    def test_resubmitted_upstream_invalidates_downstream_review_claim(self):
        claimed = self.engine.claim_task("DES-001", "Cursor")
        overview = self.repo / "docs/architecture/overview.md"
        overview.parent.mkdir(parents=True, exist_ok=True)
        overview.write_text("# overview\n", encoding="utf8")
        self.engine.add_task(
            "Cursor",
            {
                "id": "DES-002",
                "pool": "design",
                "target_doc": "docs/architecture/M1.md",
                "depends_on": ["DES-001"],
                "acceptance_criteria": ["m1"],
                "implementation": "Finish M1 scope.",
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
            "skill_artifacts": {"doc_path": "docs/architecture/overview.md", "api_contract_check": "ok"},
        }
        (self.repo / "evidence.json").write_text(json.dumps(evidence), encoding="utf8")
        self.engine.submit_task("DES-001", "Cursor", "evidence.json", lease_id=claimed["lease_id"])
        self.engine.add_task(
            "Cursor",
            {
                "id": "DEV-101",
                "depends_on": ["DES-001"],
                "files_likely_touched": ["app.py"],
                "acceptance_criteria": ["works"],
                "implementation": "Change app.py only.",
            },
        )
        self.engine.claim_task("DEV-101", "Cursor")
        self.engine.reject_task("DES-001", "OpenCode", "rewrite the overview")
        overview.write_text("# overview rewritten\n", encoding="utf8")
        self.engine.submit_task("DES-001", "Cursor", "evidence.json", lease_id=claimed["lease_id"])
        with self.assertRaisesRegex(TaskPoolError, "Upstream completion changed"):
            cfg, tasks, index = self.engine._load_state()
            task = next(item for item in tasks if item["id"] == "DEV-101")
            self.engine._ready(cfg, task, tasks, index)
        watch = self.engine.watch("Cursor")
        owned = next(item for item in watch["ready"] if item["task_id"] == "DEV-101")
        self.assertEqual(owned["action"], "reclaim")

    def test_reopened_done_dependency_marks_owned_task_reclaim(self):
        claimed = self.engine.claim_task("DES-001", "Cursor")
        overview = self.repo / "docs/architecture/overview.md"
        overview.parent.mkdir(parents=True, exist_ok=True)
        overview.write_text("# overview\n", encoding="utf8")
        self.engine.add_task(
            "Cursor",
            {
                "id": "DES-002",
                "pool": "design",
                "target_doc": "docs/architecture/M1.md",
                "depends_on": ["DES-001"],
                "acceptance_criteria": ["m1"],
                "implementation": "Finish M1 scope.",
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
            "skill_artifacts": {"doc_path": "docs/architecture/overview.md", "api_contract_check": "ok"},
        }
        (self.repo / "evidence.json").write_text(json.dumps(evidence), encoding="utf8")
        self.engine.submit_task("DES-001", "Cursor", "evidence.json", lease_id=claimed["lease_id"])
        self.engine.done_task("DES-001", "OpenCode", "ok")
        self.engine.add_task(
            "Cursor",
            {
                "id": "DEV-101",
                "depends_on": ["DES-001"],
                "files_likely_touched": ["app.py"],
                "acceptance_criteria": ["works"],
                "implementation": "Change app.py only.",
            },
        )
        self.engine.claim_task("DEV-101", "Cursor")
        self.engine.reject_task("DES-001", "OpenCode", "rewrite the overview")
        watch = self.engine.watch("Cursor")
        owned = next(item for item in watch["ready"] if item["task_id"] == "DEV-101")
        self.assertEqual(owned["action"], "reclaim")


if __name__ == "__main__":
    unittest.main()
