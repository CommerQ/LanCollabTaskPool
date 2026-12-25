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


class TakeoverTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.e = TaskPoolEngine(self.repo)
        self.write("app.py", "def refund(): return False")
        self.write("test_app.py", "def test_refund(): pass")
        self.write(
            "legacy.json",
            json.dumps(
                [{"id": "OLD-1", "status": "done", "acceptance_criteria": ["return funds", "record event"]}]
            ),
        )
        self.write("design.md", "- [x] refund fee\n")
        self.write("run.log", "1 passed\n")

    def write(self, name, data):
        file = self.repo / name
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_text(data, encoding="utf8")

    def seed(self, solo=False):
        self.e.init_project(
            "Store", mode="brownfield", participants=["Cursor"] if solo else ["Cursor", "Codex"]
        )
        scan = self.e.baseline_scan(kind="criteria")
        self.ids = [r["id"] for r in scan["items"] if not r["current"]]
        self.sid = scan["scan_id"]
        self.rid = self.e.baseline_reconcile(self.sid, "Cursor")["report_id"]

    def plan(self):
        return self.e.migrate_plan(self.rid, "Cursor")["plan_id"]

    def approve(self, pid):
        self.e.migrate_apply(pid, "Codex", "review", "checked implementation and gaps")
        self.e.migrate_apply(pid, "Cursor", "approve", "reviewed", "PM explicitly approved test plan")

    def test_scan_is_compact_cached_and_checkboxes_do_not_pass(self):
        self.write(".env", "SENSITIVE")
        self.write("node_modules/fake.js", "ignored")
        engine = self.e
        scan = engine.baseline_scan()
        self.assertEqual(scan["mode"], "brownfield")
        self.assertFalse(engine.config_path.exists())
        self.assertEqual(scan["criteria"], 3)
        self.assertEqual(scan["counts"]["code"], 1)
        self.assertEqual(scan["counts"]["test"], 1)
        self.assertNotIn(".env", engine._load_report(scan["scan_id"], "BASE")["files"])
        with patch("task_baseline.extract", side_effect=AssertionError):
            again = engine.baseline_scan("criteria", limit=1)
        self.assertTrue(again["cached"])
        self.assertEqual(again["next_offset"], 1)
        self.assertEqual(engine.baseline_reconcile(scan["scan_id"], "Cursor")["counts"], {"UNKNOWN": 3})
        self.write("design.md", "\n".join(f"- [x] requirement {i}" for i in range(1000)))
        big = engine.baseline_scan()
        self.assertEqual(big["criteria"], 1002)
        self.assertLess(len(json.dumps(big)), 450)

    def test_assessments_bound_to_artifacts_and_author(self):
        self.seed()
        e = self.e
        row = {"id": self.ids[0], "status": "VERIFIED", "reason": "verified current run"}
        for bad in [[], ["app.py"], ["test_app.py"], ["../run.log"], ["missing.log"]]:
            with self.assertRaises(TaskPoolError):
                e.baseline_reconcile(self.sid, "Cursor", [dict(row, evidence=bad)])
        report = e.baseline_reconcile(self.sid, "Cursor", [dict(row, evidence=["run.log", "app.py"])])
        rid = report["report_id"]
        with self.assertRaises(TaskPoolError):
            e.baseline_reconcile(self.sid, "Codex", previous=rid)
        second = e.baseline_reconcile(
            self.sid, "Cursor", [dict(row, id=self.ids[1], status="MISSING")], previous=rid
        )
        self.assertEqual(second["counts"]["VERIFIED"], 1)
        self.assertEqual(second["counts"]["MISSING"], 1)
        self.assertEqual(e.migrate_plan(second["report_id"], "Cursor")["new"], 1)
        self.assertEqual(e.project_summary()["done_count"], 0)
        self.write("run.log", "0 passed")
        with self.assertRaisesRegex(TaskPoolError, "Stale"):
            e.migrate_plan(rid, "Cursor")

    def test_mapping_splits_merges_dependencies_and_brownfield_gate(self):
        self.seed()
        e = self.e
        a, b, c = self.ids
        first = {"id": "DES-A", "pool": "design", "target_doc": "a.md", "criteria": [a, b]}
        last = {
            "id": "DES-B",
            "pool": "design",
            "target_doc": "b.md",
            "criteria": [b, c],
            "depends_on": ["DES-A"],
        }
        for bad in (
            [first],
            [dict(first, depends_on=["DES-B"]), last],
            [first, dict(last, target_doc="a.md")],
            [first, dict(last, depends_on=["DES-Z"])],
            [first, dict(last, status="done")],
            [dict(first, id="DEV-A", pool="dev"), last],
        ):
            with self.assertRaises(TaskPoolError):
                e.migrate_plan(self.rid, "Cursor", bad)
        plan = e.migrate_plan(self.rid, "Cursor", [last, first])
        self.assertEqual(e.project_summary()["open_count"], 1)
        pid = plan["plan_id"]
        self.approve(pid)
        self.assertEqual(e.migrate_apply(pid, "Cursor")["created"], 2)
        self.assertEqual(e.show_task("DES-B")["migration_refs"], [b, c])
        self.assertEqual(e.show_task("DES-B")["status"], "pending")
        self.assertEqual(e.show_task("DES-B")["depends_on"], ["DES-A"])
        self.assertEqual(e.migrate_apply(pid, "Cursor")["status"], "already_applied")
        new = e.baseline_reconcile(e.baseline_scan()["scan_id"], "Cursor")
        self.assertEqual(e.migrate_plan(new["report_id"], "Cursor")["new"], 0)

    def test_independent_review_confirmation_and_staleness(self):
        self.seed()
        pid = self.plan()
        apply = self.e.migrate_apply
        for args in [
            ("Cursor", "review", "self"),
            ("PM", "review", "skip"),
            ("Cursor", "approve", "ok", "yes"),
            ("Cursor", "apply"),
        ]:
            with self.assertRaises(TaskPoolError):
                apply(pid, *args)
        apply(pid, "Codex", "review", "checked")
        with self.assertRaises(TaskPoolError):
            apply(pid, "Cursor", "approve", "no decision")
        apply(pid, "Cursor", "approve", "review", "confirmed")
        apply(pid, "Codex", "reject", "issue")
        with self.assertRaises(TaskPoolError):
            apply(pid, "Cursor")
        self.approve(pid)
        self.write("app.py", "def refund(): return True")
        with self.assertRaisesRegex(TaskPoolError, "Stale"):
            apply(pid, "Cursor")
        self.assertEqual(self.e.project_summary()["open_count"], 1)

    def test_solo_pm_and_changed_preview(self):
        self.seed(solo=True)
        pid = self.plan()
        apply = self.e.migrate_apply
        with self.assertRaises(TaskPoolError):
            apply(pid, "Cursor")
        apply(pid, "Cursor", "approve", "PM checked", "explicit approval")
        self.write(f".lan-collab/migrations/{pid}/preview.md", "edited")
        with self.assertRaisesRegex(TaskPoolError, "changed"):
            apply(pid, "Cursor")

    def test_replay_applies_once(self):
        self.seed()
        pid = self.plan()
        self.approve(pid)
        e = self.e
        write = e._write_json

        def fail(path, data):
            if path == e.index_path:
                raise OSError("interrupted")
            write(path, data)

        with patch.object(e, "_write_json", side_effect=fail), self.assertRaises(OSError):
            e.migrate_apply(pid, "Cursor")
        self.assertTrue(e.journal.exists())
        fresh = TaskPoolEngine(self.repo)
        self.assertEqual(fresh.migrate_apply(pid, "Cursor")["status"], "already_applied")
        self.assertEqual(fresh.project_summary()["open_count"], 3)
        self.assertEqual(fresh.project_summary()["done_count"], 0)
        self.assertFalse(fresh.journal.exists())

    def test_long_and_repeated_checks_use_pinned_bounded_pages(self):
        self.write("design.md", "# A\n- [x] 相同\n- [x] 相同\n# B\n- [ ] 相同\n- [ ] " + "字" * 20000)
        s = self.e.baseline_scan("criteria")
        self.assertEqual(s["criteria"], 6)
        self.assertEqual(len({r["id"] for r in s["items"]}), 6)
        self.assertTrue(any(r.get("truncated") for r in s["items"]))
        self.assertLess(len(json.dumps(s, ensure_ascii=False)), 3500)
        with patch("task_baseline.inventory", side_effect=AssertionError):
            self.assertEqual(s["items"], self.e.baseline_scan("criteria", scan_id=s["scan_id"])["items"])

    def test_many_checks_split_and_preview_is_paged(self):
        self.write("design.md", "\n".join(f"- [ ] work {i}" for i in range(101)))
        self.seed()
        pid = self.plan()
        page = self.e.migrate_apply(pid, "Cursor", "inspect", limit=2)
        self.assertEqual(page["new"], 12)
        self.assertEqual(page["next_offset"], 2)
        self.assertIn("work 0", page["items"][0]["criterion"])
        self.assertEqual(self.e.project_summary()["open_count"], 1)
        rec = self.e.baseline_reconcile(self.sid, "Cursor")
        self.assertEqual(rec["counts"], {"UNKNOWN": 103})
        self.assertEqual(rec["current_counts"], {"UNKNOWN": 3})

    def test_apply_revalidates_pool_permissions_and_pm_binding(self):
        self.seed()
        pid = self.plan()
        self.e.migrate_apply(pid, "Codex", "review", "evidence checked")
        with (
            patch("task_migration.enforce_account", side_effect=TaskPoolError("account mismatch")),
            self.assertRaisesRegex(TaskPoolError, "account mismatch"),
        ):
            self.e.migrate_apply(pid, "Cursor", "approve", "PM reviewed", "explicit approval")
        with self.assertRaisesRegex(TaskPoolError, "PM confirmation"):
            self.e.migrate_apply(pid, "Cursor")
        self.approve(pid)
        self.e.claim_task("DES-AUDIT-001", "Cursor")
        with self.assertRaisesRegex(TaskPoolError, "Stale"):
            self.e.migrate_apply(pid, "Cursor")

    def test_cli(self):
        def cli(*args):
            return json.loads(
                subprocess.check_output(
                    [
                        sys.executable,
                        "-B",
                        "-X",
                        "utf8",
                        ROOT / "scripts/task_pool.py",
                        "--repo",
                        self.repo,
                        *args,
                    ],
                    encoding="utf8",
                    timeout=60,
                )
            )

        self.seed(solo=True)
        scan = cli("baseline", "scan")
        rec = cli("baseline", "reconcile", scan["scan_id"], "--actor", "Cursor")
        plan = cli("migrate", "plan", rec["report_id"], "--actor", "Cursor")
        cmd = ["migrate", "apply", plan["plan_id"], "--actor", "Cursor"]
        cli(*cmd, "--decision", "approve", "--notes", "test", "--pm-confirmation", "explicit approval")
        self.assertEqual(cli(*cmd)["created"], 2)
