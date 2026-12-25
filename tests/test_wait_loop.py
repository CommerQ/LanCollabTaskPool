"""Role watch, wait registration and resume without handing work back to the user."""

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


def write_design(repo, task_id, actor, doc, criteria):
    path = repo / doc
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(f"# {task_id}\n", encoding="utf8")
    evidence = {
        "task_id": task_id,
        "actor": actor,
        "criteria_checks": [{"criterion": item, "status": "passed", "proof": doc} for item in criteria],
        "skill_artifacts": {"doc_path": doc, "api_contract_check": "ok"},
        "verify_command": "none",
        "result_summary": "done",
    }
    file = repo / f"{task_id}.json"
    file.write_text(json.dumps(evidence), encoding="utf8")
    return file.name


class WaitLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "app"
        git_init(self.repo)
        self.engine = TaskPoolEngine(self.repo)
        self.engine.init_project("Demo", participants=["Cursor", "OpenCode"], reviewer="OpenCode")

    def _finish_seed_prereq(self):
        self.engine.add_task(
            "Cursor",
            {
                "id": "DES-002",
                "pool": "design",
                "target_doc": "docs/architecture/m1.md",
                "depends_on": ["DES-001"],
                "acceptance_criteria": ["contract"],
                "implementation": "Write the M1 contract.",
            },
        )

    def test_watch_identifies_roles_and_ready_work(self):
        watch = self.engine.watch("Cursor")
        self.assertEqual(watch["action"], "continue")
        self.assertIn("architect", watch["roles"])
        self.assertIn("developer", watch["roles"])
        self.assertTrue(any(item["task_id"] == "DES-001" for item in watch["ready"]))
        self.assertTrue(any(item["action"] == "add_batch" for item in watch["ready"]))
        self.assertEqual(watch["ready"][0]["action"], "add_batch")

    def test_unrelated_ready_work_keeps_continue_while_one_item_waits(self):
        self._finish_seed_prereq()
        self.engine.claim_task("DES-001", "Cursor")
        overview = self.repo / "docs/architecture/overview.md"
        overview.parent.mkdir(parents=True, exist_ok=True)
        overview.write_text("# overview\n", encoding="utf8")
        seed = self.engine.show_task("DES-001")
        self.engine.submit_task(
            "DES-001",
            "Cursor",
            write_design(self.repo, "DES-001", "Cursor", "docs/architecture/overview.md", seed["acceptance_criteria"]),
        )
        watch = self.engine.watch("Cursor")
        self.assertEqual(watch["action"], "continue")
        self.assertTrue(any(item["task_id"] == "DES-002" for item in watch["ready"]))

    def test_submit_without_other_work_registers_wait_for_review(self):
        self._finish_seed_prereq()
        self.engine.claim_task("DES-001", "Cursor")
        overview = self.repo / "docs/architecture/overview.md"
        overview.parent.mkdir(parents=True, exist_ok=True)
        overview.write_text("# overview\n", encoding="utf8")
        seed = self.engine.show_task("DES-001")
        self.engine.submit_task(
            "DES-001",
            "Cursor",
            write_design(self.repo, "DES-001", "Cursor", "docs/architecture/overview.md", seed["acceptance_criteria"]),
        )
        self.engine.claim_task("DES-002", "Cursor")
        self.engine.submit_task(
            "DES-002",
            "Cursor",
            write_design(self.repo, "DES-002", "Cursor", "docs/architecture/m1.md", ["contract"]),
        )
        watch = self.engine.watch("Cursor")
        self.assertEqual(watch["action"], "continue")
        self.assertTrue(any(item["action"] == "add_batch" for item in watch["ready"]))
        self.assertFalse(any(item["action"] in {"resume", "claim"} for item in watch["ready"]))
        self.assertTrue((self.repo / ".lan-collab/state/waits.json").is_file())
        reviewer = self.engine.watch("OpenCode")
        self.assertEqual(reviewer["action"], "continue")
        self.assertTrue(any(item["action"] == "review" for item in reviewer["ready"]))

    def test_review_done_resumes_waiter_without_reclaiming_from_scratch(self):
        self._finish_seed_prereq()
        self.engine.claim_task("DES-001", "Cursor")
        overview = self.repo / "docs/architecture/overview.md"
        overview.parent.mkdir(parents=True, exist_ok=True)
        overview.write_text("# overview\n", encoding="utf8")
        seed = self.engine.show_task("DES-001")
        self.engine.submit_task(
            "DES-001",
            "Cursor",
            write_design(self.repo, "DES-001", "Cursor", "docs/architecture/overview.md", seed["acceptance_criteria"]),
        )
        self.engine.done_task("DES-001", "OpenCode", "ok")
        self.engine.add_task(
            "Cursor",
            {
                "id": "DEV-104",
                "depends_on": ["DES-001"],
                "files_likely_touched": ["app.py"],
                "acceptance_criteria": ["works"],
                "implementation": "Change app.py only.",
            },
        )
        watch = self.engine.watch("Cursor")
        self.assertEqual(watch["action"], "continue")
        self.assertTrue(any(item["task_id"] in {"DES-002", "DEV-104"} for item in watch["ready"]))

    def test_reject_returns_owner_to_resume_the_same_task(self):
        self.engine.claim_task("DES-001", "Cursor")
        overview = self.repo / "docs/architecture/overview.md"
        overview.parent.mkdir(parents=True, exist_ok=True)
        overview.write_text("# overview\n", encoding="utf8")
        self._finish_seed_prereq()
        seed = self.engine.show_task("DES-001")
        self.engine.submit_task(
            "DES-001",
            "Cursor",
            write_design(self.repo, "DES-001", "Cursor", "docs/architecture/overview.md", seed["acceptance_criteria"]),
        )
        self.engine.wait_for(
            "Cursor",
            waiting_on=["DES-001"],
            until="settled",
            because="等复核结果",
        )
        self.engine.reject_task("DES-001", "OpenCode", "need a clearer overview")
        watch = self.engine.watch("Cursor")
        self.assertEqual(watch["action"], "continue")
        resume = next(item for item in watch["ready"] if item["task_id"] == "DES-001")
        self.assertEqual(resume["action"], "resume")
        self.assertEqual(self.engine.show_task("DES-001")["status"], "in_progress")
        self.assertEqual(self.engine.show_task("DES-001")["owner"], "Cursor")

    def test_empty_queue_keeps_architect_adding_and_others_waiting(self):
        self._finish_seed_prereq()
        self.engine.claim_task("DES-001", "Cursor")
        overview = self.repo / "docs/architecture/overview.md"
        overview.parent.mkdir(parents=True, exist_ok=True)
        overview.write_text("# overview\n", encoding="utf8")
        seed = self.engine.show_task("DES-001")
        self.engine.submit_task(
            "DES-001",
            "Cursor",
            write_design(self.repo, "DES-001", "Cursor", "docs/architecture/overview.md", seed["acceptance_criteria"]),
        )
        self.engine.done_task("DES-001", "OpenCode", "ok")
        self.engine.claim_task("DES-002", "Cursor")
        self.engine.submit_task(
            "DES-002",
            "Cursor",
            write_design(self.repo, "DES-002", "Cursor", "docs/architecture/m1.md", ["contract"]),
        )
        self.engine.done_task("DES-002", "OpenCode", "ok")
        architect = self.engine.watch("Cursor")
        self.assertEqual(architect["action"], "continue")
        self.assertTrue(any(item["action"] == "add_batch" for item in architect["ready"]))
        self.assertNotIn("阶段关闭需要用户决定", architect.get("reason") or "")
        reviewer = self.engine.watch("OpenCode")
        self.assertEqual(reviewer["action"], "waiting")
        self.assertEqual(reviewer["wait"]["waiting_for"], "Cursor")
        self.assertIn("Cursor", reviewer["text"])
        self.assertIn("用户决定", reviewer["wait"]["because"])
        self.assertNotEqual(reviewer["action"], "blocked")

    def test_explicit_wait_and_user_block(self):
        recorded = self.engine.wait_for(
            "Cursor",
            waiting_on=["DES-001"],
            until="done",
            because="下游依赖这项完成",
        )
        self.assertEqual(recorded["status"], "waiting")
        blocked = self.engine.wait_for(
            "OpenCode",
            waiting_on=["DES-001"],
            until="user",
            because="阶段关闭需要用户批准",
        )
        self.assertEqual(blocked["until"], "user")
        watch = self.engine.watch("OpenCode")
        self.assertEqual(watch["action"], "blocked")
        self.assertIn("用户", watch["text"])
        cleared = self.engine.clear_wait("OpenCode")
        self.assertEqual(cleared["status"], "cleared")
        resumed = self.engine.watch("OpenCode")
        self.assertNotEqual(resumed["action"], "blocked")

    def test_unknown_actor_is_blocked(self):
        with self.assertRaisesRegex(TaskPoolError, "Unknown actor"):
            self.engine.watch("Nobody")

    def test_blocked_task_keeps_owner_waiting(self):
        claimed = self.engine.claim_task("DES-001", "Cursor")
        self.engine.block_task("DES-001", "Cursor", "need a product decision", lease_id=claimed["lease_id"])
        watch = self.engine.watch("Cursor")
        self.assertEqual(watch["action"], "continue")
        self.assertTrue(any(item["action"] == "add_batch" for item in watch["ready"]))
        self.engine.unblock_task("DES-001", "OpenCode", "scope confirmed")
        resumed = self.engine.watch("Cursor")
        self.assertEqual(resumed["action"], "continue")
        self.assertTrue(any(item["action"] == "resume" and item["task_id"] == "DES-001" for item in resumed["ready"]))

    def test_cli_watch_requires_actor_and_returns_action(self):
        run = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", ROOT / "scripts/task_pool.py", "status", "--watch"],
            cwd=self.repo,
            encoding="utf8",
            capture_output=True,
            check=False,
        )
        self.assertNotEqual(run.returncode, 0)
        watched = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                ROOT / "scripts/task_pool.py",
                "status",
                "--actor",
                "Cursor",
                "--watch",
            ],
            cwd=self.repo,
            encoding="utf8",
            capture_output=True,
            check=False,
        )
        self.assertEqual(watched.returncode, 0, watched.stderr)
        payload = json.loads(watched.stdout)
        self.assertEqual(payload["action"], "continue")
        self.assertEqual(payload["actor"], "Cursor")


if __name__ == "__main__":
    unittest.main()
