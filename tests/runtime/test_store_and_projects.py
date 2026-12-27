"""RT-004 phase-zero core rules: two-layer storage (RT-002, design.md section 5).

Covers acceptance items: project_id normalization and same-name path
isolation, permission defaults, multi-project directory isolation, reuse on
duplicate add, removal not touching the business repo, and secrets never
reaching app.json or runtime logs.

Run from repo root:
    env -u PYTHONPATH .venv/Scripts/python.exe -m unittest discover -s tests/runtime -p "test_store_and_projects.py" -v
"""

import hashlib
import json
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.store import (  # noqa: E402
    DEFAULT_PERMISSIONS,
    RuntimeStore,
    SensitiveDataFilter,
    make_project_id,
    normalize_repo_path,
)


class ProjectIdNormalizationTest(unittest.TestCase):
    """① project_id 规范化：稳定、大小写不敏感、同路径同 id。"""

    def test_normalize_repo_path_canonical_form(self):
        self.assertEqual(normalize_repo_path("D:/work/MyApp/"), "D:/work/MyApp")
        self.assertEqual(normalize_repo_path("D:/work/MyApp"), "D:/work/MyApp")
        # Backslash input is canonicalized to forward slashes.
        self.assertEqual(normalize_repo_path("D:\\work\\MyApp"), "D:/work/MyApp")
        self.assertEqual(normalize_repo_path("D:/work/MyApp//"), "D:/work/MyApp")

    def test_normalize_repo_path_empty_inputs(self):
        self.assertEqual(normalize_repo_path(""), "")
        self.assertEqual(normalize_repo_path(None), "")
        self.assertEqual(normalize_repo_path("   "), "")

    def test_make_project_id_is_name_plus_sha1_prefix(self):
        # id = lower(last segment) + "-" + sha1(lower(posix path))[:12]
        pid = make_project_id("D:/work/MyApp")
        expected = "myapp-" + hashlib.sha1("d:/work/myapp".encode("utf-8")).hexdigest()[:12]
        self.assertEqual(pid, expected)

    def test_make_project_id_case_and_trailing_slash_insensitive(self):
        base = make_project_id("D:/work/MyApp")
        self.assertEqual(base, make_project_id("d:/work/myapp"))
        self.assertEqual(base, make_project_id("D:/work/MyApp/"))
        self.assertEqual(base, make_project_id("D:\\work\\MyApp\\"))

    def test_make_project_id_requires_path(self):
        with self.assertRaises(ValueError):
            make_project_id("")
        with self.assertRaises(ValueError):
            make_project_id(None)

    def test_same_name_different_paths_get_distinct_ids(self):
        # 同名不同路径仓库互不冲突（同路径多入口隔离的基础）
        a = make_project_id("C:/repos-a/MyApp")
        b = make_project_id("D:/repos-b/MyApp")
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith("myapp-"))
        self.assertTrue(b.startswith("myapp-"))


