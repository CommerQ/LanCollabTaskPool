"""RT-108 绑定/校准的 headless 持久化链：bindings.json 字段表 × 键大小写 × 重启找回。

覆盖 tasks.md RT-108 自动验收项中不依赖 Qt/Win32 的部分：

- **验收 2**：`bindings.json` 持久化相对坐标、完整项目路径、进程名、客户端类型、
  会话提示和提交快捷键，且不含 HWND——按校准向导（`calibration_dialog._save_binding`）
  的装配形状经 `upsert_binding` 落盘，磁盘字段表逐字锁定、偏移量保持浮点、
  `idle_signature` 为 null、原始 JSON 递归扫描零 hwnd 键、中文 title_hint 编码往返；
- **验收 3**：绑定键大小写与 `team.participants` 一致——"Cursor" 与 "cursor"
  在磁盘上是两个独立键互不覆盖，`binding_key_matches_participant` 大小写敏感
  （磁盘级复核）；
- **验收 4**：重启后打开项目，能按进程和已确认路径重新找回已绑定窗口——
  全新 `RuntimeStore` 实例（模拟重启）从磁盘加载绑定 → `resolve_for_members`
  的重解析结果与重启前逐字段一致；`process_name` / `title_hint` 收窄候选；
  进程不匹配 → absent 不崩溃；
- **验收 5 数据面**：磁盘无绑定条目 → 加载为空 dict（无幽灵绑定），裸枚举解析
  停在「待核对」，永不携带 full_path_matched/folder_matched 证明。

范围说明：校准点击钩子（`_poll_tick` / `_in_client_area`）、客户区内校验提示与
偏移量现场计算属真实窗口行为，按 tasks.md RT-109「窗口枚举、截图读图……用手工
验收」口径留待 RT-302；本文件不导入 PySide6，可在无 Qt 环境运行。

从仓库根目录运行::

    python -m unittest discover -s tests/runtime -p "test_*.py" -v
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.identity import (  # noqa: E402
    ProjectPaths,
    binding_from_dict,
    binding_key_matches_participant,
)
from runtime.snapshot import (  # noqa: E402
    ClientType,
    InputFocus,
    ParticipantBinding,
    WindowState,
)
from runtime.store import RuntimeStore  # noqa: E402
from runtime.windows import WindowInfo, resolve_for_members  # noqa: E402

REPO_PATH = "D:/a/App"


# ---------------------------------------------------------------------------
# 构造 helpers
# ---------------------------------------------------------------------------


def make_paths() -> ProjectPaths:
    return ProjectPaths(repo_path=REPO_PATH, worktrees=[f"{REPO_PATH}/wt1"])


def make_cursor_window(hwnd=100, title="Grok Build 1.0") -> WindowInfo:
    return WindowInfo(
        hwnd=hwnd, title=title, class_name="Chrome_WidgetWin_1", pid=1,
        process_name="Cursor.exe", process_path=r"C:\Cursor\Cursor.exe",
        left=0, top=0, right=800, bottom=600, is_visible=True,
    )


def dialog_shaped_binding(**overrides) -> ParticipantBinding:
    """复刻 CalibrationDialog._save_binding 的装配形状（§6.4）。"""
    fields = dict(
        client_type=ClientType.CURSOR.value,
        process_name="Cursor.exe",
        confirmed_project_path=REPO_PATH,
        title_hint="Grok Build 1.0",
        session_hint="",
        input_focus=InputFocus(
            mode="relative_click", offset_x_ratio=0.62, offset_y_from_bottom=48.0
        ),
        idle_signature=None,  # §6.4 规则 6：第一期不采样
        submit_shortcut="enter",
        confirmed_at="2026-12-25T20:00:00+0800",
    )
    fields.update(overrides)
    return ParticipantBinding(**fields)


def walk_keys(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield str(key)
            yield from walk_keys(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from walk_keys(item)


class StoreCase(unittest.TestCase):
    """公共装配：tmp 根 + 已注册项目 + 项目层 store。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "runtime-root"
        self.store = RuntimeStore(self.root)
        self.entry = self.store.register_project(REPO_PATH, display_name="Demo")
        self.pid = self.entry["project_id"]
        self.pstore = self.store.get_project_store(self.pid)

    def restart_store(self) -> RuntimeStore:
        """全新 RuntimeStore 实例指向同一根目录（模拟进程重启）。"""
        return RuntimeStore(self.root)

    def read_bindings_file(self, pstore=None) -> dict:
        path = (pstore or self.pstore).dir / "bindings.json"
        return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 验收 2：bindings.json 持久化字段表
# ---------------------------------------------------------------------------


