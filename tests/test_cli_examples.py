"""Exercise the examples through the installed-style CLI, outside the skill folder."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "templates"


class ExamplesTest(unittest.TestCase):
    def test_participant_selection(self):
        for args, expected in [
            (["--participants", "cursor，OpenCode"], ["Cursor", "OpenCode"]),
            (["--participants", "Codex", "Cursor"], ["Codex", "Cursor"]),
            (["--participants", "workbuddy"], ["WorkBuddy"]),
        ]:
            with tempfile.TemporaryDirectory() as d:
                run = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-X",
                        "utf8",
                        ROOT / "scripts/task_pool.py",
                        "init",
                        "--project",
                        "Demo",
                        *args,
                    ],
                    cwd=d,
                    encoding="utf8",
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(json.loads(run.stdout)["participants"], expected)

    def test_cli_handoff(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "app"
            repo.mkdir()

            def run(*args, cwd=repo):
                result = subprocess.run(
                    args,
                    cwd=cwd,
                    capture_output=True,
                    encoding="utf8",
                    errors="replace",
                    timeout=60,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout

            def cli(*args, cwd=repo):
                return json.loads(
                    run(sys.executable, "-B", "-X", "utf8", ROOT / "scripts/task_pool.py", *args, cwd=cwd)
                )

            def git(*args, cwd=repo):
                return run(
                    "git",
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.org",
                    "-c",
                    "commit.gpgsign=false",
                    *args,
                    cwd=cwd,
                )

            def write(path, text):
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_text(text, encoding="utf8")

            git("init", "-b", "main")
            opts = json.loads((TEMPLATES / "init.example.json").read_text("utf8"))
            opts["verify_commands"]["backend_feature"] = [
                f'"{sys.executable}" -B -m unittest discover -s tests'
            ]
            write(repo / "opts.json", json.dumps(opts))
            cli("init", "--project", "Demo", "--config", "opts.json")
            self.assertEqual(cli("status", "--next")["next"][0]["actor"], "CodeBuddy")
            actor = ["--actor", "CodeBuddy"]
            reviewer = ["--actor", "Codex", "--notes", "Verified contract and evidence"]
            cli("claim", "DES-001", *actor)
            cli("add", *actor, "--file", TEMPLATES / "design-task.example.json")
            wbs = repo / "docs/architecture/overview.md"
            m1 = repo / "docs/architecture/M1-核心闭环.md"
            wbs.parent.mkdir(parents=True, exist_ok=True)
            previous = wbs.read_text("utf8") if wbs.exists() else "# overview\n"
            write(wbs, previous + "\nOrders API\n")
            write(m1, "# Create order\nPOST orders returns id\n")
            ev = json.loads((TEMPLATES / "evidence.design.example.json").read_text("utf8"))
            file = ".lan-collab/evidence/DES-001.json"
            write(repo / file, json.dumps(ev))
            cli("submit", "DES-001", *actor, "--evidence", file)
            cli("done", "DES-001", *reviewer)
            claim = cli("claim", "DES-002", *actor)
            shown = cli("show", "DES-002", "--brief")
            ev.update(
                task_id="DES-002",
                criteria_checks=[
                    {
                        "criterion": shown["acceptance_criteria"][0],
                        "status": "passed",
                        "proof": m1.relative_to(repo).as_posix(),
                    }
                ],
                skill_artifacts={
                    "doc_path": m1.relative_to(repo).as_posix(),
                    "api_contract_check": "M1 contract is ready",
                },
            )
            file = ".lan-collab/evidence/DES-002.json"
            write(repo / file, json.dumps(ev))
            cli("submit", "DES-002", *actor, "--evidence", file)
            cli("done", "DES-002", *reviewer)
            git("add", ".")
            git("commit", "-m", "design and governance")
            cli("add", "--actor", "Codex", "--file", TEMPLATES / "dev-task.example.json")
            claim = cli("claim", "DEV-001", "--actor", "Cursor")
            self.assertIn(".worktrees/DEV-001", claim["worktree_command"])
            wt = repo / ".worktrees" / "DEV-001"
            wt.parent.mkdir(exist_ok=True)
            git("worktree", "add", "-b", "feat/DEV-001", str(wt), claim["worktree_command"].split()[-1])
            write(wt / "src/order.py", "def create_order():\n    return 42\n")
            write(
                wt / "tests/test_order.py",
                "import unittest\nfrom src.order import create_order\nclass Order(unittest.TestCase):\n    def test_returns_id(self):\n        self.assertEqual(create_order(),42)\n",
            )
            report = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
                cwd=wt,
                capture_output=True,
                check=True,
            )
            write(wt / ".lan-collab/evidence/logs/DEV-001-pytest.log", report.stderr.decode())
            file = ".lan-collab/evidence/DEV-001.json"
            write(wt / file, (TEMPLATES / "evidence.template.json").read_text("utf8"))
            git("add", ".", cwd=wt)
            git("commit", "-m", "implement and test", cwd=wt)
            submitted = cli("submit", "DEV-001", "--actor", "Cursor", "--evidence", file, cwd=wt)
            git("merge", "--no-ff", "-m", "merge reviewed work", submitted["submitted_commit"])
            self.assertEqual(cli("done", "DEV-001", *reviewer)["spawned_task"], "QA-001")
            status = cli("status", "--milestone", "M1")["milestone"]
            self.assertEqual(status["design_frozen"], "1/1")
            self.assertEqual(status["dev_closed"], "1/1")
            self.assertEqual(status["qa_passed"], "0/1")
            self.assertEqual(status["verdict"], "IN_PROGRESS")

    def test_team_reflects_actual_participants(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "app"
            repo.mkdir()

            def run(*args, cwd=repo):
                result = subprocess.run(
                    args,
                    cwd=cwd,
                    capture_output=True,
                    encoding="utf8",
                    errors="replace",
                    timeout=60,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout

            def cli(*args):
                return json.loads(
                    run(sys.executable, "-B", "-X", "utf8", ROOT / "scripts/task_pool.py", *args)
                )

            run(
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "-c",
                "commit.gpgsign=false",
                "init",
                "-b",
                "main",
            )
            failed = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", ROOT / "scripts/task_pool.py", "team"],
                cwd=repo,
                capture_output=True,
                encoding="utf8",
                errors="replace",
                timeout=60,
                check=False,
            )
            self.assertEqual(failed.returncode, 1)
            self.assertIn("not initialized", json.loads(failed.stderr)["error"])

            cli(
                "init",
                "--project",
                "Demo",
                "--participants",
                "My IDE,Other Agent",
                "--reviewer",
                "Other Agent",
            )
            team = cli("team")
            self.assertEqual(team["status"], "ok")
            self.assertEqual(team["project"], "Demo")
            self.assertEqual(team["mode"], "greenfield")
            self.assertEqual(team["participants"], ["My IDE", "Other Agent"])
            self.assertEqual(team["roles"]["product"]["names"], ["PM"])
            self.assertEqual(team["roles"]["reviewer"]["names"], ["Other Agent"])
            self.assertTrue(team["roles"]["reviewer"]["can_merge_shared"])
            self.assertEqual(team["merge_owner"], ["Other Agent"])
            # Two-tool mode adds a PM-only QA approver role.
            self.assertEqual(team["roles"]["qa_reviewer"]["names"], ["PM"])
            self.assertIn("PM", team["pools"]["qa"]["approvers"])
            self.assertEqual(team["pools"]["design"]["approvers"], ["Other Agent"])
            for pool in ("design", "dev", "qa"):
                self.assertEqual(sorted(team["pools"][pool]["members"]), ["My IDE", "Other Agent", "PM"])
            blob = json.dumps(team)
            for brand in ("Codex", "Cursor", "CodeBuddy", "OpenCode", "WorkBuddy"):
                self.assertNotIn(brand, blob)

    def test_sibling_repos_keep_worktrees_inside_each_repo(self):
        """Two sibling projects keep worktrees inside each repository."""
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)

            def git_init(repo):
                subprocess.run(
                    [
                        "git",
                        "-c",
                        "user.name=Test",
                        "-c",
                        "user.email=test@example.org",
                        "init",
                        "-b",
                        "main",
                    ],
                    cwd=repo,
                    capture_output=True,
                    check=True,
                )
                result = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-X",
                        "utf8",
                        ROOT / "scripts/task_pool.py",
                        "init",
                        "--project",
                        "Demo",
                        "--participants",
                        "Codex,Cursor",
                    ],
                    cwd=repo,
                    capture_output=True,
                    encoding="utf8",
                    errors="replace",
                    timeout=60,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

            prefixes = {}
            for name in ("Alpha", "Beta"):
                repo = base / name
                repo.mkdir()
                git_init(repo)
                cfg = json.loads((repo / ".lan-collab/state/tasks.json").read_text("utf8"))
                prefixes[name] = cfg["workspace_policy"]["worktree_prefix"]

            self.assertEqual(prefixes["Alpha"], ".worktrees/")
            self.assertEqual(prefixes["Beta"], ".worktrees/")
            self.assertNotEqual(base / "Alpha" / ".worktrees", base / "Beta" / ".worktrees")
