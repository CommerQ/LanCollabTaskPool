import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import install_skill as installer


class InstallerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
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
