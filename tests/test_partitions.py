import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from task_pool_core import TaskPoolEngine, TaskPoolError


def design(name, stage="M1"):
    return {
        "pool": "design",
        "id": "DES-" + name,
        "milestone_id": stage,
        "target_doc": name + ".md",
        "title": "Design " + name,
        "acceptance_criteria": ["check " + name],
        "implementation": "Write design " + name,
    }


class PartitionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.e = TaskPoolEngine(self.repo)

    def start(self, **settings):
        self.e.init_project("Demo", participants=["all"], task_storage=settings)

    def test_capacity_paging_repartition_and_unchanged_files(self):
        e = self.e
        self.start(max_tasks_per_file=2)
        for letter in "ABCDE":
            e.add_task("Codex", design(letter))
        e.add_task("Codex", design("F", "M2"))
        self.assertFalse((e.tasks_dir / "tasks.open.json").exists())
        self.assertEqual([len(e._read_json(e._part_path("M1", i))) for i in range(1, 4)], [2, 2, 1])
        page = e.list_tasks("M1", "design", offset=2, limit=2)
        self.assertEqual([t["id"] for t in page["tasks"]], ["DES-C", "DES-D"])
        self.assertEqual((page["total"], page["next_offset"]), (5, 4))
        self.assertIsNone(e.list_tasks("M1", offset=4)["next_offset"])
        with patch.object(e, "_write_json", wraps=e._write_json) as write:
            claim = e.claim_task("DES-C", "Cursor")
        self.assertEqual(
            {c.args[0] for c in write.call_args_list}, {e.journal, e.index_path, e._part_path("M1", 2)}
        )
        self.assertIn("check C", (self.repo / claim["task_doc"]).read_text("utf8"))
        before = e._load_state()[1]
        e.init_project("Demo", force=True, task_storage={"auto_partition": False})
        self.assertEqual(len(e._read_json(e._part_path("M1", 1))), 5)
        self.assertFalse(e._part_path("M1", 2).exists())
        self.assertEqual(e._load_state()[1], before)
        e.init_project("Demo", force=True, task_storage={"auto_partition": True, "max_tasks_per_file": 1})
        self.assertEqual(e._load_state()[1], before)
        self.assertTrue(e._part_path("M1", 5).exists())

    def test_light_queries_and_fail_closed_global_operations(self):
        e = self.e
        self.start()
        e.add_task("Codex", design("A"))
        e.add_task("Codex", design("B", "M2"))
        with patch.object(e, "_read_part", wraps=e._read_part) as read:
            self.assertEqual(e.get_status(summary=True)["open_count"], 3)
            self.assertEqual(e.list_tasks()["total"], 3)
            self.assertEqual(e.task_tree("DES-A")["root"], "DES-A")
            read.assert_not_called()
            self.assertEqual(e.show_task("DES-A")["title"], "Design A")
            self.assertEqual(read.call_count, 1)
            self.assertEqual(read.call_args.args[:2], ("M1", 1))
        e._part_path("M2", 1).unlink()
        with self.assertRaisesRegex(TaskPoolError, "partition"):
            e.claim_task("DES-A", "Cursor")
        self.assertEqual(e.show_task("DES-A")["status"], "pending")

    def test_recursive_tree_and_collision_do_not_overwrite_notes(self):
        e = self.e
        self.start(max_tasks_per_file=1)
        e.claim_task("DES-001", "Cursor")
        brief = e.queue_dir / "DES-B.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("local notes", encoding="utf8")
        children = [design(n, "M0") for n in "AB"]
        with self.assertRaisesRegex(TaskPoolError, "already exists"):
            e.split_task("DES-001", "Cursor", children)
        self.assertFalse(brief.with_name("DES-A.md").exists())
        self.assertEqual(brief.read_text("utf8"), "local notes")
        brief.unlink()
        e.split_task("DES-001", "Cursor", children)
        brief.write_text("human notes", encoding="utf8")
        e.claim_task("DES-A", "Cursor")
        e.split_task("DES-A", "Cursor", [design(n, "M0") for n in "CD"])
        nodes = e.task_tree("DES-001")["nodes"]
        self.assertEqual([n["depth"] for n in nodes], [0, 1, 2, 2, 1])
        self.assertEqual(len({n["task_doc"] for n in nodes}), 5)
        self.assertEqual(brief.read_text("utf8"), "human notes")

    def test_interrupted_split_recovers_briefs_index_and_partitions(self):
        e = self.e
        self.start(max_tasks_per_file=1)
        e.claim_task("DES-001", "Cursor")
        original = e._write_json

        def fail(path, data):
            if path == e._part_path("M0", 2):
                raise OSError("interruption")
            original(path, data)

        with patch.object(e, "_write_json", side_effect=fail), self.assertRaises(OSError):
            e.split_task("DES-001", "Cursor", [design(n, "M0") for n in "AB"])
        recovered = TaskPoolEngine(self.repo)
        self.assertEqual(recovered.project_summary()["open_count"], 3)
        self.assertFalse(e.journal.exists())
        for row in recovered._load_state()[1]:
            self.assertTrue((self.repo / row["task_doc"]).is_file())

    def test_invalid_settings_and_identifiers(self):
        for bad in [0, -1, True, 1.5]:
            with self.assertRaises(TaskPoolError):
                self.start(max_tasks_per_file=bad)
        self.start(auto_create_task_doc=False)
        self.assertNotIn("task_doc", self.e.show_task("DES-001"))
        for mid in ("../M0", "CON", "m0", None):
            with self.assertRaises(TaskPoolError):
                self.e.add_task("Codex", design("A", mid))
        self.assertEqual(self.e.list_tasks()["total"], 1)

    def test_compact_recommendations_and_legacy_rejection(self):
        self.start()
        e = self.e
        for letter in "ABC":
            e.add_task("Codex", design(letter))
        suggestions = e.get_status(recommend=True, limit=2, milestone_id="M1")
        self.assertEqual([row["task_id"] for row in suggestions["next"]], ["DES-A", "DES-B"])
        self.assertNotIn("coordination", suggestions)
        self.assertNotIn("milestone", suggestions)
        with self.assertRaises(TaskPoolError):
            e.get_status(verify_project=True, recommend=True, limit=1)
        legacy = e.tasks_dir / "tasks.open.json"
        legacy.write_text("[]", encoding="utf8")
        with self.assertRaisesRegex(TaskPoolError, "v4"):
            e.init_project("Demo", force=True)
        self.assertEqual(legacy.read_text("utf8"), "[]")

    def test_cli(self):
        def cli(*args):
            return json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", "-X", "utf8", ROOT / "scripts/task_pool.py", *args],
                    cwd=self.repo,
                    encoding="utf8",
                    timeout=60,
                )
            )

        config = self.repo / "settings.json"
        config.write_text(
            '{"participants":["Cursor"],"task_storage":{"max_tasks_per_file":1}}', encoding="utf8"
        )
        cli("init", "--project", "Demo", "--config", config)
        self.assertEqual(cli("status", "--summary")["milestones"]["M0"]["open_count"], 1)
        self.assertEqual(cli("list", "--milestone", "M0", "--limit", "1")["total"], 1)
        self.assertEqual(cli("show", "DES-001")["id"], "DES-001")
        self.assertEqual(cli("tree", "DES-001")["nodes"][0]["depth"], 0)