class DiskFieldTableTest(StoreCase):
    def test_dialog_shaped_binding_persists_full_field_table(self):
        binding = dialog_shaped_binding()
        self.pstore.upsert_binding("Cursor", binding.to_dict())
        on_disk = self.read_bindings_file()["Cursor"]
        self.assertEqual(set(on_disk), set(binding.to_dict()))
        self.assertEqual(on_disk["client_type"], "cursor")
        self.assertEqual(on_disk["process_name"], "Cursor.exe")
        self.assertEqual(on_disk["confirmed_project_path"], REPO_PATH)  # 完整项目路径
        self.assertEqual(on_disk["title_hint"], "Grok Build 1.0")
        self.assertEqual(on_disk["session_hint"], "")
        self.assertEqual(on_disk["submit_shortcut"], "enter")
        self.assertIsNone(on_disk["idle_signature"])  # 第一期保持 null
        focus = on_disk["input_focus"]
        self.assertEqual(focus["mode"], "relative_click")
        self.assertEqual(focus["offset_x_ratio"], 0.62)  # 相对坐标按浮点保留
        self.assertEqual(focus["offset_y_from_bottom"], 48.0)
        self.assertEqual(on_disk["confirmed_at"], "2026-12-25T20:00:00+0800")

    def test_no_hwnd_key_anywhere_in_raw_json(self):
        # 即使调用方字典混入 hwnd，磁盘扫描也不容忍——但正常链路本就不产生
        binding = dialog_shaped_binding()
        self.pstore.upsert_binding("Cursor", binding.to_dict())
        raw = self.read_bindings_file()
        for key in walk_keys(raw):
            self.assertNotIn("hwnd", key.casefold())

    def test_ctrl_enter_shortcut_persists(self):
        binding = dialog_shaped_binding(submit_shortcut="ctrl+enter")
        self.pstore.upsert_binding("Cursor", binding.to_dict())
        self.assertEqual(
            self.read_bindings_file()["Cursor"]["submit_shortcut"], "ctrl+enter"
        )

    def test_round_trip_through_disk_equals_original(self):
        binding = dialog_shaped_binding(title_hint="Grok Build 1.0（wt1）")
        self.pstore.upsert_binding("Cursor", binding.to_dict())
        loaded = self.pstore.load_bindings()["Cursor"]
        restored = binding_from_dict("Cursor", loaded)
        self.assertEqual(restored, binding)

    def test_chinese_and_unicode_survive_json_round_trip(self):
        binding = dialog_shaped_binding(
            title_hint="Grok Build 1.0 · 会话「补测试」",
            session_hint="会话（一）",
        )
        self.pstore.upsert_binding("Cursor", binding.to_dict())
        restored = binding_from_dict("Cursor", self.pstore.load_bindings()["Cursor"])
        self.assertEqual(restored.title_hint, binding.title_hint)
        self.assertEqual(restored.session_hint, binding.session_hint)

    def test_upsert_overwrites_same_key(self):
        first = dialog_shaped_binding(submit_shortcut="enter")
        second = dialog_shaped_binding(submit_shortcut="ctrl+enter")
        self.pstore.upsert_binding("Cursor", first.to_dict())
        self.pstore.upsert_binding("Cursor", second.to_dict())
        loaded = self.pstore.load_bindings()
        self.assertEqual(list(loaded), ["Cursor"])
        self.assertEqual(loaded["Cursor"]["submit_shortcut"], "ctrl+enter")


# ---------------------------------------------------------------------------
# 验收 3：绑定键大小写与登记名一致
# ---------------------------------------------------------------------------


class BindingKeyCaseTest(StoreCase):
    def test_case_variants_are_distinct_keys(self):
        self.pstore.upsert_binding("Cursor", dialog_shaped_binding().to_dict())
        self.pstore.upsert_binding("cursor", dialog_shaped_binding(submit_shortcut="ctrl+enter").to_dict())
        loaded = self.pstore.load_bindings()
        self.assertEqual(set(loaded), {"Cursor", "cursor"})
        self.assertEqual(loaded["Cursor"]["submit_shortcut"], "enter")
        self.assertEqual(loaded["cursor"]["submit_shortcut"], "ctrl+enter")

    def test_key_is_exact_registered_name(self):
        # 磁盘键与 team.participants 登记名逐字一致（含大小写与空格）
        participants = ["Cursor", "CodeBuddy CN", "OpenCode"]
        for name in participants:
            self.pstore.upsert_binding(name, dialog_shaped_binding().to_dict())
            self.assertTrue(binding_key_matches_participant(name, participants))
        self.assertEqual(set(self.pstore.load_bindings()), set(participants))

    def test_lookup_by_registry_case_only(self):
        self.pstore.upsert_binding("CodeBuddy CN", dialog_shaped_binding().to_dict())
        loaded = self.pstore.load_bindings()
        self.assertIn("CodeBuddy CN", loaded)
        self.assertNotIn("codebuddy cn", loaded)
        self.assertFalse(binding_key_matches_participant("codebuddy cn", ["CodeBuddy CN"]))


# ---------------------------------------------------------------------------
# 验收 4：重启后按进程与已确认路径找回窗口
# ---------------------------------------------------------------------------


