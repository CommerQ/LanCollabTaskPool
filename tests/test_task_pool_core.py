import json
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from task_pool_core import TaskPoolEngine, TaskPoolError


def _run_git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


def _init_git_repo(repo: Path) -> None:
    """在给定路径初始化一个带初始 commit 的 git 仓库（供 worktree 与 L2 门禁使用）。"""
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "trunk", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test Runner"], check=True)
    (repo / "README.md").write_text("# test repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)


def _write_evidence_file(repo: Path, payload: dict, name: str = "evidence.json") -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _runs(preset):
    cfg = json.loads((Path(__file__).resolve().parents[1] / "templates/tasks.json").read_text("utf8"))
    return [
        {"stage": stage, "skill": name, "proof": f"verified {stage}/{name}"}
        for stage in ("plan", "analyze", "implement", "verify")
        for name in cfg["skill_presets"][preset][stage]
    ]


def _design_evidence(repo, actor="CodeBuddy"):
    TaskPoolEngine(repo).add_task(
        actor,
        {
            "id": "DES-002",
            "pool": "design",
            "milestone_id": "M1",
            "target_doc": "docs/architecture/M1-核心闭环.md",
            "depends_on": ["DES-001"],
            "acceptance_criteria": ["API contract"],
            "implementation": "Write the M1 API contract.",
        },
    )
    m1 = repo / "docs/architecture/M1-核心闭环.md"
    m1.parent.mkdir(parents=True, exist_ok=True)
    m1.write_text("# API contract\n", encoding="utf8")
    doc = "docs/architecture/overview.md"
    overview = repo / doc
    overview.parent.mkdir(parents=True, exist_ok=True)
    previous = overview.read_text("utf8") if overview.exists() else "# overview\n"
    overview.write_text(previous + "\nArchitecture and milestones\n", encoding="utf8")
    return {
        "task_id": "DES-001",
        "actor": actor,
        "criteria_checks": [
            {
                "criterion": "完成 docs/architecture/overview.md 总体架构与技术选型",
                "status": "passed",
                "proof": doc,
            },
            {
                "criterion": "创建 M1 阶段设计任务（如 DES-002）并明确接口契约范围",
                "status": "passed",
                "proof": "docs/architecture/M1-核心闭环.md",
            },
        ],
        "skill_artifacts": {"doc_path": doc, "api_contract_check": "ok"},
        "skill_runs": _runs("system_design"),
    }


def _commit(wt):
    _run_git(wt, "add", ".")
    _run_git(wt, "commit", "-qm", "feature and evidence")


def _dev_evidence(preset: str = "general_task") -> dict:
    artifacts = {"summary": "done"}
    if preset == "backend_feature":
        artifacts = {
            "impact_analysis": "analyzed via codegraph",
            "unit_test_log": ".lan-collab/evidence/logs/DEV-001-pytest.log",
        }
    return {
        "skill_runs": _runs(preset),
        "task_id": "DEV-001",
        "actor": "Cursor",
        "criteria_checks": [
            {"criterion": "实现核心功能", "status": "passed", "proof": "feature assertion passed"},
            {"criterion": "补充单元测试", "status": "passed", "proof": "unit assertion passed"},
        ],
        "skill_artifacts": artifacts,
    }


class TaskPoolCoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.repo = Path(self.tempdir.name)
        self.engine = TaskPoolEngine(self.repo)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_all_31_teams_have_an_executor_and_independent_review(self):
        from itertools import combinations

        from task_pool_core import PARTICIPANT_CHOICES

        for size in range(1, 6):
            for team in combinations(PARTICIPANT_CHOICES, size):
                with self.subTest(team=team):
                    root = self.repo / "-".join(team)
                    root.mkdir()
                    e = TaskPoolEngine(root)
                    result = e.init_project("Demo", participants=list(team))
                    cfg = e._read_json(e.config_path)
                    roles = result["role_members"]
                    self.assertEqual(roles["product"], ["PM"])
                    self.assertEqual(set().union(*roles.values()), set(team) | {"PM"})
                    for hints in cfg["routing_hints"].values():
                        self.assertTrue(set(hints) <= set(team))
                    self.assertEqual(roles["reviewer"], ["PM"] if size == 1 else [team[0]])
                    self.assertTrue(set(roles["developer"]) - set(roles["reviewer"]))
                    owner = e.get_status(recommend=True)["next"][0]["actor"]
                    self.assertNotIn(owner, roles["reviewer"])
                    self.assertIn(owner, team)
                    e.claim_task("DES-001", owner)

    def test_custom_participants_and_reviewer(self):
        e = self.engine
        team = ["My IDE", "开发助手", "Kiro", "my ide"]
        info = e.init_from_settings("Project", participants=team, reviewer="Kiro")
        self.assertEqual(info["participants"], team[:3])
        self.assertEqual(info["role_members"]["reviewer"], ["Kiro"])
        self.assertEqual(info["role_members"]["product"], ["PM"])
        self.assertIn(e.get_status(recommend=True)["next"][0]["actor"], team[:2])
        with self.assertRaisesRegex(TaskPoolError, "Unknown actor"):
            e.claim_task("DES-001", "Codex")
        e.claim_task("DES-001", "My IDE")
        self.assertEqual(e.get_status()["coordination"][0]["owner"], "My IDE")

    def test_single_agent_pm_approval_and_parallel_tasks(self):
        e = self.engine
        result = e.init_project("Solo", participants=["codebuddy", "PM", "CodeBuddy"])
        self.assertEqual(result["participants"], ["CodeBuddy"])
        with self.assertRaisesRegex(TaskPoolError, "Unknown actor"):
            e.claim_task("DES-001", "Cursor")
        e.claim_task("DES-001", "CodeBuddy")
        e.add_task(
            "CodeBuddy",
            {
                "pool": "design",
                "id": "DES-X",
                "target_doc": "x.md",
                "acceptance_criteria": ["x"],
                "implementation": "Write x.md",
            },
        )
        e.claim_task("DES-X", "CodeBuddy")
        self.assertEqual(e.get_status()["open_by_status"], {"in_progress": 2})
        _write_evidence_file(self.repo, _design_evidence(self.repo))
        self.assertEqual(e.submit_task("DES-001", "CodeBuddy", "evidence.json")["reviewers"], ["PM"])
        self.assertEqual(e.get_status(actor="PM")["next"][0]["action"], "review")
        with self.assertRaises(TaskPoolError):
            e.done_task("DES-001", "CodeBuddy", "self")
        self.assertEqual(e.done_task("DES-001", "PM", "Checked contract")["status"], "done")
        dev = {
            "id": "DEV-X",
            "depends_on": ["DES-001"],
            "files_likely_touched": ["x.py"],
            "acceptance_criteria": ["x"],
            "implementation": "Implement x.",
        }
        with self.assertRaisesRegex(TaskPoolError, "Independent QA"):
            e.add_task("PM", dict(dev, on_done_spawn={"id": "QA-X"}))
        e.add_task("PM", dev)
        self.assertIn("CodeBuddy", e.team()["roles"]["developer"]["names"])

    def test_selection_precedence_and_guarded_changes(self):
        e = self.engine
        prefs = self.repo / ".config/lan-collab-task-pool/participants.json"
        with patch.object(Path, "home", return_value=self.repo):
            self.assertEqual(e.init_from_settings("Demo")["status"], "needs_participants")
            self.assertFalse(e.tasks_dir.exists())
            for bad in ([], ["PM"], ["bad/name"], "Cursor"):
                with self.assertRaises(TaskPoolError):
                    e.init_from_settings("Demo", participants=bad)
            self.assertFalse(e.config_path.exists())
            e._write_json(prefs, {"participants": ["OpenCode"]})
            e.init_from_settings("Demo", mode="brownfield")
            e._write_json(prefs, {"participants": ["Cursor"]})
            self.assertEqual(e.get_status()["participants"], ["OpenCode"])
            before = e.index_path.read_bytes()
            e.init_from_settings(
                "Demo", mode="brownfield", actor="PM", force=True, participants=["Codex", "Cursor"]
            )
            self.assertEqual(before, e.index_path.read_bytes())
            self.assertEqual(e.get_status()["participants"], ["Codex", "Cursor"])
            e.claim_task("DES-AUDIT-001", "Cursor")
            with self.assertRaisesRegex(TaskPoolError, "active tasks"):
                e.init_from_settings(
                    "Demo", mode="brownfield", actor="PM", force=True, participants=["OpenCode"]
                )
            self.assertEqual(e.get_status()["participants"], ["Codex", "Cursor"])

    def test_greenfield_design_lifecycle(self):
        result = self.engine.init_project(
            "LanCollabTaskPool", participants=["all"], mode="greenfield", actor="Codex"
        )
        self.assertEqual(result["seed_task"], "DES-001")
        self.assertTrue((self.repo / "AGENTS.md").exists())
        self.assertTrue((self.repo / ".gitignore").read_text(encoding="utf-8").find(".lan-collab/state/") >= 0)

        claimed = self.engine.claim_task("DES-001", "CodeBuddy")
        self.assertEqual(claimed["status"], "in_progress")

        evidence = _design_evidence(self.repo)
        evidence_path = self.repo / "evidence.json"
        evidence_path.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")

        submitted = self.engine.submit_task("DES-001", "CodeBuddy", "evidence.json")
        self.assertEqual(submitted["status"], "in_review")

        finished = self.engine.done_task("DES-001", "Codex", "Review passed")
        self.assertEqual(finished["status"], "done")

        done = json.loads((self.repo / ".lan-collab/state/tasks.done.index.json").read_text(encoding="utf-8"))
        self.assertTrue(done["DES-001"]["frozen"])
        archive = self.repo / ".lan-collab/archive/done.M0.json"
        self.assertTrue(archive.exists())
        wbs = (self.repo / "docs/architecture/overview.md").read_text(encoding="utf-8")
        self.assertIn("Status: FROZEN", wbs)

    def test_brownfield_seed_and_duplicate_init_guard(self):
        self.engine.init_project("LanCollabTaskPool", participants=["all"], mode="brownfield")
        tasks = self.engine._load_state()[1]
        self.assertEqual(tasks[0]["id"], "DES-AUDIT-001")
        with self.assertRaises(TaskPoolError):
            self.engine.init_project("LanCollabTaskPool", participants=["all"], mode="brownfield")


class TaskPoolGuardTests(unittest.TestCase):
    """门禁负面用例：权限、粒度、依赖、重复 ID、验收清单对齐等拦截（无需 git）。"""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.repo = Path(self.tempdir.name)
        self.engine = TaskPoolEngine(self.repo)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_five_members_and_independent_design_review(self):
        e = self.engine
        e.init_project("Demo", roles={"reviewer": ["Codex"]})
        cfg = e._read_json(e.config_path)
        self.assertEqual(
            {n for r in cfg["roles"].values() for n in r["names"]},
            {"Codex", "PM", "Cursor", "CodeBuddy", "OpenCode", "WorkBuddy"},
        )
        old = e.index_path.read_bytes()
        self.assertEqual(e.get_status(recommend=True)["next"][0]["actor"], "CodeBuddy")
        self.assertEqual(e.get_status(recommend=True, actor="Codex")["next"], [])
        self.assertEqual(old, e.index_path.read_bytes())
        with self.assertRaisesRegex(TaskPoolError, "independent"):
            e.claim_task("DES-001", "Codex")
        e.init_project("Demo", force=True, roles={"reviewer": ["Codex", "Cursor"]})
        e.claim_task("DES-001", "Codex")

    def test_recursive_split_atomicity_and_prerequisites(self):
        e = self.engine
        e.init_project("Demo", participants=["all"])
        e.claim_task("DES-001", "CodeBuddy")

        def children(a, b):
            return [
                {
                    "id": "DES-" + n,
                    "target_doc": n + ".md",
                    "acceptance_criteria": ["check"],
                    "implementation": "Write " + n + ".md",
                }
                for n in (a, b)
            ]

        first = children("A", "B")
        old = e.index_path.read_bytes()
        for actor, items in [
            ("Cursor", first),
            ("CodeBuddy", children("A", "A")),
            ("CodeBuddy", [dict(first[0], depends_on=["DES-B"]), dict(first[1], depends_on=["DES-A"])]),
            ("CodeBuddy", [first[0], dict(first[1], pool="dev")]),
        ]:
            with self.assertRaises(TaskPoolError):
                e.split_task("DES-001", actor, items)
            self.assertEqual(old, e.index_path.read_bytes())
        e.split_task("DES-001", "CodeBuddy", first)
        with self.assertRaisesRegex(TaskPoolError, "required"):
            e.triage_task("DES-001", "PM", depends_on=[])
        with self.assertRaisesRegex(TaskPoolError, "unmet"):
            e.claim_task("DES-001", "Cursor")
        e.claim_task("DES-A", "Cursor")
        e.split_task("DES-A", "Cursor", children("A1", "A2"))
        self.assertEqual(
            [t["task_id"] for t in e.get_status(recommend=True)["next"]], ["DES-A1", "DES-A2", "DES-B"]
        )

    def test_archive_missing_and_snapshot_change(self):
        e = self.engine
        self._seed()
        self._submit()
        self.assertEqual(e.get_status(recommend=True, actor="Codex")["next"][0]["action"], "review")
        self._approve()
        cfg = e._read_json(e.config_path)
        cfg["workspace_policy"]["milestone_exit_commands"] = ["test"]
        e._write_json(e.config_path, cfg)

        def add_during_check(*args):
            e.add_task(
                "PM",
                {
                    "id": "DES-X",
                    "milestone_id": "M0",
                    "pool": "design",
                    "target_doc": "x.md",
                    "acceptance_criteria": ["a"],
                    "implementation": "Write x.md",
                },
            )
            return 0, ""

        with patch("task_status.verify_command", side_effect=add_during_check):
            result = e.get_status("M0")
        self.assertTrue(result["snapshot_changed"])
        self.assertEqual(result["milestone"]["verdict"], "IN_PROGRESS")
        (e.archive_dir / "done.M0.json").unlink()
        with patch("task_status.verify_command", return_value=(0, "")):
            self.assertEqual(e.get_status("M0")["milestone"]["invalid_completions"][0]["id"], "DES-001")

    def test_changed_dependency_unblocks_to_pending(self):
        e = self.engine
        self._seed()
        self._submit()
        self._approve()
        e.add_task(
            "PM",
            {
                "id": "DES-X",
                "pool": "design",
                "depends_on": ["DES-001"],
                "target_doc": "x.md",
                "acceptance_criteria": ["a"],
                "implementation": "Write x.md",
            },
        )
        e.claim_task("DES-X", "Cursor")
        e.block_task("DES-X", "Cursor", "update")
        e.reject_task("DES-001", "Codex", "change")
        self._submit()
        self._approve()
        e.unblock_task("DES-X", "PM")
        self.assertEqual(e._find_open_task(e._load_state()[1], "DES-X")["status"], "pending")

    def test_add_rejects_duplicate_id(self):
        self.engine.init_project(
            "LanCollabTaskPool", participants=["all"], mode="greenfield", actor="Codex"
        )
        payload = {
            "id": "DES-001",
            "pool": "design",
            "title": "dup",
            "acceptance_criteria": ["a"],
            "implementation": "dup",
        }
        with self.assertRaises(TaskPoolError) as cm:
            self.engine.add_task("Codex", payload)
        self.assertIn("Duplicate task ID", str(cm.exception))

    def test_add_dev_requires_frozen_design(self):
        self.engine.init_project(
            "LanCollabTaskPool", participants=["all"], mode="greenfield", actor="Codex"
        )
        payload = {
            "id": "DEV-001",
            "pool": "dev",
            "milestone_id": "M1",
            "depends_on": [],
            "scope": "M",
            "acceptance_criteria": ["a"],
            "title": "t",
            "implementation": "Implement t.",
        }
        with self.assertRaises(TaskPoolError) as cm:
            self.engine.add_task("Codex", payload)
        self.assertIn("DES-*", str(cm.exception))

    def test_claim_blocks_on_unmet_dependency(self):
        self.engine.init_project(
            "LanCollabTaskPool", participants=["all"], mode="greenfield", actor="Codex"
        )
        payload = {
            "id": "DEV-001",
            "pool": "dev",
            "milestone_id": "M1",
            "depends_on": ["DES-001", "DEV-999"],
            "scope": "M",
            "files_likely_touched": ["t.py"],
            "acceptance_criteria": ["a"],
            "title": "t",
            "implementation": "Implement t.",
        }
        self.engine.add_task("Codex", payload)
        with self.assertRaises(TaskPoolError) as cm:
            self.engine.claim_task("DEV-001", "Cursor")
        self.assertIn("unmet dependencies", str(cm.exception))

    def test_claim_requires_known_actor(self):
        self.engine.init_project(
            "LanCollabTaskPool", participants=["all"], mode="greenfield", actor="Codex"
        )
        with self.assertRaises(TaskPoolError) as cm:
            self.engine.claim_task("DES-001", "Nobody")
        self.assertIn("Unknown actor", str(cm.exception))

    def test_submit_rejects_criteria_count_mismatch(self):
        self.engine.init_project(
            "LanCollabTaskPool", participants=["all"], mode="greenfield", actor="Codex"
        )
        self.engine.claim_task("DES-001", "CodeBuddy")
        evidence = {
            "task_id": "DES-001",
            "actor": "CodeBuddy",
            "criteria_checks": [
                {"criterion": "c1", "status": "passed", "proof": "docs/architecture/overview.md"},
            ],
            "skill_artifacts": {
                "doc_path": "docs/architecture/overview.md",
                "api_contract_check": "ok",
            },
        }
        _write_evidence_file(self.repo, evidence)
        with self.assertRaises(TaskPoolError) as cm:
            self.engine.submit_task("DES-001", "CodeBuddy", "evidence.json")
        self.assertIn("criteria_checks count", str(cm.exception))

    def test_reclaim_expired_leases(self):
        self.engine.init_project(
            "LanCollabTaskPool", participants=["all"], mode="greenfield", actor="Codex"
        )
        self.engine.claim_task("DES-001", "CodeBuddy")
        open_path = self.engine._part_path("M0", 1)
        tasks = json.loads(open_path.read_text(encoding="utf-8"))
        tasks[0]["claimed_at"] = "2000-01-01T00:00:00Z"
        open_path.write_text(json.dumps(tasks, ensure_ascii=False), encoding="utf-8")

        res = self.engine.reclaim_expired_leases("Codex")
        self.assertEqual(res["count"], 1)

        tasks = json.loads(open_path.read_text(encoding="utf-8"))
        self.assertEqual(tasks[0]["status"], "pending")
        self.assertIsNone(tasks[0]["owner"])
        self.assertIsNone(tasks[0]["claimed_at"])

    def test_reclaim_expired_requires_reviewer(self):
        self.engine.init_project(
            "LanCollabTaskPool", participants=["all"], mode="greenfield", actor="Codex"
        )
        with self.assertRaises(TaskPoolError) as cm:
            self.engine.reclaim_expired_leases("Cursor")
        self.assertIn("reviewer", str(cm.exception))

    def _seed(self, **opts):
        if "roles" not in opts:
            opts["participants"] = ["all"]
        self.engine.init_project("Demo", **opts)
        self.engine.claim_task("DES-001", "CodeBuddy")
        evidence = _design_evidence(self.repo)
        _write_evidence_file(self.repo, evidence)
        return evidence

    def _submit(self):
        return self.engine.submit_task("DES-001", "CodeBuddy", "evidence.json")

    def _approve(self):
        return self.engine.done_task("DES-001", "Codex", "Reviewed the WBS")

    def test_irrelevant_settings_do_not_invalidate_review(self):
        self._seed(verify_commands={"system_design": ["git --version"]})
        e = self.engine

        def adjust_hints(*args):
            cfg = e._read_json(e.config_path)
            cfg["routing_hints"]["design"].reverse()
            e._write_json(e.config_path, cfg)
            return 0, ""

        with patch("task_pool_core.verify_command", side_effect=adjust_hints):
            self._submit()
        e.init_project(
            "Demo",
            force=True,
            verify_commands={"frontend_ui": ["npm test"]},
            milestone_exit_commands=["git --version"],
            skill_fallbacks={"playwright": "native"},
        )
        self.assertEqual(self._approve()["status"], "done")

    def test_changed_preset_blocks_review(self):
        self._seed()
        self._submit()
        self.engine.init_project("Demo", force=True, verify_commands={"system_design": ["git --version"]})
        with self.assertRaisesRegex(TaskPoolError, "Policy changed"):
            self._approve()

    def test_relevant_policy_changed_during_verification(self):
        self._seed(verify_commands={"system_design": ["git --version"]})

        def change(*args):
            self.engine.init_project("Demo", force=True, skill_fallbacks={"codegraph": "local inspection"})
            return 0, ""

        with (
            patch("task_pool_core.verify_command", side_effect=change),
            self.assertRaisesRegex(TaskPoolError, "changed during"),
        ):
            self._submit()

    def test_legacy_policy_snapshot_still_valid_for_identical_config(self):
        self._seed()
        self._submit()
        e = self.engine
        cfg, tasks, _ = e._load_state()
        task = e._find_open_task(tasks, "DES-001")
        self.assertTrue(task["review_policy"].startswith("v2:"))
        task["review_policy"] = e._policy_hash(cfg)
        e._save_state(tasks, {})
        self.assertEqual(self._approve()["status"], "done")

    def test_bound_pm_checks_real_account_and_rejects_mismatch(self):
        from task_storage import current_account

        e = self.engine
        e.init_project(
            "Demo", participants=["CodeBuddy"], actor="PM", actor_accounts={"PM": current_account()}
        )
        e.claim_task("DES-001", "CodeBuddy")
        _write_evidence_file(self.repo, _design_evidence(self.repo))
        self._submit()
        with patch("task_storage.current_account", return_value="different-user"):
            with self.assertRaisesRegex(TaskPoolError, "OS account mismatch"):
                e.done_task("DES-001", "PM", "ok")
            with self.assertRaisesRegex(TaskPoolError, "OS account mismatch"):
                e.init_project("Demo", actor="PM", force=True, actor_accounts={"PM": "different-user"})
            with self.assertRaisesRegex(TaskPoolError, "bound PM"):
                e.init_project("Demo", actor="CodeBuddy", force=True, participants=["CodeBuddy", "Other"])
        self.assertEqual(e.done_task("DES-001", "PM", "confirmed")["status"], "done")

    def test_second_process_waits_for_local_lock(self):
        from task_storage import file_lock

        script = """from pathlib import Path
import sys
from task_storage import file_lock, TaskPoolError
try:
    with file_lock(Path(sys.argv[1]), timeout=0.2):
        print('acquired')
except TaskPoolError as exc:
    print(exc)
"""

        def try_lock():
            return subprocess.run(
                [sys.executable, "-B", "-c", script, str(self.engine.lock_path)],
                cwd=self.engine.skill_root / "scripts",
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout

        with file_lock(self.engine.lock_path):
            self.assertIn("Timeout acquiring", try_lock())
        self.assertEqual(try_lock().strip(), "acquired")

    def test_network_lock_fails_before_writing_task_files(self):
        with (
            patch("task_storage.windows_remote", return_value=True),
            self.assertRaisesRegex(TaskPoolError, "network"),
        ):
            self.engine.init_project("Demo", participants=["Cursor"])
        self.assertFalse(self.engine.tasks_dir.exists())

    def test_identity_criteria_skill_order_missing_proof(self):
        import copy

        valid = self._seed()
        for name in ("task_id", "actor", "criterion", "stage", "proof", "fallback"):
            with self.subTest(name=name):
                ev = copy.deepcopy(valid)
                if name in ("task_id", "actor"):
                    ev[name] = "someone-else"
                elif name in ("criterion", "proof"):
                    ev["criteria_checks"][0][name] = "missing.md"
                else:
                    ev["skill_runs"][0][name] = "unapproved"
                _write_evidence_file(self.repo, ev)
                with self.assertRaises(TaskPoolError):
                    self._submit()
        self.assertEqual(self.engine.get_status()["open_by_status"], {"in_progress": 1, "pending": 1})

    def test_explicit_fallback_and_config(self):
        ev = self._seed(skill_fallbacks={"context7": "local docs"}, roles={"developer": ["D"]})
        ev["skill_runs"][1].update(fallback="local docs", reason="offline")
        _write_evidence_file(self.repo, ev)
        self._submit()
        self.assertEqual(
            self.engine._read_json(self.engine.config_path)["roles"]["developer"]["names"], ["D"]
        )
        overview = self.repo / "docs/architecture/overview.md"
        overview.parent.mkdir(parents=True, exist_ok=True)
        if not overview.exists():
            overview.write_text("# Demo overview\n", encoding="utf8")
        self.assertTrue(overview.is_file())

    def test_lease_independence_and_missing_target(self):
        self._seed(roles={"reviewer": ["CodeBuddy", "Codex"]})
        with self.assertRaisesRegex(TaskPoolError, "unexpired"):
            self.engine.release_task("DES-001", "Codex")
        self._submit()
        with self.assertRaisesRegex(TaskPoolError, "independent"):
            self.engine.done_task("DES-001", "CodeBuddy", "ok")
        (self.repo / "docs/architecture/overview.md").unlink()
        with self.assertRaisesRegex(TaskPoolError, "Missing"):
            self._approve()
        self.assertEqual(self.engine.get_status()["done_count"], 0)

    def test_design_reopen_and_dependency_rules(self):
        self._seed()
        payload = {
            "id": "DEV-001",
            "pool": "dev",
            "acceptance_criteria": ["a"],
            "depends_on": ["DES-001"],
            "files_likely_touched": ["a.py"],
            "implementation": "Implement a.",
        }
        self.engine.add_task("Codex", payload)
        with self.assertRaisesRegex(TaskPoolError, "DES-"):
            self.engine.triage_task("DEV-001", "PM", depends_on=[])
        with self.assertRaisesRegex(TaskPoolError, "Unknown preset"):
            self.engine.add_task("Codex", dict(payload, id="DEV-002", preset="backed_feature"))
        self._submit()
        self._approve()
        doc = self.repo / "docs/architecture/overview.md"
        doc.write_text(doc.read_text("utf8") + "\nmutation", encoding="utf8")
        _, _, done = self.engine._load_state()
        self.engine._require_frozen(done["DES-001"])
        self.engine.reject_task("DES-001", "Codex", "Review impact")
        self.assertIn("Status: DRAFT", doc.read_text("utf8"))
        with self.assertRaisesRegex(TaskPoolError, "unmet dependencies"):
            self.engine.claim_task("DEV-001", "Cursor")
        with self.assertRaisesRegex(TaskPoolError, "DES-"):
            self.engine.add_task(
                "Codex",
                dict(payload, id="DEV-002", depends_on=[], milestone_doc="docs/architecture/overview.md"),
            )

    def test_transaction_recovery_and_force_preserves_records(self):
        self._seed()
        self._submit()
        original = self.engine._write_json

        def interrupt(path, value):
            if path == self.engine.index_path:
                raise OSError("simulated crash")
            return original(path, value)

        with patch.object(self.engine, "_write_json", side_effect=interrupt), self.assertRaises(OSError):
            self._approve()
        self.assertTrue(self.engine.journal.exists())
        restarted = TaskPoolEngine(self.repo)
        self.assertEqual(restarted.get_status()["done_count"], 1)
        self.assertFalse(restarted.journal.exists())
        archived = restarted.show_task("DES-001")
        self.assertEqual(archived["status"], "done")
        self.assertFalse(restarted._part_path("M0", 1).exists())
        self.assertEqual(restarted.list_tasks("M0", include_done=True)["tasks"][0]["status"], "done")
        archived_brief = restarted.archive_dir / "queue" / "DES-001.md"
        self.assertFalse((self.repo / archived["task_doc"]).exists())
        archived_brief.write_text("retained notes", encoding="utf8")
        restarted.init_project("Demo", force=True)
        self.assertEqual(restarted.get_status()["open_count"], 1)
        self.assertEqual(len(restarted._read_json(restarted.archive_dir / "done.M0.json")), 1)
        restarted.reject_task("DES-001", "Codex", "update")
        self.assertEqual(restarted.get_status()["open_count"], 2)
        self.assertEqual(restarted.show_task("DES-001")["task_doc"], archived["task_doc"])
        self.assertEqual((self.repo / archived["task_doc"]).read_text("utf8"), "retained notes")

    def test_verification_unlocks_and_rechecks_owner(self):
        self._seed(verify_commands={"system_design": ["git --version"]})

        def concurrent_release(*args):
            TaskPoolEngine(self.repo).release_task("DES-001", "CodeBuddy")
            return 0, ""

        with (
            patch("task_pool_core.verify_command", side_effect=concurrent_release),
            self.assertRaisesRegex(TaskPoolError, "changed during"),
        ):
            self._submit()
        self.assertEqual(self.engine.get_status()["open_by_status"], {"pending": 2})

    def test_concurrent_claim(self):
        from concurrent.futures import ThreadPoolExecutor

        self.engine.init_project("Demo", roles={"architect": ["A", "B"]})

        def claim(actor):
            try:
                return self.engine.claim_task("DES-001", actor)["status"]
            except TaskPoolError:
                return "busy"

        with ThreadPoolExecutor(2) as workers:
            self.assertCountEqual(workers.map(claim, ["A", "B"]), ["busy", "in_progress"])

    def test_legacy_design_reopen(self):
        self._seed()
        self._submit()
        self._approve()
        doc = self.repo / "docs/architecture/overview.md"
        doc.write_text(
            "> **Status: FROZEN** | **Reviewer**: Codex | **Frozen_At**: old\n\n# overview\n", encoding="utf8"
        )
        archive = self.engine.archive_dir / "done.M0.json"
        entries = self.engine._read_json(archive)
        entries[0].pop("design_hashes")
        self.engine._write_json(archive, entries)
        self.engine.reject_task("DES-001", "Codex", "update")
        self.assertNotIn("FROZEN", doc.read_text("utf8"))
        self._submit()
        self._approve()
        self.assertEqual(self.engine.get_status("M0")["milestone"]["verdict"], "READY_TO_CLOSE")

    def test_timeout_keeps_task_in_progress(self):
        self._seed(
            verify_commands={"system_design": [f'"{sys.executable}" -c "import time;time.sleep(5)"']}
        )
        cfg = self.engine._read_json(self.engine.config_path)
        cfg["completeness_gate"]["verify_timeout_seconds"] = 0.2
        self.engine._write_json(self.engine.config_path, cfg)
        with self.assertRaisesRegex(TaskPoolError, "timed out"):
            self._submit()
        self.assertEqual(self.engine.get_status()["open_by_status"]["in_progress"], 1)

    def test_long_dependency_chain_and_reopened_design(self):
        tasks = [{"id": str(i), "depends_on": [str(i + 1)]} for i in range(1500)]
        self.assertEqual(self.engine._detect_dependency_cycles(tasks), [])
        index = {
            "QA-001": {"pool": "qa", "depends_on": ["DEV-001"]},
            "DEV-001": {"pool": "dev", "depends_on": ["DES-001"], "design_hashes": {"DES-001": "old"}},
        }
        with self.assertRaisesRegex(TaskPoolError, "DES-001"):
            self.engine._check_completions(["QA-001"], index, set())

    def test_detect_dependency_cycles(self):
        tasks = [
            {"id": "DEV-001", "depends_on": ["DEV-002"]},
            {"id": "DEV-002", "depends_on": ["DEV-001"]},
            {"id": "DEV-003", "depends_on": ["DEV-001"]},
        ]
        cycles = self.engine._detect_dependency_cycles(tasks)
        self.assertTrue(any("DEV-001" in c and "DEV-002" in c for c in cycles))

    def test_milestone_status_detects_dependency_cycle(self):
        self.engine.init_project(
            "LanCollabTaskPool", participants=["all"], mode="greenfield", actor="Codex"
        )
        self.engine.claim_task("DES-001", "CodeBuddy")
        _write_evidence_file(self.repo, _design_evidence(self.repo))
        self.engine.submit_task("DES-001", "CodeBuddy", "evidence.json")
        self.engine.done_task("DES-001", "Codex", "ok")

        self.engine.add_task(
            "Codex",
            {
                "id": "DEV-001",
                "pool": "dev",
                "milestone_id": "M1",
                "depends_on": ["DES-001", "DEV-002"],
                "scope": "M",
                "files_likely_touched": ["t1.py"],
                "acceptance_criteria": ["a"],
                "title": "t1",
                "implementation": "Implement t1.",
            },
        )
        self.engine.add_task(
            "Codex",
            {
                "id": "DEV-002",
                "pool": "dev",
                "milestone_id": "M2",
                "depends_on": ["DES-001", "DEV-001"],
                "scope": "M",
                "files_likely_touched": ["t2.py"],
                "acceptance_criteria": ["a"],
                "title": "t2",
                "implementation": "Implement t2.",
            },
        )

        status = self.engine.get_status(milestone_id="M1")
        self.assertTrue(status["milestone"]["dependency_cycles"])
        self.assertEqual(status["milestone"]["verdict"], "IN_PROGRESS")


class TaskPoolGitPipelineTests(unittest.TestCase):
    """Phase 3：greenfield/brownfield 全流程 + L2 Git 门禁（需要真实 git 仓库与 worktree）。"""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.base = Path(self.tempdir.name)
        self.repo = self.base / "main"
        _init_git_repo(self.repo)
        self.engine = TaskPoolEngine(self.repo)
        self._worktrees = []

    def tearDown(self):
        for wt in self._worktrees:
            _run_git(self.repo, "worktree", "remove", "--force", str(wt))
        _run_git(self.repo, "worktree", "prune")
        self.tempdir.cleanup()

    def _make_worktree(self, task_id):
        wt = self.base / f"wt-{task_id}-{uuid.uuid4().hex[:6]}"
        _run_git(self.repo, "worktree", "add", "-q", "-b", f"feat/{task_id}", str(wt))
        self._worktrees.append(wt)
        return wt

    def _prepare_dev_claim(
        self, preset="general_task", on_done_spawn=None, pair=False, files=None, milestone="M1"
    ):
        designer = "Cursor" if pair else "CodeBuddy"
        self.engine.init_project(
            "LanCollabTaskPool",
            participants=["Codex", "Cursor"] if pair else ["all"],
            verify_commands={
                "general_task": ["git diff --check"],
                "backend_feature": ["git deliberately-invalid-command"],
                "e2e_qa": ["git diff --check"],
            },
        )
        self.engine.claim_task("DES-001", designer)
        _write_evidence_file(self.repo, _design_evidence(self.repo, designer))
        self.engine.submit_task("DES-001", designer, "evidence.json")
        self.engine.done_task("DES-001", "Codex", "ok")
        dev = {
            "id": "DEV-001",
            "pool": "dev",
            "milestone_id": milestone,
            "milestone_title": "核心闭环",
            "depends_on": ["DES-001"],
            "scope": "M",
            "preset": preset,
            "acceptance_criteria": ["实现核心功能", "补充单元测试"],
            "title": "实现核心功能",
            "files_likely_touched": files or ["feature.py", "src/feature.py"],
            "implementation": "Implement the core feature and tests.",
        }
        if on_done_spawn is not None:
            dev["on_done_spawn"] = on_done_spawn
        self.engine.add_task("Codex", dev)
        if milestone == "M2":
            _commit(self.repo)
        self.engine.claim_task("DEV-001", "Cursor")

    def test_parallel_reservations_and_unplanned_changes(self):
        from concurrent.futures import ThreadPoolExecutor

        e = self.engine
        self._prepare_dev_claim(files=["base.py"])

        def add(tid, paths):
            e.add_task(
                "PM",
                {
                    "id": tid,
                    "depends_on": ["DES-001"],
                    "milestone_id": "M2" if tid == "DEV-B" else "M1",
                    "files_likely_touched": paths,
                    "acceptance_criteria": ["a"],
                    "implementation": "Touch declared paths only.",
                },
            )

        add("DEV-A", ["Src"])
        add("DEV-B", ["src\\feature.py"])
        add("DEV-UNKNOWN", ["legacy.py"])
        _, tasks, index = e._load_state()
        for task in tasks:
            if task["id"] == "DEV-UNKNOWN":
                task["files_likely_touched"] = []
        e._save_state(tasks, index)

        def attempt(tid, actor):
            try:
                e.claim_task(tid, actor)
            except TaskPoolError as exc:
                self.assertIn("Write conflict", str(exc))
                return None
            return tid, actor

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(attempt, ["DEV-A", "DEV-B"], ["OpenCode", "CodeBuddy"]))
        winners = [v for v in results if v]
        self.assertEqual(len(winners), 1)
        winner, actor = winners[0]
        other = "DEV-A" if winner == "DEV-B" else "DEV-B"
        e.block_task(winner, actor, "contract issue")
        status = e.get_status(recommend=True, pool="dev")
        self.assertEqual(status["next"], [])
        self.assertEqual({t["task_id"] for t in status["skipped"]}, {other, "DEV-UNKNOWN"})
        self.assertIn("contract issue", [t.get("blocked_reason") for t in e.get_status()["coordination"]])
        with self.assertRaisesRegex(TaskPoolError, "Write conflict"):
            e.claim_task(other, "Cursor")
        e.triage_task(other, "PM", files=["unrelated.py"])
        e.claim_task(other, "OpenCode")
        wt = self._make_worktree("DEV-001")
        (wt / "unrelated.py").write_text("x=1\n")
        _write_evidence_file(wt, _dev_evidence(), "ev.json")
        _commit(wt)
        with self.assertRaisesRegex(TaskPoolError, "outside reserved paths"):
            e.submit_task("DEV-001", "Cursor", "ev.json", str(wt))

    def test_project_regression_gate(self):
        e = self.engine
        self._prepare_dev_claim(files=["producer.py"], milestone="M2")

        def deliver(tid, actor, file, source):
            wt = self._make_worktree(tid)
            (wt / file).write_text(source)
            ev = _dev_evidence()
            ev.update(task_id=tid, actor=actor)
            proof = tid + ".json"
            _write_evidence_file(wt, ev, proof)
            _commit(wt)
            result = e.submit_task(tid, actor, proof, str(wt))
            _run_git(self.repo, "merge", "--ff-only", result["submitted_commit"])
            e.done_task(tid, "Codex", "Reviewed")

        deliver("DEV-001", "Cursor", "producer.py", "value = 42\n")

        def milestone():
            return e.get_status("M2")["milestone"]

        self.assertEqual(milestone()["integration"]["status"], "NOT_CONFIGURED")
        self.assertEqual(milestone()["verdict"], "IN_PROGRESS")
        command = f'"{sys.executable}" -B -c "import producer, consumer; assert producer.value == consumer.expected"'
        e.init_project("LanCollabTaskPool", force=True, milestone_exit_commands=[command])

        def consume(tid, expected):
            e.add_task(
                "PM",
                {
                    "id": tid,
                    "milestone_id": "M2",
                    "depends_on": ["DES-001", "DEV-001"],
                    "preset": "general_task",
                    "files_likely_touched": ["consumer.py"],
                    "acceptance_criteria": ["实现核心功能", "补充单元测试"],
                    "implementation": "Implement the consumer.",
                },
            )
            e.claim_task(tid, "OpenCode")
            self.assertEqual(milestone()["integration"]["status"], "WAITING_FOR_TASKS")
            deliver(tid, "OpenCode", "consumer.py", f"expected = {expected}\n")

        def verify_cli(code):
            cp = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    e.skill_root / "scripts/task_pool.py",
                    "status",
                    "--verify-project",
                ],
                cwd=self.repo,
                encoding="utf8",
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(cp.returncode, code, cp.stderr + cp.stdout[:300])
            return json.loads(cp.stdout)["project_check"]

        consume("DEV-002", 41)
        self.assertEqual(verify_cli(1)["integration"]["status"], "FAILED")
        failed = milestone()
        self.assertEqual(failed["dev_closed"], "2/2")
        self.assertEqual(failed["verdict"], "IN_PROGRESS")
        self.assertIn("AssertionError", failed["exit_commands"][0]["output_tail"])
        consume("DEV-003", 42)
        self.assertEqual(milestone()["verdict"], "READY_TO_CLOSE")
        all_tasks = e.get_status(verify_project=True)["project_check"]
        self.assertEqual(all_tasks["integration"]["status"], "PASSED")
        self.assertEqual(all_tasks["verdict"], "IN_PROGRESS")  # M1 is still open.
        self.assertEqual(verify_cli(1)["integration"]["status"], "PASSED")
        with self.assertRaises(TaskPoolError):
            e.get_status("M2", verify_project=True)
        e.claim_task("DES-002", "CodeBuddy")
        doc = "docs/architecture/M1-核心闭环.md"
        evidence = {
            "actor": "CodeBuddy",
            "task_id": "DES-002",
            "skill_runs": _runs("system_design"),
            "criteria_checks": [{"criterion": "API contract", "status": "passed", "proof": doc}],
            "skill_artifacts": {"doc_path": doc, "api_contract_check": "ok"},
        }
        _write_evidence_file(self.repo, evidence, ".lan-collab/evidence/design2.json")
        e.submit_task("DES-002", "CodeBuddy", ".lan-collab/evidence/design2.json")
        e.done_task("DES-002", "Codex", "Reviewed contract")
        _run_git(self.repo, "add", "docs/architecture")
        _run_git(self.repo, "commit", "-qm", "freeze M1 contract")
        self.assertEqual(verify_cli(0)["verdict"], "READY_TO_CLOSE")
        with patch(
            "task_status.verify_command",
            side_effect=lambda *args: (
                _run_git(self.repo, "commit", "--allow-empty", "-m", "concurrent update").returncode,
                "",
            ),
        ):
            self.assertEqual(milestone()["integration"]["status"], "STALE")
        (self.repo / "producer.py").write_text("value=43\n")
        self.assertEqual(milestone()["integration"]["status"], "FAILED")

    def test_one_tool_can_own_design_and_dev_concurrently(self):
        e = self.engine
        e.init_project("Demo", participants=["CodeBuddy"])
        e.claim_task("DES-001", "CodeBuddy")
        _write_evidence_file(self.repo, _design_evidence(self.repo))
        e.submit_task("DES-001", "CodeBuddy", "evidence.json")
        e.done_task("DES-001", "PM", "Approve the design")
        e.claim_task("DES-002", "CodeBuddy")
        e.add_task(
            "PM",
            {
                "id": "DEV-A",
                "depends_on": ["DES-001"],
                "files_likely_touched": ["a.py"],
                "acceptance_criteria": ["test"],
                "implementation": "Implement DEV-A.",
            },
        )
        e.claim_task("DEV-A", "CodeBuddy")
        self.assertEqual(e.get_status()["open_by_status"], {"in_progress": 2})

    def test_dev_reapproval_invalidates_downstream_claim(self):
        self._prepare_dev_claim(files=["backend.py"])
        e = self.engine
        wt = self._make_worktree("DEV-001")
        src = wt / "backend.py"
        _write_evidence_file(wt, _dev_evidence(), "dev.json")

        def approve(version):
            src.write_text(f"def version(): return {version}\n")
            _commit(wt)
            result = e.submit_task("DEV-001", "Cursor", "dev.json", str(wt))
            _run_git(self.repo, "merge", "--ff-only", result["submitted_commit"])
            e.done_task("DEV-001", "Codex", "Reviewed API")

        approve(1)
        e.add_task(
            "PM",
            {
                "id": "DEV-002",
                "files_likely_touched": ["ui.py"],
                "depends_on": ["DES-001", "DEV-001"],
                "acceptance_criteria": ["UI"],
                "implementation": "Implement the UI.",
            },
        )
        e.claim_task("DEV-002", "OpenCode")
        e.reject_task("DEV-001", "Codex", "new contract")
        approve(2)
        with self.assertRaisesRegex(TaskPoolError, "Upstream completion"):
            e.submit_task("DEV-002", "OpenCode", "dev2.json")
        e.release_task("DEV-002", "OpenCode")
        self.assertEqual(e.claim_task("DEV-002", "OpenCode")["lease_version"], 2)

    def test_same_actor_old_lease_and_worktree(self):
        self._prepare_dev_claim()
        e = self.engine
        old = e._find_open_task(e._load_state()[1], "DEV-001")["lease_id"]
        wt = self._make_worktree("DEV-001")
        e.release_task("DEV-001", "Cursor")
        new = e.claim_task("DEV-001", "Cursor")
        self.assertNotEqual(old, new["lease_id"])
        self.assertIn("feat/DEV-001.r2", new["worktree_command"])
        with self.assertRaisesRegex(TaskPoolError, "lease"):
            e.submit_task("DEV-001", "Cursor", "ev.json", str(wt), lease_id=old)
        with self.assertRaisesRegex(TaskPoolError, "lease"):
            e.release_task("DEV-001", "Cursor")
        with self.assertRaisesRegex(TaskPoolError, "branch"):
            e.submit_task("DEV-001", "Cursor", "ev.json", str(wt), lease_id=new["lease_id"])
        e.release_task("DEV-001", "Cursor", lease_id=new["lease_id"])

    def test_dev_split_recommendation(self):
        self._prepare_dev_claim()
        e = self.engine
        children = e._read_json(e.skill_root / "templates/split.example.json")
        e.split_task("DEV-001", "Cursor", children)
        result = e.get_status(recommend=True, pool="dev")
        self.assertEqual(
            [(t["task_id"], t["actor"]) for t in result["next"]],
            [("DEV-001-API", "OpenCode"), ("DEV-001-UI", "Cursor")],
        )
        with self.assertRaisesRegex(TaskPoolError, "required"):
            e.triage_task("DEV-001-API", "PM", depends_on=[])
        self.assertEqual(e.get_status(recommend=True, actor="WorkBuddy")["next"], [])

    def test_dev_full_pipeline_with_worktree(self):
        self._verify_pipeline(pair=False)

    def test_two_tools_pm_reviews_qa(self):
        self._verify_pipeline(pair=True)

    def _verify_pipeline(self, pair):
        tester = "Codex" if pair else "WorkBuddy"
        spawn = {
            "id": "QA-001",
            "pool": "qa",
            "scope": "S",
            "title": "E2E 回归验收",
            "preset": "e2e_qa",
            "acceptance_criteria": ["验证端到端流程"],
        }
        self._prepare_dev_claim(on_done_spawn=spawn, pair=pair)
        wt = self._make_worktree("DEV-001")
        (wt / "src").mkdir(exist_ok=True)
        (wt / "src" / "feature.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        _run_git(wt, "add", "src/feature.py")

        _write_evidence_file(wt, _dev_evidence(), "dev_evidence.json")
        _commit(wt)
        submitted = self.engine.submit_task("DEV-001", "Cursor", "dev_evidence.json", worktree_dir=str(wt))
        self.assertEqual(submitted["status"], "in_review")

        with self.assertRaisesRegex(TaskPoolError, "ancestor"):
            self.engine.done_task("DEV-001", "Codex", "ok")
        self.assertEqual(self.engine.get_status()["open_count"], 2)
        pending_merge = self.engine.watch("Codex")
        self.assertTrue(any(item["action"] == "merge" and item["task_id"] == "DEV-001" for item in pending_merge["ready"]))
        _run_git(self.repo, "merge", "--ff-only", submitted["submitted_commit"])
        ready_review = self.engine.watch("Codex")
        self.assertTrue(any(item["action"] == "review" and item["task_id"] == "DEV-001" for item in ready_review["ready"]))
        done = self.engine.done_task("DEV-001", "Codex", "ok")
        self.assertEqual(done["spawned_task"], "QA-001")

        open_tasks = self.engine._load_state()[1]
        qa = next(t for t in open_tasks if t["id"] == "QA-001")
        self.assertEqual(qa["pool"], "qa")
        self.assertTrue((self.repo / qa["task_doc"]).is_file())
        self.assertEqual(qa["depends_on"], ["DEV-001"])
        self.assertEqual(qa["status"], "pending")
        with self.assertRaisesRegex(TaskPoolError, "own"):
            self.engine.claim_task("QA-001", "Cursor")
        suggestion = self.engine.get_status(recommend=True, pool="qa")["next"][0]
        self.assertEqual(suggestion["actor"], tester)
        self.assertNotEqual(suggestion["actor"], "Cursor")
        if not pair:
            self.assertIn(suggestion["actor"], {"WorkBuddy", "CodeBuddy", "OpenCode"})
        self.engine.claim_task("QA-001", tester)
        qa_wt = self._make_worktree("QA-001")
        evidence = {
            "actor": tester,
            "task_id": "QA-001",
            "skill_runs": _runs("e2e_qa"),
            "criteria_checks": [
                {"criterion": "验证端到端流程", "status": "passed", "proof": "UI assertion passed"}
            ],
            "skill_artifacts": {
                "playwright_report": "report.log",
                "console_error_check": "clean",
                "screenshot_path": "ui.png",
            },
        }
        _write_evidence_file(qa_wt, evidence, "qa.json")
        (qa_wt / "ui.png").write_bytes(b"sample")
        with self.assertRaisesRegex(TaskPoolError, "report.log"):
            self.engine.submit_task("QA-001", tester, "qa.json", str(qa_wt))
        (qa_wt / "report.log").write_text("passed")
        _commit(qa_wt)
        submitted = TaskPoolEngine(qa_wt).submit_task("QA-001", tester, "qa.json")
        _run_git(self.repo, "merge", "--ff-only", submitted["submitted_commit"])
        with self.assertRaisesRegex(TaskPoolError, "independent"):
            self.engine.done_task("QA-001", tester, "ok")
        with self.assertRaisesRegex(TaskPoolError, "own"):
            self.engine.done_task("QA-001", "Cursor", "ok")
        with self.assertRaisesRegex(TaskPoolError, "independent"):
            self.engine.reject_task("QA-001", "Cursor", "reject")
        if pair:
            self.assertEqual(submitted["reviewers"], ["PM"])
        self.engine.done_task("QA-001", "PM" if pair else "Codex", "reviewed")
        status = self.engine.get_status("M1")["milestone"]
        self.assertEqual(status["qa_passed"], "1/1")
        self.assertEqual(status["verdict"], "IN_PROGRESS")  # M1 design is still pending

    def test_worktree_selection_and_uncommitted_todo(self):
        self._prepare_dev_claim()
        wt = self._make_worktree("DEV-001")
        _write_evidence_file(self.repo, {"stale": True}, "ev.json")
        _write_evidence_file(wt, _dev_evidence(), "ev.json")
        (wt / "feature.py").write_text("v=1\n")
        _commit(wt)
        with self.assertRaisesRegex(TaskPoolError, "separate linked"):
            self.engine.submit_task("DEV-001", "Cursor", "ev.json", str(self.repo))
        (wt / "feature.py").write_text("v=2\n# TODO: pending\n")
        with self.assertRaisesRegex(TaskPoolError, "Forbidden incomplete marker"):
            self.engine.submit_task("DEV-001", "Cursor", "ev.json", str(wt))
        _run_git(wt, "restore", "feature.py")
        with self.assertRaisesRegex(TaskPoolError, "cannot be skipped"):
            self.engine.submit_task("DEV-001", "Cursor", "ev.json", str(wt), True)
        result = TaskPoolEngine(wt).submit_task("DEV-001", "Cursor", "ev.json")
        self.assertEqual(result["status"], "in_review")

    def test_syntax_aware_substantive_change(self):
        from task_checks import source_signature

        for name, a, b in [
            ("a.py", "value = (1 + 2)", "\n# noise\nvalue=1+2\n"),
            ("a.js", "const n=42;", "/* first\n second */ const n = 42; // trailing"),
            ("a.css", "a{width:2px}", "a { width: 2px }"),
            ("a.sql", "select id", "-- comment\nselect   id"),
            ("a.html", "<p>ok</p>", "<!-- more\nwords -->\n<p>ok</p>"),
        ]:
            with self.subTest(name=name):
                self.assertEqual(source_signature(name, a), source_signature(name, b))
        for name, a, b in [
            ("a.py", "s = 'a b'", "s='ab'"),
            ("a.py", "if x:\n    a()\nb()", "if x:\n    a()\n    b()"),
            ("a.js", "url = 'http://a'", "url = 'http://b'"),
            ("a.py", "*a, b = values", "*x, b = values"),
        ]:
            with self.subTest(name=name):
                self.assertNotEqual(source_signature(name, a), source_signature(name, b))

    def test_real_git_format_only_diff_rejected(self):
        (self.repo / "feature.py").write_text("value = 1 + 2\n")
        _commit(self.repo)
        self._prepare_dev_claim()
        wt = self._make_worktree("DEV-001")
        (wt / "feature.py").write_text("# changed formatting\nvalue=(1+2)\n\n")
        _write_evidence_file(wt, _dev_evidence(), "ev.json")
        _commit(wt)
        with self.assertRaisesRegex(TaskPoolError, "substantive"):
            self.engine.submit_task("DEV-001", "Cursor", "ev.json", str(wt))
        (wt / "feature.py").write_text("value = 1 + 3\n")
        _commit(wt)
        self.assertEqual(
            self.engine.submit_task("DEV-001", "Cursor", "ev.json", str(wt))["status"], "in_review"
        )

    def test_comment_only(self):
        self._prepare_dev_claim()
        wt = self._make_worktree("DEV-001")
        _write_evidence_file(wt, _dev_evidence(), "ev.json")
        (wt / "feature.py").write_text("   # comment only\n")
        _commit(wt)
        with self.assertRaisesRegex(TaskPoolError, "substantive"):
            self.engine.submit_task("DEV-001", "Cursor", "ev.json", str(wt))

    def test_submit_rejects_todo_marker(self):
        self._prepare_dev_claim()
        wt = self._make_worktree("DEV-001")
        readme = wt / "README.md"
        readme.write_text(readme.read_text(encoding="utf-8") + "\n# TODO: finish\n", encoding="utf-8")

        _write_evidence_file(wt, _dev_evidence(), "dev_evidence.json")
        _commit(wt)
        with self.assertRaises(TaskPoolError) as cm:
            self.engine.submit_task("DEV-001", "Cursor", "dev_evidence.json", worktree_dir=str(wt))
        self.assertIn("Forbidden incomplete marker", str(cm.exception))

    def test_submit_rejects_docs_only_diff(self):
        self._prepare_dev_claim()
        wt = self._make_worktree("DEV-001")
        (wt / "docs").mkdir(exist_ok=True)
        (wt / "docs" / "note.md").write_text("# note\n", encoding="utf-8")
        _run_git(wt, "add", "docs/note.md")

        _write_evidence_file(wt, _dev_evidence(), "dev_evidence.json")
        _commit(wt)
        with self.assertRaises(TaskPoolError) as cm:
            self.engine.submit_task("DEV-001", "Cursor", "dev_evidence.json", worktree_dir=str(wt))
        self.assertIn("no non-doc source code changes", str(cm.exception))

    def test_submit_rejects_branch_modifying_task_json(self):
        self._prepare_dev_claim()
        wt = self._make_worktree("DEV-001")
        tj = wt / ".lan-collab" / "state" / "tasks.index.json"
        tj.parent.mkdir(parents=True, exist_ok=True)
        tj.write_text("[]\n", encoding="utf-8")
        _run_git(wt, "add", "-f", ".lan-collab/state/tasks.index.json")

        _write_evidence_file(wt, _dev_evidence(), "dev_evidence.json")
        _commit(wt)
        with self.assertRaises(TaskPoolError) as cm:
            self.engine.submit_task("DEV-001", "Cursor", "dev_evidence.json", worktree_dir=str(wt))
        self.assertIn("SSOT task state files", str(cm.exception))

    def test_submit_rejects_verify_cmd_failure(self):
        self._prepare_dev_claim(preset="backend_feature")
        wt = self._make_worktree("DEV-001")
        (wt / "src").mkdir(exist_ok=True)
        (wt / "src" / "feature.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        _run_git(wt, "add", "src/feature.py")
        log_dir = wt / ".lan-collab" / "evidence" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "DEV-001-pytest.log").write_text("log\n", encoding="utf-8")

        _write_evidence_file(wt, _dev_evidence(preset="backend_feature"), "dev_evidence.json")
        _commit(wt)
        with self.assertRaises(TaskPoolError) as cm:
            self.engine.submit_task("DEV-001", "Cursor", "dev_evidence.json", worktree_dir=str(wt))
        self.assertIn("Verification command failed", str(cm.exception))

    def test_brownfield_full_pipeline(self):
        self.engine.init_project(
            "LanCollabTaskPool", participants=["all"], mode="brownfield", actor="Codex"
        )
        self.engine.claim_task("DES-AUDIT-001", "CodeBuddy")
        evidence = {
            "task_id": "DES-AUDIT-001",
            "actor": "CodeBuddy",
            "criteria_checks": [
                {
                    "criterion": "c1",
                    "status": "passed",
                    "proof": "docs/architecture/M0-audit.md",
                },
                {"criterion": "c2", "status": "passed", "proof": "ok"},
                {"criterion": "c3", "status": "passed", "proof": "ok"},
            ],
            "skill_artifacts": {
                "doc_path": "docs/architecture/M0-audit.md",
                "legacy_dependency_map": "map",
                "high_risk_files": "files",
            },
        }
        for check, expected in zip(
            evidence["criteria_checks"],
            self.engine._load_state()[1][0]["acceptance_criteria"],
        ):
            check["criterion"] = expected
        evidence["skill_runs"] = _runs("brownfield_audit")
        audit = self.repo / evidence["skill_artifacts"]["doc_path"]
        audit.parent.mkdir(parents=True, exist_ok=True)
        previous = audit.read_text("utf8") if audit.exists() else "# audit\n"
        audit.write_text(previous + "\nCall graph and findings\n", encoding="utf8")
        _write_evidence_file(self.repo, evidence)
        self.engine.submit_task("DES-AUDIT-001", "CodeBuddy", "evidence.json")
        done = self.engine.done_task("DES-AUDIT-001", "Codex", "ok")
        self.assertEqual(done["status"], "done")

        m0 = self.repo / "docs/architecture/M0-audit.md"
        with self.assertRaisesRegex(TaskPoolError, "milestone design"):
            self.engine.add_task(
                "PM",
                {
                    "id": "DEV-X",
                    "depends_on": ["DES-AUDIT-001"],
                    "acceptance_criteria": ["a"],
                    "implementation": "Implement DEV-X.",
                },
            )
        self.assertTrue(m0.exists())
        self.assertIn("Status: FROZEN", m0.read_text(encoding="utf-8"))

        status = self.engine.get_status(milestone_id="M0")
        self.assertEqual(status["milestone"]["verdict"], "READY_TO_CLOSE")


if __name__ == "__main__":
    unittest.main()