class RegisterAndIsolationTest(unittest.TestCase):
    """①②④ 注册复用、同路径多入口/多仓库目录隔离。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = RuntimeStore(Path(self._tmp.name) / "runtime-root")

    def test_reuse_on_duplicate_add_same_path_variants(self):
        # 重复添加同一路径（含大小写/尾斜杠变体）返回既有 project_id
        first = self.store.register_project("D:/x/MyApp")
        second = self.store.register_project("d:/x/myapp/")
        self.assertEqual(first["project_id"], second["project_id"])
        self.assertEqual(len(self.store.load_projects()), 1)

    def test_register_project_creates_project_layer_with_defaults(self):
        project = self.store.register_project("C:/demo/App", display_name="Demo")
        store = self.store.get_project_store(project["project_id"])
        self.assertIsNotNone(store)
        self.assertTrue((store.dir / "project.json").is_file())
        data = json.loads((store.dir / "project.json").read_text(encoding="utf-8"))
        self.assertEqual(data["permissions"], DEFAULT_PERMISSIONS)
        self.assertEqual(data["repo_path"], "C:/demo/App")
        self.assertEqual(project["display_name"], "Demo")

    def test_register_project_requires_path(self):
        with self.assertRaises(ValueError):
            self.store.register_project("")

    def test_same_name_repos_isolated_in_separate_directories(self):
        # ④ 多项目目录隔离：同名仓库在不同路径 → 两个独立 project_id 与目录
        app_a = self.store.register_project("C:/repos-a/MyApp")
        app_b = self.store.register_project("C:/repos-b/MyApp")
        self.assertNotEqual(app_a["project_id"], app_b["project_id"])

        store_a = self.store.get_project_store(app_a["project_id"])
        store_b = self.store.get_project_store(app_b["project_id"])
        self.assertNotEqual(store_a.dir, store_b.dir)

        # bindings 只落在各自项目目录，互不可见
        store_a.upsert_binding("Cursor", {"window_handle": 111})
        self.assertEqual(store_a.load_bindings(), {"Cursor": {"window_handle": 111}})
        self.assertEqual(store_b.load_bindings(), {})

        self.assertTrue((store_a.dir / "bindings.json").is_file())
        self.assertFalse((store_b.dir / "bindings.json").is_file())

    def test_runtime_store_isolated_from_real_user_dir(self):
        # RuntimeStore(root=tmp) 的全部状态都落在 tmp 根下
        self.assertTrue((self.store.root / "projects").is_dir())
        self.assertEqual(self.store.root.name, "runtime-root")


class PermissionDefaultsTest(unittest.TestCase):
    """③ 权限默认值：只读默认开、写入/危险动作默认关。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = RuntimeStore(Path(self._tmp.name) / "runtime-root")
        project = self.store.register_project("C:/demo/App")
        self.project_store = self.store.get_project_store(project["project_id"])

    def test_fresh_project_has_locked_defaults(self):
        permissions = self.project_store.load_project()["permissions"]
        self.assertEqual(permissions, DEFAULT_PERMISSIONS)
        # 观察类默认开启
        for key in ("observe_capture", "observe_scroll", "observe_expand",
                    "vision_assist", "observe_codex", "observe_vscode_agent"):
            self.assertTrue(permissions[key], key)
        # 写入/交互/危险动作默认关闭
        for key in ("switch_session", "restore_window", "move_onscreen",
                    "click_retry", "click_approve", "scroll_file_tree",
                    "auto_send", "wake_architect_batch", "send_codex",
                    "send_vscode_agent"):
            self.assertFalse(permissions[key], key)

    def test_save_permissions_merges_only_known_keys(self):
        self.project_store.save_permissions({"auto_send": True, "bogus_key": True})
        permissions = self.project_store.load_project()["permissions"]
        self.assertTrue(permissions["auto_send"])
        self.assertNotIn("bogus_key", permissions)
        # 其它默认值不受影响
        self.assertTrue(permissions["observe_capture"])
        self.assertFalse(permissions["click_approve"])
        # 键集合与 DEFAULT_PERMISSIONS 完全一致
        self.assertEqual(set(permissions), set(DEFAULT_PERMISSIONS))

    def test_load_project_backfills_missing_keys(self):
        # 项目写入后 DEFAULT_PERMISSIONS 新增的键 → load 时按默认值补齐
        project_json = self.project_store.project_json
        data = json.loads(project_json.read_text(encoding="utf-8"))
        data["permissions"].pop("send_vscode_agent")
        project_json.write_text(json.dumps(data), encoding="utf-8")

        permissions = self.project_store.load_project()["permissions"]
        self.assertEqual(set(permissions), set(DEFAULT_PERMISSIONS))
        self.assertFalse(permissions["send_vscode_agent"])


