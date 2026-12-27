"""RT-101 参与者身份分类与项目匹配引擎单元测试（design.md §6.1–§6.3）。

覆盖 tasks.md RT-101 自动验收项：

1. ``WorkBuddy`` / ``WorkBuddy AI`` / ``CodeBuddy CN`` 按名字预设与进程
   独立（标题混淆的窗口层防线见 test_window_state.py 的识别表）；
2. 自定义名指定客户端前 ``unsupported``，指定后、确认窗口前 ``unbound``；
   PM 恒 ``unsupported``；
3. 同一参与者匹配多个同项目窗口 → ``conflict``；同一 HWND 不能绑给两名
   成员（按团队顺序先到先得）；
4. 完整路径指向其他仓库 → ``wrong_project``；唯一目录名且已绑定允许继续
   观察（仍不等于完整路径证明）；同名目录冲突 / 他窗同名 → ``unknown``；
5. ``observe_codex`` / ``observe_vscode_agent`` 关闭后对应成员不再观察；
   Codex / VS Code 仅打开送令权限并完成绑定后才 ``bindable``。

同时锁定：§6.2 预设名表、§6.3 路径归一（绝对化/正斜杠/去尾分隔符/大小写
不敏感比较）、``resolve_for_members`` 周期 glue 的 PM 与不可观察短路、
绑定 dict 往返与"绑定键用登记名精确匹配"。

范围说明：纯规则层，无 Win32 调用；探针与真实窗口行为属 RT-302 集成验收。

从仓库根目录运行::

    python -m unittest discover -s tests/runtime -p "test_*.py" -v
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.identity import (  # noqa: E402
    NAME_PRESETS,
    OBSERVATION_GATES,
    PM_ACTOR,
    SEND_GATES,
    ProjectPaths,
    ResolvedWindow,
    WindowCandidate,
    actor_capabilities,
    binding_from_dict,
    binding_key_matches_participant,
    classify_actor,
    enforce_unique_hwnd,
    is_pm,
    match_folder_only,
    resolve_member_windows,
)
from runtime.snapshot import ClientType, InputFocus, ParticipantBinding, WindowState  # noqa: E402
from runtime.windows import WindowInfo, resolve_for_members  # noqa: E402


def make_paths(**overrides) -> ProjectPaths:
    fields = dict(repo_path="D:/a/App", worktrees=["D:/a/App/wt1"])
    fields.update(overrides)
    return ProjectPaths(**fields)


def make_cursor_window(hwnd=100, title="Grok Build 1.0") -> WindowInfo:
    return WindowInfo(
        hwnd=hwnd, title=title, class_name="Chrome_WidgetWin_1", pid=1,
        process_name="Cursor.exe", process_path=r"C:\Cursor\Cursor.exe",
        left=0, top=0, right=800, bottom=600, is_visible=True,
    )


# ---------------------------------------------------------------------------
# §6.2 预设名表与 PM
# ---------------------------------------------------------------------------


class NamePresetTest(unittest.TestCase):
    def test_preset_table_locked(self):
        self.assertEqual(
            NAME_PRESETS,
            {
                "cursor": ClientType.CURSOR.value,
                "codebuddy": ClientType.CODEBUDDY.value,
                "codebuddy cn": ClientType.CODEBUDDY.value,
                "workbuddy": ClientType.WORKBUDDY.value,
                "workbuddy ai": ClientType.WORKBUDDY_AI.value,
                "workbuddyai": ClientType.WORKBUDDY_AI.value,
                "opencode": ClientType.OPENCODE.value,
                "codex": ClientType.CODEX.value,
                "vs code": ClientType.VSCODE_AGENT.value,
                "vscode": ClientType.VSCODE_AGENT.value,
                "vs code agent": ClientType.VSCODE_AGENT.value,
            },
        )

    def test_lookup_is_case_insensitive_and_trimmed(self):
        for name in ("CURSOR", " Cursor ", "WorkBuddy AI", "WORKBUDDYAI", "VS Code Agent", "vscode"):
            with self.subTest(name=name):
                self.assertNotEqual(classify_actor(name), ClientType.NONE.value)
        self.assertEqual(classify_actor("  CODEBUDDY CN "), ClientType.CODEBUDDY.value)

    def test_workbuddy_family_stays_distinct(self):
        # 验收 1（名字层）：三个产品互不吞并
        self.assertEqual(classify_actor("WorkBuddy"), ClientType.WORKBUDDY.value)
        self.assertEqual(classify_actor("WorkBuddy AI"), ClientType.WORKBUDDY_AI.value)
        self.assertEqual(classify_actor("CodeBuddy CN"), ClientType.CODEBUDDY.value)
        self.assertNotEqual(classify_actor("WorkBuddy"), classify_actor("WorkBuddy AI"))

    def test_custom_names_and_empty_yield_none(self):
        for name in ("My IDE", "", None, "pm", "PM"):
            with self.subTest(name=name):
                self.assertEqual(classify_actor(name), ClientType.NONE.value)


class IsPmTest(unittest.TestCase):
    def test_pm_constant_and_exact_match(self):
        self.assertEqual(PM_ACTOR, "PM")
        self.assertTrue(is_pm("PM"))
        self.assertTrue(is_pm("  PM  "))  # 去空白
        self.assertFalse(is_pm("pm"))     # 大小写敏感
        self.assertFalse(is_pm("Pm"))
        self.assertFalse(is_pm(""))
        self.assertFalse(is_pm(None))


# ---------------------------------------------------------------------------
# 成员能力分类（验收 2、5）
# ---------------------------------------------------------------------------


class ActorCapabilitiesTest(unittest.TestCase):
    def test_gate_dicts_locked(self):
        self.assertEqual(
            OBSERVATION_GATES,
            {ClientType.CODEX.value: "observe_codex",
             ClientType.VSCODE_AGENT.value: "observe_vscode_agent"},
        )
        self.assertEqual(
            SEND_GATES,
            {ClientType.CODEX.value: "send_codex",
             ClientType.VSCODE_AGENT.value: "send_vscode_agent"},
        )

    def test_pm_is_unsupported(self):
        caps = actor_capabilities("PM", permissions={"observe_codex": True})
        self.assertEqual(caps.client_type, ClientType.NONE.value)
        self.assertFalse(caps.observable)
        self.assertFalse(caps.bindable)
        self.assertEqual(caps.baseline_state, WindowState.UNSUPPORTED)
        self.assertIn("PM", caps.bindable_reason)

    def test_custom_name_unsupported_before_assignment(self):
        # 验收 2 前半：自定义名未指定客户端 → unsupported
        caps = actor_capabilities("MyAgent")
        self.assertEqual(caps.client_type, ClientType.NONE.value)
        self.assertFalse(caps.observable)
        self.assertFalse(caps.bindable)
        self.assertEqual(caps.baseline_state, WindowState.UNSUPPORTED)
        self.assertIn("尚未指定客户端", caps.bindable_reason)

    def test_assigned_client_has_unbound_floor(self):
        # 验收 2 后半：指定后、确认窗口前 → unbound
        caps = actor_capabilities("Cursor")
        self.assertEqual(caps.client_type, ClientType.CURSOR.value)
        self.assertTrue(caps.observable)
        self.assertFalse(caps.bindable)
        self.assertIn("尚未确认绑定", caps.bindable_reason)
        self.assertEqual(caps.baseline_state, WindowState.UNBOUND)

    def test_binding_makes_bindable_for_ungated_client(self):
        caps = actor_capabilities("WorkBuddy", has_binding=True)
        self.assertTrue(caps.bindable)
        self.assertEqual(caps.bindable_reason, "")

    def test_codex_observation_gate(self):
        off = actor_capabilities("Codex", permissions={})
        self.assertFalse(off.observable)
        self.assertEqual(off.baseline_state, WindowState.UNBOUND)
        on = actor_capabilities("Codex", permissions={"observe_codex": True})
        self.assertTrue(on.observable)

    def test_vscode_observation_gate(self):
        # 验收 5
        off = actor_capabilities("VS Code", permissions={})
        self.assertFalse(off.observable)
        on = actor_capabilities("VSCode", permissions={"observe_vscode_agent": True})
        self.assertTrue(on.observable)

    def test_codex_send_gate_requires_binding_and_permission(self):
        perms = {"observe_codex": True}
        unbound = actor_capabilities("Codex", permissions=perms, has_binding=False)
        self.assertFalse(unbound.bindable)
        self.assertIn("尚未确认绑定", unbound.bindable_reason)
        no_perm = actor_capabilities("Codex", permissions=perms, has_binding=True)
        self.assertFalse(no_perm.bindable)
        self.assertIn("send_codex", no_perm.bindable_reason)
        full = actor_capabilities(
            "Codex", permissions={"observe_codex": True, "send_codex": True}, has_binding=True
        )
        self.assertTrue(full.bindable)

    def test_vscode_send_gate(self):
        no_perm = actor_capabilities(
            "VS Code Agent", permissions={"observe_vscode_agent": True}, has_binding=True
        )
        self.assertFalse(no_perm.bindable)
        self.assertIn("send_vscode_agent", no_perm.bindable_reason)
        full = actor_capabilities(
            "VS Code Agent",
            permissions={"observe_vscode_agent": True, "send_vscode_agent": True},
            has_binding=True,
        )
        self.assertTrue(full.bindable)

    def test_explicit_client_type_overrides_name(self):
        caps = actor_capabilities("MyAgent", client_type=ClientType.OPENCODE.value)
        self.assertEqual(caps.client_type, ClientType.OPENCODE.value)
        self.assertTrue(caps.observable)
        self.assertEqual(caps.baseline_state, WindowState.UNBOUND)

    def test_empty_override_falls_back_to_preset(self):
        caps = actor_capabilities("Cursor", client_type="")
        self.assertEqual(caps.client_type, ClientType.CURSOR.value)


# ---------------------------------------------------------------------------
# §6.3 项目路径集与匹配（验收 4 基础）
# ---------------------------------------------------------------------------


class ProjectPathsTest(unittest.TestCase):
    def test_normalization_absolute_posix_no_trailing_separator(self):
        paths = ProjectPaths(repo_path="D:\\A\\App\\", worktrees=["d:/b/app/"])
        self.assertEqual(paths.repo_path, "D:/A/App")
        self.assertEqual(paths.worktrees, ["d:/b/app"])

    def test_all_paths_dedupes_repo(self):
        paths = ProjectPaths(repo_path="D:/a/App", worktrees=["D:/a/App", "D:/b/other"])
        self.assertEqual(paths.all_paths(), ["D:/a/App", "D:/b/other"])

    def test_matches_full_path_case_insensitive(self):
        paths = make_paths()
        self.assertTrue(paths.matches_full_path("D:/a/App"))
        self.assertTrue(paths.matches_full_path("d:\\A\\APP\\"))
        self.assertTrue(paths.matches_full_path("D:/a/App/wt1"))
        self.assertFalse(paths.matches_full_path("D:/other/repo"))
        self.assertFalse(paths.matches_full_path(""))
        self.assertFalse(paths.matches_full_path(None))

    def test_basenames_casefold_grouping(self):
        paths = ProjectPaths(repo_path="D:/a/App", worktrees=["D:/b/app", "D:/c/Other"])
        bases = paths.basenames()
        self.assertEqual(sorted(bases), ["app", "other"])
        self.assertEqual(bases["app"], ["D:/a/App", "D:/b/app"])

    def test_folder_candidates_lookup(self):
        paths = make_paths()
        # 基名精确匹配："App" 只命中主库（wt1 的基名是 wt1）
        self.assertEqual(paths.folder_candidates("APP"), ["D:/a/App"])
        self.assertEqual(paths.folder_candidates("wt1"), ["D:/a/App/wt1"])
        self.assertEqual(paths.folder_candidates("nope"), [])
        self.assertEqual(paths.folder_candidates(""), [])


class MatchFolderOnlyTest(unittest.TestCase):
    def test_unique_name_and_bound_is_match(self):
        paths = ProjectPaths(repo_path="D:/a/App", worktrees=[])
        self.assertEqual(match_folder_only(paths, "App", bound=True), "match")
        self.assertEqual(match_folder_only(paths, "aPP", bound=True), "match")

    def test_unique_name_unbound_is_unknown(self):
        paths = ProjectPaths(repo_path="D:/a/App", worktrees=[])
        self.assertEqual(match_folder_only(paths, "App", bound=False), "unknown")

    def test_ambiguous_name_is_unknown(self):
        paths = ProjectPaths(repo_path="D:/a/App", worktrees=["D:/b/app"])
        self.assertEqual(match_folder_only(paths, "App", bound=True), "unknown")

    def test_foreign_name_is_wrong_project(self):
        paths = make_paths()
        self.assertEqual(match_folder_only(paths, "Elsewhere", bound=True), "wrong_project")

    def test_same_folder_open_in_another_window_is_unknown(self):
        paths = ProjectPaths(repo_path="D:/a/App", worktrees=[])
        self.assertEqual(
            match_folder_only(paths, "App", bound=True, other_open_folders=["APP"]), "unknown"
        )

    def test_empty_name_is_unknown(self):
        paths = make_paths()
        self.assertEqual(match_folder_only(paths, "", bound=True), "unknown")
        self.assertEqual(match_folder_only(paths, None, bound=True), "unknown")


# ---------------------------------------------------------------------------
# 单成员窗口解析（验收 3、4）
# ---------------------------------------------------------------------------


class ResolveMemberWindowsTest(unittest.TestCase):
    def setUp(self):
        self.paths = make_paths()  # D:/a/App + D:/a/App/wt1

    def test_no_candidates_is_absent(self):
        res = resolve_member_windows("Cursor", [], self.paths, bound=True)
        self.assertEqual(res.state, WindowState.ABSENT)
        self.assertIn("未找到候选窗口", res.reason)

    def test_full_path_match_is_idle(self):
        cand = WindowCandidate(actor="Cursor", hwnd=100, full_path="D:/a/App")
        res = resolve_member_windows("Cursor", [cand], self.paths, bound=True)
        self.assertEqual(res.state, WindowState.IDLE)
        self.assertEqual(res.hwnd, 100)
        self.assertTrue(res.full_path_matched)
        self.assertFalse(res.folder_matched)

    def test_worktree_full_path_matches(self):
        cand = WindowCandidate(actor="Cursor", hwnd=101, full_path="d:\\A\\app\\wt1")
        res = resolve_member_windows("Cursor", [cand], self.paths, bound=True)
        self.assertEqual(res.state, WindowState.IDLE)

    def test_foreign_full_path_is_wrong_project(self):
        cand = WindowCandidate(actor="Cursor", hwnd=100, full_path="D:/other/repo")
        res = resolve_member_windows("Cursor", [cand], self.paths, bound=True)
        self.assertEqual(res.state, WindowState.WRONG_PROJECT)
        self.assertIn("D:/other/repo", res.reason)

    def test_two_project_matches_are_conflict(self):
        # 验收 3：同一参与者匹配到多个同项目窗口
        c1 = WindowCandidate(actor="Cursor", hwnd=100, full_path="D:/a/App")
        c2 = WindowCandidate(actor="Cursor", hwnd=101, full_path="D:/a/App")
        res = resolve_member_windows("Cursor", [c1, c2], self.paths, bound=True)
        self.assertEqual(res.state, WindowState.CONFLICT)
        self.assertIn("2 个同项目窗口", res.reason)

    def test_unique_folder_and_bound_is_idle_folder_matched(self):
        paths = ProjectPaths(repo_path="D:/a/App", worktrees=[])
        cand = WindowCandidate(actor="Cursor", hwnd=100, folder_name="App")
        res = resolve_member_windows("Cursor", [cand], paths, bound=True)
        self.assertEqual(res.state, WindowState.IDLE)
        self.assertTrue(res.folder_matched)
        self.assertFalse(res.full_path_matched)

    def test_ambiguous_folder_is_unconfirmed_unknown(self):
        # 歧义 = 同一目录名对应多个合法路径（主库 + 同名工作树），即使已绑定也不判 match
        paths = ProjectPaths(repo_path="D:/a/App", worktrees=["D:/b/app"])
        cand = WindowCandidate(actor="Cursor", hwnd=100, folder_name="App")
        res = resolve_member_windows("Cursor", [cand], paths, bound=True)
        self.assertEqual(res.state, WindowState.UNKNOWN)
        self.assertEqual(res.hwnd, 100)
        self.assertIn("待核对", res.reason)

    def test_unique_folder_name_with_nested_worktree_still_matches(self):
        # 主库 D:/a/App + 子目录工作树 wt1：基名 "App" 仍唯一 → match（锁定基名语义）
        cand = WindowCandidate(actor="Cursor", hwnd=100, folder_name="App")
        res = resolve_member_windows("Cursor", [cand], self.paths, bound=True)
        self.assertEqual(res.state, WindowState.IDLE)
        self.assertTrue(res.folder_matched)

    def test_folder_without_binding_is_unconfirmed(self):
        paths = ProjectPaths(repo_path="D:/a/App", worktrees=[])
        cand = WindowCandidate(actor="Cursor", hwnd=100, folder_name="App")
        res = resolve_member_windows("Cursor", [cand], paths, bound=False)
        self.assertEqual(res.state, WindowState.UNKNOWN)

    def test_no_evidence_candidate_is_capture_target(self):
        cand = WindowCandidate(actor="Cursor", hwnd=100)
        res = resolve_member_windows("Cursor", [cand], self.paths, bound=True)
        self.assertEqual(res.state, WindowState.UNKNOWN)
        self.assertEqual(res.hwnd, 100)
        self.assertIn("待核对", res.reason)

    def test_wrong_plus_unconfirmed_mentions_both(self):
        good = WindowCandidate(actor="Cursor", hwnd=100)
        bad = WindowCandidate(actor="Cursor", hwnd=101, full_path="D:/other")
        res = resolve_member_windows("Cursor", [bad, good], self.paths, bound=True)
        self.assertEqual(res.state, WindowState.UNKNOWN)
        self.assertIn("另有窗口指向其他仓库", res.reason)

    def test_project_match_beats_wrong_sibling(self):
        good = WindowCandidate(actor="Cursor", hwnd=100, full_path="D:/a/App")
        bad = WindowCandidate(actor="Cursor", hwnd=101, full_path="D:/other")
        res = resolve_member_windows("Cursor", [bad, good], self.paths, bound=True)
        self.assertEqual(res.state, WindowState.IDLE)
        self.assertEqual(res.hwnd, 100)

    def test_only_wrong_candidates_is_wrong_project(self):
        bad = WindowCandidate(actor="Cursor", hwnd=101, full_path="D:/other")
        res = resolve_member_windows("Cursor", [bad], self.paths, bound=True)
        self.assertEqual(res.state, WindowState.WRONG_PROJECT)


# ---------------------------------------------------------------------------
# 同周期 HWND 唯一性（验收 3）
# ---------------------------------------------------------------------------


class EnforceUniqueHwndTest(unittest.TestCase):
    @staticmethod
    def _res(actor, hwnd):
        return ResolvedWindow(actor=actor, state=WindowState.UNKNOWN, hwnd=hwnd)

    def test_first_claimer_keeps_later_conflicts(self):
        out = enforce_unique_hwnd([self._res("A", 100), self._res("B", 100)])
        self.assertEqual(out[0].state, WindowState.UNKNOWN)
        self.assertEqual(out[1].state, WindowState.CONFLICT)
        self.assertIn("已被成员 A 占用", out[1].reason)

    def test_team_order_decides(self):
        out = enforce_unique_hwnd([self._res("B", 100), self._res("A", 100)])
        self.assertEqual(out[0].actor, "B")
        self.assertEqual(out[1].state, WindowState.CONFLICT)
        self.assertIn("B", out[1].reason)

    def test_three_members_one_hwnd(self):
        out = enforce_unique_hwnd([self._res("A", 100), self._res("B", 100), self._res("C", 100)])
        self.assertEqual([r.state for r in out], [WindowState.UNKNOWN, WindowState.CONFLICT, WindowState.CONFLICT])

    def test_distinct_hwnds_coexist(self):
        out = enforce_unique_hwnd([self._res("A", 100), self._res("B", 200)])
        self.assertEqual([r.state for r in out], [WindowState.UNKNOWN, WindowState.UNKNOWN])

    def test_none_hwnd_passes_through(self):
        res = ResolvedWindow(actor="A", state=WindowState.ABSENT, hwnd=None)
        out = enforce_unique_hwnd([res])
        self.assertEqual(out[0].state, WindowState.ABSENT)
        self.assertIsNone(out[0].hwnd)


# ---------------------------------------------------------------------------
# 周期 glue：resolve_for_members（PM/不可观察短路、候选收集、跨成员唯一性）
# ---------------------------------------------------------------------------


class ResolveForMembersGlueTest(unittest.TestCase):
    def setUp(self):
        self.paths = make_paths()
        self.windows = [make_cursor_window()]

    def _resolve(self, members, **kwargs):
        return resolve_for_members(members, kwargs.pop("bindings", {}), self.windows, self.paths, **kwargs)

    def test_pm_short_circuits_to_unsupported(self):
        out = self._resolve([("PM", ClientType.NONE.value)], bound_actors=["PM"])
        entry = out["PM"]
        self.assertEqual(entry["state"], WindowState.UNSUPPORTED)
        self.assertIsNone(entry["hwnd"])
        self.assertIn("PM", entry["reason"])
        self.assertEqual(entry["candidates"], [])

    def test_member_without_observation_permission_is_unsupported(self):
        out = self._resolve(
            [("Cursor", ClientType.CURSOR.value)], observable_actors=["OpenCode"]
        )
        entry = out["Cursor"]
        self.assertEqual(entry["state"], WindowState.UNSUPPORTED)
        self.assertIn("观察权限", entry["reason"])

    def test_observable_none_means_ungated(self):
        out = self._resolve([("Cursor", ClientType.CURSOR.value)], observable_actors=None)
        self.assertEqual(out["Cursor"]["state"], WindowState.UNKNOWN)  # 待核对，非 unsupported

    def test_member_without_windows_is_absent(self):
        out = resolve_for_members(
            [("OpenCode", ClientType.OPENCODE.value)], {}, self.windows, self.paths
        )
        entry = out["OpenCode"]
        self.assertEqual(entry["state"], WindowState.ABSENT)
        self.assertEqual(entry["candidates"], [])

    def test_raw_enumeration_yields_unconfirmed_capture_target(self):
        out = self._resolve([("Cursor", ClientType.CURSOR.value)])
        entry = out["Cursor"]
        self.assertEqual(entry["state"], WindowState.UNKNOWN)
        self.assertEqual(entry["hwnd"], 100)
        self.assertIn("待核对", entry["reason"])
        self.assertEqual(len(entry["candidates"]), 1)

    def test_shared_hwnd_conflicts_across_members(self):
        # 验收 3：同一 HWND 不能绑两名成员（团队顺序先到先得）
        members = [("Cursor", ClientType.CURSOR.value), ("Second", ClientType.CURSOR.value)]
        out = self._resolve(members)
        self.assertEqual(out["Cursor"]["state"], WindowState.UNKNOWN)
        self.assertEqual(out["Second"]["state"], WindowState.CONFLICT)
        self.assertIn("Cursor", out["Second"]["reason"])

    def test_binding_process_and_title_hint_narrow_candidates(self):
        out = self._resolve(
            [("Cursor", ClientType.CURSOR.value)],
            bindings={"Cursor": {"process_name": "CodeBuddy CN.exe"}},
        )
        self.assertEqual(out["Cursor"]["state"], WindowState.ABSENT)

        out = self._resolve(
            [("Cursor", ClientType.CURSOR.value)],
            bindings={"Cursor": {"title_hint": "zzz"}},
        )
        self.assertEqual(out["Cursor"]["state"], WindowState.ABSENT)

        out = self._resolve(
            [("Cursor", ClientType.CURSOR.value)],
            bindings={"Cursor": {"title_hint": "Grok"}},
        )
        self.assertEqual(len(out["Cursor"]["candidates"]), 1)

    def test_resolved_entry_carries_match_flags(self):
        out = self._resolve([("Cursor", ClientType.CURSOR.value)])
        entry = out["Cursor"]
        for key in ("state", "hwnd", "reason", "candidates", "full_path_matched", "folder_matched"):
            self.assertIn(key, entry)


# ---------------------------------------------------------------------------
# 绑定 dict 契约（RT-108 验收 3 引用的精确名匹配）
# ---------------------------------------------------------------------------


class BindingDictTest(unittest.TestCase):
    def test_from_dict_defaults(self):
        binding = binding_from_dict("A", {})
        self.assertEqual(binding.client_type, ClientType.NONE.value)
        self.assertEqual(binding.submit_shortcut, "enter")
        self.assertIsNone(binding.idle_signature)
        self.assertEqual(binding.input_focus.mode, "relative_click")

    def test_round_trip(self):
        original = ParticipantBinding(
            client_type=ClientType.CURSOR.value,
            process_name="Cursor.exe",
            confirmed_project_path="D:/a/App",
            title_hint="Grok Build",
            session_hint="s",
            input_focus=InputFocus(
                mode="relative_click", offset_x_ratio=0.5, offset_y_from_bottom=0.2
            ),
            idle_signature=None,
            submit_shortcut="ctrl+enter",
            confirmed_at="2026-12-25T00:00:00+0800",
        )
        restored = binding_from_dict("A", original.to_dict())
        self.assertEqual(restored, original)

    def test_binding_key_is_exact_registered_name(self):
        participants = ["Cursor", "OpenCode", "PM"]
        self.assertTrue(binding_key_matches_participant("Cursor", participants))
        self.assertFalse(binding_key_matches_participant("cursor", participants))  # 大小写敏感
        self.assertFalse(binding_key_matches_participant("Cursor ", participants))
        self.assertTrue(binding_key_matches_participant("PM", participants))


if __name__ == "__main__":
    unittest.main()
