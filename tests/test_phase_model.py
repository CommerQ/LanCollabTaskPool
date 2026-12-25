"""Stage model, user-facing progress, and the execution faults from the trial."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from task_pool_core import TaskPoolEngine, TaskPoolError


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
        capture_output=True,
        text=True,
        check=True,
    )


def init_git(repo, files=None):
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for name, text in (files or {"README.md": "# demo\n"}).items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "init")


def write_evidence(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def design_evidence(task_id, actor, doc, criteria):
    return {
        "task_id": task_id,
        "actor": actor,
        "criteria_checks": [
            {"criterion": item, "status": "passed", "proof": doc} for item in criteria
        ],
        "skill_artifacts": {"doc_path": doc, "api_contract_check": "contract is implementable"},
    }


class PhaseModelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "cli-app"
        self.engine = TaskPoolEngine(self.repo)

    def test_python_cli_init_uses_local_worktrees_pytest_and_cli_qa(self):
        init_git(
            self.repo,
            {
                "pyproject.toml": "[project]\nname='cli-app'\nversion='0.1.0'\n",
                "src/cli_app.py": "def main():\n    return 0\n",
            },
        )
        result = self.engine.init_project(
            "CliApp",
            participants=["Cursor", "OpenCode"],
            reviewer="OpenCode",
            milestone_exit_commands=["python -m pytest -q"],
        )
        cfg = json.loads((self.repo / ".lan-collab/state/tasks.json").read_text("utf8"))
        self.assertEqual(result["project_kind"], "python")
        self.assertEqual(cfg["workspace_policy"]["worktree_prefix"], ".worktrees/")
        self.assertNotIn("pnpm", " ".join(cfg["workspace_policy"]["bootstrap_commands"]))
        self.assertEqual(
            cfg["completeness_gate"]["verify_commands_by_preset"]["backend_feature"],
            ["python -m pytest -q"],
        )
        self.assertEqual(cfg["workspace_policy"]["default_qa_preset"], "cli_qa")
        self.assertIn("cli_qa", cfg["skill_presets"])
        self.assertEqual(
            cfg["completeness_gate"]["verify_commands_by_preset"]["cli_qa"],
            ["python -m pytest -q"],
        )
        ignore = (self.repo / ".gitignore").read_text("utf8")
        self.assertIn(".worktrees/", ignore)
        self.assertIn("__pycache__/", ignore)
        self.assertIn(".pytest_cache/", ignore)
        self.assertEqual(result["regression"], "configured")
        self.assertTrue(result["git_ready"])

    def test_init_without_commit_stays_in_setup_and_blocks_dev_claim(self):
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        result = self.engine.init_project("Demo", participants=["Cursor", "OpenCode"])
        self.assertFalse(result["git_ready"])
        human = self.engine.human_status()
        self.assertEqual(human["stage"], 0)
        self.assertIn("初始提交", human["text"])
        self.assertEqual(result["regression"], "未配置")

    def test_human_status_uses_open_work_when_regression_unconfigured(self):
        init_git(self.repo, {"pyproject.toml": "[project]\nname='x'\n", "app.py": "x=1\n"})
        result = self.engine.init_project("Demo", participants=["Cursor", "OpenCode"], reviewer="OpenCode")
        human = self.engine.human_status()
        self.assertEqual(result["regression"], "未配置")
        self.assertEqual(human["stage"], 1)
        self.assertIn("契约设计", human["text"])
        self.assertIn("未配置", human["text"])

    def test_docs_only_mode_audits_documents_not_codegraph(self):
        init_git(self.repo, {"docs/architecture.md": "# protocol\n", "README.md": "# notes\n"})
        result = self.engine.init_project(
            "LanForge", mode="docs_only", participants=["Cursor", "OpenCode"]
        )
        self.assertEqual(result["mode"], "docs_only")
        self.assertEqual(result["seed_task"], "DES-AUDIT-001")
        seed = self.engine.show_task("DES-AUDIT-001")
        blob = json.dumps(seed, ensure_ascii=False)
        self.assertNotIn("codegraph", blob.lower())
        self.assertIn("文档", seed["title"])
        brief = (self.repo / seed["task_doc"]).read_text("utf8")
        self.assertNotIn("CodeGraph", brief)
        self.assertEqual(seed["target_doc"], "docs/architecture/M0-docs-audit.md")

    def test_human_status_reports_stage_progress_and_file_kinds(self):
        init_git(self.repo, {"pyproject.toml": "[project]\nname='x'\n", "app.py": "x=1\n"})
        self.engine.init_project(
            "Demo",
            participants=["Cursor", "OpenCode"],
            reviewer="OpenCode",
            milestone_exit_commands=["python -m pytest -q"],
        )
        human = self.engine.human_status()
        for key in ("stage", "stage_name", "done", "remaining", "next_actor", "product_files", "process_files"):
            self.assertIn(key, human)
        self.assertIn("阶段", human["text"])
        self.assertTrue(any("docs/queue" in item or item == "docs/plan.md" for item in human["process_files"]))
        self.assertTrue(any(item.endswith(".py") or item == "app.py" for item in human["product_files"]))
        self.assertGreaterEqual(human["product_count"], len(human["product_files"]))
        self.assertEqual(human["stage"], 1)

    def test_architect_proposes_dev_tasks_reviewer_approves_batch(self):
        init_git(self.repo, {"app.py": "x=1\n"})
        self.engine.init_project("Demo", participants=["Cursor", "OpenCode"], reviewer="OpenCode")
        self.engine.claim_task("DES-001", "Cursor")
        wbs = self.repo / "docs/architecture/overview.md"
        wbs.parent.mkdir(parents=True, exist_ok=True)
        previous = wbs.read_text("utf8") if wbs.exists() else "# overview\n"
        wbs.write_text(previous + "\nplan\n", encoding="utf8")
        contract = self.repo / "docs/architecture/M1-核心闭环.md"
        contract.write_text("# contract\n", encoding="utf8")
        self.engine.add_task(
            "Cursor",
            {
                "id": "DES-002",
                "pool": "design",
                "milestone_id": "M1",
                "target_doc": "docs/architecture/M1-核心闭环.md",
                "design_kind": "contract",
                "depends_on": ["DES-001"],
                "acceptance_criteria": ["contract"],
                "implementation": "Write the M1 contract.",
            },
        )
        seed = self.engine.show_task("DES-001")
        write_evidence(
            self.repo / "evidence.json",
            design_evidence("DES-001", "Cursor", "docs/architecture/overview.md", seed["acceptance_criteria"]),
        )
        self.engine.submit_task("DES-001", "Cursor", "evidence.json")
        self.engine.done_task("DES-001", "OpenCode", "plan accepted")
        self.engine.claim_task("DES-002", "Cursor")
        write_evidence(
            self.repo / "des2.json",
            design_evidence("DES-002", "Cursor", "docs/architecture/M1-核心闭环.md", ["contract"]),
        )
        self.engine.submit_task("DES-002", "Cursor", "des2.json")
        self.engine.done_task("DES-002", "OpenCode", "contract frozen")

        added = self.engine.add_task(
            "Cursor",
            {
                "id": "DEV-101",
                "pool": "dev",
                "milestone_id": "M1",
                "depends_on": ["DES-002"],
                "files_likely_touched": [
                    "src/protocol.py",
                    "src/kernel.py",
                    "src/cli.py",
                    "tests/test_cli.py",
                    "pyproject.toml",
                    "README.md",
                ],
                "implementation": "Implement protocol, kernel and CLI. Do not edit design docs.",
                "acceptance_criteria": ["CLI runs the sample"],
                "title": "Phase 1 CLI",
            },
        )
        self.assertEqual(added["task"]["status"], "pending")
        claimed = self.engine.claim_task("DEV-101", "Cursor")
        self.assertEqual(claimed["status"], "in_progress")
        self.assertEqual(self.engine.show_task("DEV-101")["status"], "in_progress")
        brief = (self.repo / self.engine.show_task("DEV-101")["task_doc"]).read_text("utf8")
        self.assertIn("Implement protocol, kernel and CLI", brief)

    def test_plan_edit_does_not_invalidate_downstream_contract_does(self):
        init_git(self.repo, {"app.py": "x=1\n"})
        self.engine.init_project("Demo", participants=["Cursor", "OpenCode"], reviewer="OpenCode")
        self.engine.claim_task("DES-001", "Cursor")
        wbs = self.repo / "docs/architecture/overview.md"
        wbs.parent.mkdir(parents=True, exist_ok=True)
        previous = wbs.read_text("utf8") if wbs.exists() else "# overview\n"
        wbs.write_text(previous + "\nplan\n", encoding="utf8")
        contract = self.repo / "docs/architecture/M1-核心闭环.md"
        contract.parent.mkdir(parents=True, exist_ok=True)
        contract.write_text("# contract\n", encoding="utf8")
        self.engine.add_task(
            "Cursor",
            {
                "id": "DES-002",
                "pool": "design",
                "target_doc": "docs/architecture/M1-核心闭环.md",
                "design_kind": "contract",
                "depends_on": ["DES-001"],
                "acceptance_criteria": ["contract"],
                "implementation": "Write the M1 contract.",
            },
        )
        seed = self.engine.show_task("DES-001")
        write_evidence(
            self.repo / "evidence.json",
            design_evidence("DES-001", "Cursor", "docs/architecture/overview.md", seed["acceptance_criteria"]),
        )
        self.engine.submit_task("DES-001", "Cursor", "evidence.json")
        self.engine.done_task("DES-001", "OpenCode", "ok")
        self.engine.claim_task("DES-002", "Cursor")
        write_evidence(
            self.repo / "des2.json",
            design_evidence("DES-002", "Cursor", "docs/architecture/M1-核心闭环.md", ["contract"]),
        )
        self.engine.submit_task("DES-002", "Cursor", "des2.json")
        self.engine.done_task("DES-002", "OpenCode", "ok")
        self.engine.add_task(
            "OpenCode",
            {
                "id": "DEV-001",
                "depends_on": ["DES-001", "DES-002"],
                "implementation": "touch app.py only",
                "files_likely_touched": ["app.py"],
                "acceptance_criteria": ["works"],
                "title": "impl",
            },
        )
        previous = wbs.read_text("utf8") if wbs.exists() else "# overview\n"
        wbs.write_text(previous + "\nwording only\n", encoding="utf8")
        self.engine.claim_task("DEV-001", "Cursor")
        self.engine.release_task("DEV-001", "Cursor")
        contract.write_text("# contract changed\n", encoding="utf8")
        with self.assertRaisesRegex(TaskPoolError, "Frozen design changed|Design"):
            self.engine.claim_task("DEV-001", "Cursor")

    def test_pycache_does_not_block_submit_and_skill_runs_are_optional(self):
        init_git(self.repo, {"app.py": "x=1\n"})
        self.engine.init_project(
            "Demo",
            participants=["Cursor", "OpenCode"],
            reviewer="OpenCode",
            verify_commands={"backend_feature": [f'"{sys.executable}" -c "import app"']},
        )
        self.engine.claim_task("DES-001", "Cursor")
        wbs = self.repo / "docs/architecture/overview.md"
        wbs.parent.mkdir(parents=True, exist_ok=True)
        previous = wbs.read_text("utf8") if wbs.exists() else "# overview\n"
        wbs.write_text(previous + "\nplan\n", encoding="utf8")
        m1 = self.repo / "docs/architecture/M1-核心闭环.md"
        m1.parent.mkdir(parents=True, exist_ok=True)
        m1.write_text("# API\n", encoding="utf8")
        self.engine.add_task(
            "Cursor",
            {
                "id": "DES-002",
                "pool": "design",
                "target_doc": "docs/architecture/M1-核心闭环.md",
                "depends_on": ["DES-001"],
                "acceptance_criteria": ["API contract"],
                "implementation": "Write the M1 API contract.",
            },
        )
        seed = self.engine.show_task("DES-001")
        write_evidence(
            self.repo / "evidence.json",
            design_evidence("DES-001", "Cursor", "docs/architecture/overview.md", seed["acceptance_criteria"]),
        )
        self.engine.submit_task("DES-001", "Cursor", "evidence.json")
        self.engine.done_task("DES-001", "OpenCode", "ok")
        self.engine.add_task(
            "OpenCode",
            {
                "id": "DEV-001",
                "depends_on": ["DES-001"],
                "implementation": "change app.py",
                "files_likely_touched": ["app.py", ".lan-collab/evidence/DEV-001.json"],
                "acceptance_criteria": ["works"],
                "preset": "backend_feature",
            },
        )
        claim = self.engine.claim_task("DEV-001", "Cursor")
        self.assertIn(".worktrees/", claim["worktree_command"])
        wt = self.repo / ".worktrees" / "DEV-001"
        git(self.repo, "worktree", "add", "-b", "feat/DEV-001", str(wt), claim["worktree_command"].split()[-1])
        (wt / "app.py").write_text("x=2\n", encoding="utf8")
        cache = wt / "__pycache__"
        cache.mkdir()
        (cache / "app.cpython-313.pyc").write_bytes(b"cache")
        (wt / ".pytest_cache").mkdir()
        (wt / ".pytest_cache" / "README.md").write_text("cache\n", encoding="utf8")
        evidence = {
            "task_id": "DEV-001",
            "actor": "Cursor",
            "criteria_checks": [{"criterion": "works", "status": "passed", "proof": "app.py"}],
            "skill_artifacts": {
                "impact_analysis": "app.py",
                "unit_test_log": ".lan-collab/evidence/logs/DEV-001.log",
            },
        }
        (wt / ".lan-collab/evidence/logs").mkdir(parents=True, exist_ok=True)
        (wt / ".lan-collab/evidence/logs/DEV-001.log").write_text("ok\n", encoding="utf8")
        write_evidence(wt / ".lan-collab/evidence/DEV-001.json", evidence)
        git(wt, "add", "app.py", ".lan-collab/evidence")
        git(wt, "commit", "-qm", "impl")
        submitted = TaskPoolEngine(wt).submit_task("DEV-001", "Cursor", ".lan-collab/evidence/DEV-001.json")
        self.assertEqual(submitted["status"], "in_review")
        self.engine.add_task(
            "OpenCode",
            {
                "id": "QA-001",
                "pool": "qa",
                "depends_on": ["DEV-001"],
                "files_likely_touched": ["tests/test_app.py"],
                "acceptance_criteria": ["qa"],
                "implementation": "Verify app.py after merge.",
            },
        )
        with self.assertRaisesRegex(TaskPoolError, "unmet dependencies"):
            self.engine.claim_task("QA-001", "OpenCode")

    def test_backend_submit_requires_preset_evidence_keys(self):
        init_git(self.repo, {"app.py": "x=1\n"})
        self.engine.init_project(
            "Demo",
            participants=["Cursor", "OpenCode"],
            reviewer="OpenCode",
            verify_commands={"backend_feature": [f'"{sys.executable}" -c "import app"']},
        )
        self.engine.claim_task("DES-001", "Cursor")
        overview = self.repo / "docs/architecture/overview.md"
        overview.parent.mkdir(parents=True, exist_ok=True)
        overview.write_text("# overview\n", encoding="utf8")
        self.engine.add_task(
            "Cursor",
            {
                "id": "DES-002",
                "pool": "design",
                "target_doc": "docs/architecture/M1-核心闭环.md",
                "depends_on": ["DES-001"],
                "acceptance_criteria": ["API contract"],
                "implementation": "Write the M1 API contract.",
            },
        )
        seed = self.engine.show_task("DES-001")
        write_evidence(
            self.repo / "evidence.json",
            design_evidence("DES-001", "Cursor", "docs/architecture/overview.md", seed["acceptance_criteria"]),
        )
        self.engine.submit_task("DES-001", "Cursor", "evidence.json")
        self.engine.done_task("DES-001", "OpenCode", "ok")
        self.engine.add_task(
            "OpenCode",
            {
                "id": "DEV-001",
                "depends_on": ["DES-001"],
                "implementation": "change app.py",
                "files_likely_touched": ["app.py"],
                "acceptance_criteria": ["works"],
                "preset": "backend_feature",
            },
        )
        claim = self.engine.claim_task("DEV-001", "Cursor")
        wt = self.repo / ".worktrees" / "DEV-001"
        git(self.repo, "worktree", "add", "-b", "feat/DEV-001", str(wt), claim["worktree_command"].split()[-1])
        (wt / "app.py").write_text("x=2\n", encoding="utf8")
        write_evidence(
            wt / "ev.json",
            {
                "task_id": "DEV-001",
                "actor": "Cursor",
                "criteria_checks": [{"criterion": "works", "status": "passed", "proof": "app.py"}],
                "skill_artifacts": {"summary": "missing required keys"},
            },
        )
        git(wt, "add", "app.py", "ev.json")
        git(wt, "commit", "-qm", "impl")
        with self.assertRaisesRegex(TaskPoolError, "required_evidence_keys|skill_artifacts"):
            TaskPoolEngine(wt).submit_task("DEV-001", "Cursor", "ev.json")

    def test_batch_next_and_lease_renew(self):
        init_git(self.repo)
        self.engine.init_project("Demo", participants=["Cursor", "OpenCode"], reviewer="OpenCode")
        self.engine.add_task(
            "OpenCode",
            {
                "id": "DES-002",
                "pool": "design",
                "target_doc": "a.md",
                "acceptance_criteria": ["a"],
                "implementation": "Write a.md",
            },
        )
        self.engine.add_task(
            "OpenCode",
            {
                "id": "DES-003",
                "pool": "design",
                "target_doc": "b.md",
                "acceptance_criteria": ["b"],
                "implementation": "Write b.md",
            },
        )
        batch = self.engine.batch_next(actor="Cursor")
        ids = [item["task_id"] for item in batch["batch"]]
        self.assertGreaterEqual(len(ids), 2)
        claim = self.engine.claim_task("DES-001", "Cursor")
        renewed = self.engine.renew_task("DES-001", "Cursor", lease_id=claim["lease_id"])
        self.assertEqual(renewed["status"], "renewed")
        self.assertEqual(renewed["lease_id"], claim["lease_id"])

    def test_staffing_falls_back_to_pm_when_no_independent_tester(self):
        init_git(self.repo, {"app.py": "x=1\n"})
        self.engine.init_project("Demo", participants=["Cursor", "CodeBuddy"], reviewer="CodeBuddy")
        human = self.engine.human_status()
        self.assertIn("PM", human["qa_fallback"])
        self.assertIn("用户", human["text"] + human["qa_fallback"])


if __name__ == "__main__":
    unittest.main()