class SecretsNotOnDiskOrInLogsTest(unittest.TestCase):
    """⑤ key 不落盘（app.json 白名单）不入日志（SensitiveDataFilter 脱敏）。"""

    API_KEY = "dummy-value-001"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = RuntimeStore(Path(self._tmp.name) / "runtime-root")
        project = self.store.register_project("C:/demo/App")
        self.project_store = self.store.get_project_store(project["project_id"])

    def test_api_key_lives_only_in_secrets_json(self):
        self.store.save_api_key(self.API_KEY)
        secrets = json.loads(self.store.secrets_json.read_text(encoding="utf-8"))
        self.assertEqual(secrets, {"api_key": self.API_KEY})

        # app.json 白名单不含 api_key，落盘内容无 key
        self.store.save_app({"vision_model": "gpt-4o", "api_key": "SHOULD_BE_IGNORED"})
        app = json.loads(self.store.app_json.read_text(encoding="utf-8"))
        self.assertNotIn("api_key", app)
        self.assertNotIn(self.API_KEY, self.store.app_json.read_text(encoding="utf-8"))
        self.assertNotIn(self.API_KEY, self.store.projects_json.read_text(encoding="utf-8"))

        self.assertEqual(self.store.load_api_key(), self.API_KEY)
        self.assertEqual(self.store.model_config()["api_key"], self.API_KEY)

    def test_secret_masked_in_runtime_log(self):
        self.store.save_api_key(self.API_KEY)
        logger = self.project_store.make_logger(self.store.secret_filter)
        msg = "vision call " + self.API_KEY
        logger.info(msg)
        for handler in logger.handlers:
            handler.flush()
            handler.close()

        log_text = self.project_store.log_path.read_text(encoding="utf-8")
        self.assertNotIn(self.API_KEY, log_text)
        self.assertIn("***", log_text)

    def test_sensitive_data_filter_replaces_secret_in_message(self):
        filt = SensitiveDataFilter()
        filt.register_secret("sk-abc-123")

        logger = logging.getLogger("test_filter_unit")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
        import io
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.addFilter(filt)

        logger.warning("token sk-abc-123 end")
        output = stream.getvalue()
        self.assertNotIn("sk-abc-123", output)
        self.assertIn("***", output)

    def test_register_secret_ignores_empty(self):
        filt = SensitiveDataFilter()
        filt.register_secret("")
        filt.register_secret(None)  # 不应抛异常


class RemoveProjectTest(unittest.TestCase):
    """移除只删运行时数据与登记，绝不触碰业务仓库。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "MyApp"
        self.repo.mkdir()
        (self.repo / "README.md").write_text("business repo sentinel", encoding="utf-8")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "tasks.json").write_text("{}", encoding="utf-8")
        self.store = RuntimeStore(Path(self._tmp.name) / "runtime-root")

    def test_remove_project_deletes_runtime_data_only(self):
        project = self.store.register_project(str(self.repo))
        pid = project["project_id"]
        project_store = self.store.get_project_store(pid)
        project_store.upsert_binding("Cursor", {"window_handle": 1})
        self.store.save_current_project(pid)

        self.assertTrue(self.store.remove_project(pid))

        # 运行时层被清除
        self.assertIsNone(self.store.find_project_by_id(pid))
        self.assertFalse((self.store.root / "projects" / pid).exists())
        app = self.store.load_app()
        self.assertEqual(app["current_project_id"], "")

        # 业务仓库原封不动
        self.assertTrue((self.repo / "README.md").is_file())
        self.assertTrue((self.repo / "docs" / "tasks.json").is_file())
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"),
                         "business repo sentinel")

    def test_remove_unknown_project_returns_false(self):
        self.assertFalse(self.store.remove_project("nonexistent-000000"))


class DataDirOverrideTest(unittest.TestCase):
    """LANCOLLAB_DATA_DIR / --data-dir 数据根覆盖（安装器"数据存储路径"）。"""

    def setUp(self):
        self._old = os.environ.get("LANCOLLAB_DATA_DIR")
        self.addCleanup(self._restore)

    def _restore(self):
        if self._old is None:
            os.environ.pop("LANCOLLAB_DATA_DIR", None)
        else:
            os.environ["LANCOLLAB_DATA_DIR"] = self._old

    def test_env_override_moves_store_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "custom-data"
            os.environ["LANCOLLAB_DATA_DIR"] = str(target)
            store = RuntimeStore()
            self.assertEqual(store.root, target)
            self.assertTrue((target / "projects").is_dir())

    def test_blank_env_falls_back_to_default(self):
        os.environ["LANCOLLAB_DATA_DIR"] = "   "
        store = RuntimeStore()
        self.assertIn(".config", str(store.root))  # 回到默认 %USERPROFILE%\.config\...

    def test_cli_data_dir_sets_env_both_forms(self):
        from runtime.app import _apply_data_dir_override
        with tempfile.TemporaryDirectory() as tmp:
            target = str(Path(tmp) / "cli-data")
            _apply_data_dir_override(["--data-dir", target])
            self.assertEqual(os.environ.get("LANCOLLAB_DATA_DIR"), str(Path(target).resolve()))
            _apply_data_dir_override(["--data-dir=" + target])
            self.assertEqual(os.environ.get("LANCOLLAB_DATA_DIR"), str(Path(target).resolve()))
            before = os.environ.get("LANCOLLAB_DATA_DIR")
            _apply_data_dir_override([])  # 无参数 → 不改动
            self.assertEqual(os.environ.get("LANCOLLAB_DATA_DIR"), before)


if __name__ == "__main__":
    unittest.main()
