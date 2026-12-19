import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import agent_detection as detection
import install_skill as installer


class InstallerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        self.home = home
        self.paths = installer.locations(home)
        self.first = self.paths["shared"]

    def test_install_check_uninstall(self):
        targets = {"shared": self.first}
        installer.deploy("install", targets)
        installer.deploy("update", targets)
        installer.deploy("check", targets)
        installer.deploy("uninstall", targets)
        self.assertFalse(self.first.exists())
        self.assertTrue(list(self.first.parent.parent.glob(".lan-collab-backups/*/previous/SKILL.md")))

    def test_mixed_targets_using_same_backup_root(self):
        import shutil

        original = installer.manifest(installer.ROOT)
        for custom_first in (False, True):
            with self.subTest(custom_first=custom_first), patch.object(installer, "smoke"):
                home = self.first.parents[2] / str(custom_first)
                shared = installer.locations(home)["shared"]
                common = shared.parent.parent
                custom = common / "custom" / installer.SKILL
                targets = {"shared": shared, "custom-1": custom}
                if custom_first:
                    targets = dict(reversed(list(targets.items())))
                installer.deploy("install", targets)
                release = home / "release"
                shutil.copytree(shared, release)
                with (release / "README.md").open("a", encoding="utf8") as doc:
                    doc.write("updated release")
                with patch.object(installer.uuid, "uuid4") as uuid4:
                    uuid4.return_value.hex = "transaction"
                    installer.deploy("update", targets, root=release)
                backups = common / ".lan-collab-backups"
                custom_index = 0 if custom_first else 1
                for folder in ("transaction", f"transaction-{custom_index}"):
                    self.assertEqual(installer.installed(backups / folder / "previous"), original)
                for path in targets.values():
                    self.assertEqual(installer.installed(path), installer.manifest(release))

    def test_unmanaged_conflict_and_local_edits(self):
        path = self.paths["workbuddy"]
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text("mine", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "unmanaged"):
            installer.deploy("install", self.paths)
        self.assertFalse(self.first.exists())
        targets = {"shared": self.first}
        with patch.object(installer, "smoke"):
            installer.deploy("install", targets)
        (self.first / "SKILL.md").write_text("user edit", encoding="utf8")
        for action in ("update", "check", "uninstall"):
            with self.assertRaisesRegex(ValueError, "Local edits"):
                installer.deploy(action, targets)

    def test_rollback_failure_after_publish(self):
        with patch.object(installer, "smoke"):
            installer.deploy("install", self.paths)
        original = installer.ROOT
        staged_root = self.first.parents[2] / "new"
        import shutil

        shutil.copytree(self.first, staged_root)
        with (staged_root / "README.md").open("a", encoding="utf8") as f:
            f.write("new release")

        def fail(path):
            if path == self.paths["workbuddy"]:
                raise RuntimeError("publish failed")

        with (
            patch.object(installer, "smoke", side_effect=fail),
            self.assertRaisesRegex(RuntimeError, "publish failed"),
        ):
            installer.deploy("update", self.paths, root=staged_root)
        for path in self.paths.values():
            self.assertEqual(installer.installed(path), installer.manifest(original))

    def test_menu_order_matches_project_initialization(self):
        from task_setup import PARTICIPANT_CHOICES

        self.assertEqual(tuple(detection.AGENTS.values()), PARTICIPANT_CHOICES)

    def test_detect_executables_only(self):
        buddy = self.home / "CodeBuddy CN.exe"
        buddy.touch()
        icons = [buddy, self.home / "OpenCode.exe"]
        self.paths["cursor"].parent.mkdir(parents=True)
        with (
            patch.object(detection.sys, "platform", "win32"),
            patch.object(detection, "windows_icons", return_value=icons),
            patch.object(detection.shutil, "which", side_effect={"codex": "codex.exe"}.get),
        ):
            found = detection.discover()
        self.assertEqual(set(found), {"codebuddy", "codex"})
        self.assertEqual(detection.selection("all", found), ["codex", "codebuddy"])
        self.assertEqual(detection.selection("2，Cursor 4", found), ["cursor", "opencode"])
        for bad in ("7", "all,1", "2,unknown", "all"):
            with self.assertRaises(ValueError):
                detection.selection(bad, {})
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            installer.show_clients(self.paths, found)
        self.assertIn("仅有目录", output.getvalue())

    def test_environment_and_separate_paths(self):
        env = {"CODEX_HOME": str(self.home / "custom"), "XDG_CONFIG_HOME": str(self.home / "config")}
        paths = installer.locations(self.home, env)
        self.assertEqual(paths["codex"].parents[1], self.home / "custom")
        self.assertEqual(paths["opencode"].parents[1], self.home / "config" / "opencode")
        env["OPENCODE_CONFIG_DIR"] = env["CODEX_HOME"]
        with self.assertRaisesRegex(ValueError, "same skills directory"):
            installer.resolve_targets("install", ["codex"], [], installer.locations(self.home, env))

    def cli(self, args, answers=(), tty=True):
        with (
            patch.object(sys, "argv", ["install_skill.py", *args]),
            patch.object(installer, "locations", return_value=self.paths),
            patch.object(installer, "discover", return_value={"cursor": "cursor.exe"}),
            patch.object(sys, "stdin") as stdin,
            patch("sys.stdout", new_callable=io.StringIO) as output,
            patch("sys.stderr", new_callable=io.StringIO),
            patch("builtins.input", side_effect=answers),
            patch.object(installer, "run"),
            patch.object(installer, "smoke"),
        ):
            stdin.isatty.return_value = tty
            installer.main()
            return output.getvalue()

    def test_detect_cancel_noninteractive_and_dry_run_write_nothing(self):
        self.assertIn("检测到 1 个", self.cli(["detect"]))
        for answers in ([""], ["0"], ["1", "n"]):
            self.assertIn("已取消", self.cli(["install"], answers))
        with self.assertRaises(SystemExit):
            self.cli(["install"], tty=False)
        self.assertIn("安装 cursor", self.cli(["install", "cursor", "--dry-run"], tty=False))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_interactive_multi_then_single_and_default_maintenance(self):
        out = self.cli(["install"], ["99", "1，4", "y"])
        self.assertIn("无效选项", out)
        self.assertEqual({k for k, path in self.paths.items() if path.exists()}, {"codex", "opencode"})
        self.cli(["install"], ["all", "y"])
        self.assertTrue(self.paths["cursor"].exists())
        for action in ["update", "check", "uninstall"]:
            self.cli([action])
        self.assertFalse(any(path.exists() for path in self.paths.values()))
        self.assertFalse(self.first.parent.exists())
        self.assertFalse(self.paths["workbuddy"].parent.exists())

    def test_shared_reuse_and_explicit_split(self):
        self.cli(["install", "shared"])
        self.cli(["install", *detection.SHARED_CLIENTS])
        self.assertIn("OK shared", self.cli(["check", "codex"]))
        for action in ["install", "update", "uninstall"]:
            with self.assertRaisesRegex(ValueError, "split-shared"):
                self.cli([action, "cursor"])
        self.assertIn("已取消", self.cli(["install"], ["2", "y"]))
        self.assertTrue(self.first.exists())
        self.assertFalse(self.paths["cursor"].exists())
        self.cli(["install"], ["2", "split"])
        self.assertFalse(self.first.exists())
        self.assertTrue(self.paths["cursor"].exists())
        self.assertFalse(self.paths["codex"].exists())
        self.assertTrue(list(self.first.parents[1].glob(".lan-collab-backups/*/previous/SKILL.md")))
        with self.assertRaisesRegex(ValueError, "重复"):
            self.cli(["install", "shared"])

    def test_split_failure_keeps_shared_and_rolls_back_new_clients(self):
        self.cli(["install", "shared"])
        targets = installer.resolve_targets("install", ["cursor", "codex"], [], self.paths, True)

        def fail(path):
            if path == self.paths["codex"]:
                raise RuntimeError("failed publish")

        with patch.object(installer, "smoke", side_effect=fail), self.assertRaises(RuntimeError):
            installer.deploy("install", targets, split_shared=True)
        self.assertEqual(installer.installed(self.first), installer.manifest(installer.ROOT))
        self.assertFalse(self.paths["cursor"].exists())
        self.assertFalse(self.paths["codex"].exists())