class RestartRediscoveryTest(StoreCase):
    MEMBERS = [("Cursor", ClientType.CURSOR.value)]

    def setUp(self):
        super().setUp()
        self.paths = make_paths()
        self.windows = [make_cursor_window()]
        self.binding = dialog_shaped_binding()
        self.pstore.upsert_binding("Cursor", self.binding.to_dict())

    def _resolve(self, bindings):
        return resolve_for_members(
            self.MEMBERS, bindings, self.windows, self.paths
        )

    def test_project_registry_survives_restart(self):
        restarted = self.restart_store()
        pids = [p.get("project_id") for p in restarted.load_projects()]
        self.assertIn(self.pid, pids)
        reopened = restarted.get_project_store(self.pid)
        self.assertEqual(reopened.dir, self.pstore.dir)

    def test_reloaded_binding_resolves_identically(self):
        before = self._resolve(self.pstore.load_bindings())
        # 重启：全新 store 实例，绑定从磁盘重新加载
        reopened = self.restart_store().get_project_store(self.pid)
        after = self._resolve(reopened.load_bindings())
        self.assertEqual(before, after)
        entry = after["Cursor"]
        self.assertEqual(entry["state"], WindowState.UNKNOWN)  # 待核对（裸枚举）
        self.assertIn("待核对", entry["reason"])
        self.assertEqual(entry["hwnd"], 100)  # 已按进程名找回目标窗口
        self.assertEqual(len(entry["candidates"]), 1)

    def test_confirmed_path_marks_member_bound(self):
        # confirmed_project_path 落盘后，bound 由数据推导（无需另行传入）
        entry = self._resolve(self.pstore.load_bindings())["Cursor"]
        self.assertEqual(entry["hwnd"], 100)
        # 对照：丢掉绑定（未确认路径）→ 仍能找到窗口但 bound 不成立，
        # 解析停在待核对，不携带任何"已确认"证明
        unbound = self._resolve({})["Cursor"]
        self.assertEqual(unbound["state"], WindowState.UNKNOWN)
        self.assertFalse(unbound["full_path_matched"])
        self.assertFalse(unbound["folder_matched"])

    def test_process_name_narrows_to_absent_when_mismatched(self):
        self.pstore.upsert_binding(
            "Cursor",
            dialog_shaped_binding(process_name="CodeBuddy CN.exe").to_dict(),
        )
        entry = self._resolve(self.pstore.load_bindings())["Cursor"]
        self.assertEqual(entry["state"], WindowState.ABSENT)
        self.assertEqual(entry["candidates"], [])
        self.assertIsNone(entry["hwnd"])

    def test_title_hint_narrows_candidates(self):
        # 同客户端另一窗口（标题不含绑定提示）被 title_hint 排除
        self.windows.append(make_cursor_window(hwnd=200, title="Grok Build 2.0"))
        entry = self._resolve(self.pstore.load_bindings())["Cursor"]
        self.assertEqual(entry["hwnd"], 100)
        self.assertEqual([c.hwnd for c in entry["candidates"]], [100])

    def test_restart_with_removed_binding_finds_nothing(self):
        self.pstore.remove_binding("Cursor")
        reopened = self.restart_store().get_project_store(self.pid)
        self.assertEqual(reopened.load_bindings(), {})
        entry = self._resolve(reopened.load_bindings())["Cursor"]
        self.assertEqual(entry["state"], WindowState.UNKNOWN)  # 窗口可见但未确认
        self.assertFalse(entry["full_path_matched"])


# ---------------------------------------------------------------------------
# 验收 5 数据面：未绑定 / 校准未完成
# ---------------------------------------------------------------------------


class NoBindingUnboundProxyTest(StoreCase):
    def test_fresh_store_has_no_bindings_file_or_entries(self):
        # 校准未完成 → 向导拒绝落盘（UI 层）→ 数据面表现为空
        self.assertEqual(self.pstore.load_bindings(), {})
        self.assertFalse((self.pstore.dir / "bindings.json").exists())

    def test_unbound_member_never_carries_confirmation_proof(self):
        paths = make_paths()
        entry = resolve_for_members(
            [("Cursor", ClientType.CURSOR.value)], {}, [make_cursor_window()], paths
        )["Cursor"]
        self.assertEqual(entry["state"], WindowState.UNKNOWN)
        self.assertFalse(entry["full_path_matched"])
        self.assertFalse(entry["folder_matched"])

    def test_remove_binding_semantics(self):
        self.pstore.upsert_binding("Cursor", dialog_shaped_binding().to_dict())
        self.pstore.upsert_binding("OpenCode", dialog_shaped_binding().to_dict())
        before = self.read_bindings_file()
        self.pstore.remove_binding("nobody")  # 不存在的键：不落盘改写
        self.assertEqual(self.read_bindings_file(), before)
        self.pstore.remove_binding("Cursor")
        loaded = self.pstore.load_bindings()
        self.assertEqual(list(loaded), ["OpenCode"])  # 其它键不受影响

    def test_bindings_isolated_across_projects(self):
        other = self.store.register_project("D:/b/Other")
        other_store = self.store.get_project_store(other["project_id"])
        self.pstore.upsert_binding("Cursor", dialog_shaped_binding().to_dict())
        self.assertEqual(other_store.load_bindings(), {})  # 项目间互不可见


if __name__ == "__main__":
    unittest.main()
