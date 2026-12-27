"""RT-004 phase-zero core rules: read-only ledger protocol (RT-003, design.md section 4).

Covers acceptance items ⑨-⑱: --repo before the subcommand, truncation
circuit breaker, snapshot_changed circuit breaker, PM exemption from
--watch, --watch being mandatory, watch.ready classification and
ready_count semantics, lease expiry hints, old pool recognition, CLI error
text displayed verbatim, and the 15-second CLI timeout. Also covers the
skill search order / explicit-path priority / script-not-found rules (⑥⑦⑧)
and the git worktree normalization helpers for the multi-entry case (②),
since those functions live in runtime/ledger.py.

Run from repo root:
    env -u PYTHONPATH .venv/Scripts/python.exe -m unittest discover -s tests/runtime -p "test_ledger_protocol.py" -v
"""

import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.ledger import (  # noqa: E402
    CLI_TIMEOUT_SEC,
    DEFAULT_LEASE_HOURS,
    LedgerClient,
    LedgerError,
    classify_watch_ready,
    find_task_pool,
    lease_expired,
    list_worktrees,
    normalize_repo_with_git,
    parse_cli_error,
    pool_is_initialized,
    skill_search_dirs,
)
from runtime.store import normalize_repo_path  # noqa: E402

import helpers  # noqa: E402  (sibling module under tests/runtime/)


class FakePoolTestCase(unittest.TestCase):
    """Base: temp repo + fake task_pool.py CLI + a wired LedgerClient."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.pool_dir = self.base / "pool"
        helpers.write_fake_task_pool(self.pool_dir)
        self.client = helpers.make_ledger_client(str(self.repo), self.pool_dir)


class ArgvRepoFirstTest(FakePoolTestCase):
    """⑨ --repo 位于子命令前，且只放行只读命令。"""

    def test_repo_flag_precedes_subcommand(self):
        argv = self.client.build_argv(["team"])
        self.assertEqual(argv[0], sys.executable)
        self.assertEqual(Path(argv[1]).name, "task_pool.py")
        self.assertEqual(argv[2], "--repo")
        self.assertEqual(argv[3], str(self.repo))
        self.assertEqual(argv[4], "team")
        # --repo 一定在子命令之前，且紧随其后是仓库路径
        self.assertLess(argv.index("--repo"), argv.index("team"))
        self.assertEqual(argv[argv.index("--repo") + 1], str(self.repo))

    def test_repo_flag_position_for_every_read_only_command(self):
        for args in (
            ["status", "--summary"],
            ["status", "--next", "--limit", "100"],
            ["list", "--limit", "100", "--offset", "0"],
            ["show", "T-1", "--brief"],
            ["status", "--actor", "Cursor", "--watch"],
        ):
            argv = self.client.build_argv(args)
            repo_index = argv.index("--repo")
            self.assertEqual(argv[repo_index + 1], str(self.repo))
            self.assertLess(repo_index, argv.index(args[0]))

    def test_write_commands_refused(self):
        # 白名单在 run() 入口强制执行（assert_read_only），子进程根本不会启动
        for forbidden in ("claim", "init", "baseline", "migrate", "reclaim"):
            with self.assertRaises(LedgerError) as ctx:
                self.client.run([forbidden])
            self.assertIn("Refusing to run non-read-only pool command", str(ctx.exception))
            self.assertIn(forbidden, str(ctx.exception))

    def test_unlisted_command_refused_as_unknown(self):
        # "send" 不在只读白名单、也不在已知写命令清单 → Unknown
        with self.assertRaises(LedgerError) as ctx:
            self.client.run(["send"])
        self.assertIn("Unknown pool command", str(ctx.exception))

    def test_unknown_command_rejected(self):
        with self.assertRaises(LedgerError) as ctx:
            LedgerClient.assert_read_only(["frobnicate"])
        self.assertIn("Unknown pool command", str(ctx.exception))

    def test_empty_args_rejected(self):
        with self.assertRaises(LedgerError) as ctx:
            LedgerClient.assert_read_only([])
        self.assertIn("Empty pool CLI invocation", str(ctx.exception))


class SkillSearchOrderTest(unittest.TestCase):
    """⑥ skill 目录搜索顺序：.agents → .cursor → codex → opencode → codebuddy → workbuddy。"""

    @staticmethod
    def _env(home, *, codex=None, opencode_cfg=None, xdg=None):
        env = {"USERPROFILE": str(home)}
        if codex is not None:
            env["CODEX_HOME"] = str(codex)
        if opencode_cfg is not None:
            env["OPENCODE_CONFIG_DIR"] = str(opencode_cfg)
        if xdg is not None:
            env["XDG_CONFIG_HOME"] = str(xdg)
        return env

    def test_full_env_dir_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            home = tmp / "home"
            home.mkdir()
            cx = tmp / "cx"
            oc = tmp / "oc"
            dirs = skill_search_dirs(self._env(home, codex=cx, opencode_cfg=oc))
            self.assertEqual(
                [str(d) for d in dirs],
                [
                    str(home / ".agents" / "skills"),
                    str(home / ".cursor" / "skills"),
                    str(cx / "skills"),
                    # OPENCODE_CONFIG_DIR 直接指向 opencode 的配置目录本身
                    # （opencode 语义：skills/ 就在该目录下）
                    str(oc / "skills"),
                    str(home / ".codebuddy" / "skills"),
                    str(home / ".workbuddy" / "skills"),
                ],
            )

    def test_xdg_config_home_used_for_opencode_when_no_explicit_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            home = tmp / "home"
            home.mkdir()
            xdg = tmp / "xdg"
            dirs = skill_search_dirs(self._env(home, xdg=xdg))
            self.assertEqual(str(dirs[3]), str(xdg / "opencode" / "skills"))

    def test_opencode_defaults_under_home_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            home = tmp / "home"
            home.mkdir()
            dirs = skill_search_dirs(self._env(home))
            self.assertEqual(str(dirs[3]), str(home / ".config" / "opencode" / "skills"))

    def test_find_task_pool_prefers_first_existing_dir_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            home = tmp / "home"
            agents_script = home / ".agents" / "skills" / "lan-collab-task-pool" / "scripts" / "task_pool.py"
            cursor_script = home / ".cursor" / "skills" / "lan-collab-task-pool" / "scripts" / "task_pool.py"
            agents_script.parent.mkdir(parents=True)
            cursor_script.parent.mkdir(parents=True)
            agents_script.write_text("# A\n", encoding="utf-8")
            cursor_script.write_text("# B\n", encoding="utf-8")
            repo = tmp / "repo"
            repo.mkdir()
            env = self._env(home)

            # .agents 在 .cursor 之前 → 即使两者都存在也取前者
            self.assertEqual(find_task_pool(repo, (), env=env), agents_script)
            agents_script.unlink()
            self.assertEqual(find_task_pool(repo, (), env=env), cursor_script)


class ExplicitPathPriorityTest(unittest.TestCase):
    """⑦ 显式路径优先于 skill 目录；显式路径不存在则回退。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.skill_script = self.home / ".agents" / "skills" / "lan-collab-task-pool" / "scripts" / "task_pool.py"
        self.skill_script.parent.mkdir(parents=True)
        self.skill_script.write_text("# skill copy\n", encoding="utf-8")
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.env = {"USERPROFILE": str(self.home)}

    def test_explicit_existing_path_wins_over_skill_dirs(self):
        explicit = self.base / "explicit" / "task_pool.py"
        explicit.parent.mkdir(parents=True)
        explicit.write_text("# explicit\n", encoding="utf-8")
        self.assertEqual(find_task_pool(self.repo, (explicit,), env=self.env), explicit)

    def test_missing_explicit_path_falls_back_to_skill_dirs(self):
        missing = self.base / "nowhere" / "task_pool.py"
        self.assertEqual(find_task_pool(self.repo, (missing,), env=self.env), self.skill_script)

    def test_repo_own_script_is_last_resort(self):
        # 无显式路径、无 skill 目录命中 → 仓库自带 scripts/task_pool.py
        empty_home = self.base / "empty_home"
        empty_home.mkdir()
        repo_script = self.repo / "scripts" / "task_pool.py"
        repo_script.parent.mkdir(parents=True)
        repo_script.write_text("# repo copy\n", encoding="utf-8")
        self.assertEqual(
            find_task_pool(self.repo, (), env={"USERPROFILE": str(empty_home)}),
            repo_script,
        )


class ScriptNotFoundTest(unittest.TestCase):
    """⑧ 找不到脚本 → find_task_pool 返回 None（停止调度，提示用户指定路径）。"""

    def test_returns_none_when_nothing_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            home = tmp / "home"
            home.mkdir()  # 空的 home：六个 skill 目录都不存在
            repo = tmp / "repo"
            repo.mkdir()  # 仓库里也没有 scripts/task_pool.py
            self.assertIsNone(find_task_pool(repo, (), env={"USERPROFILE": str(home)}))

    def test_client_without_pool_refuses_to_run(self):
        # 单测层面的“停止调度”信号：未配置 task_pool.py 时拒绝构造 argv
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            client = LedgerClient(str(repo), sys.executable, None)
            with self.assertRaises(LedgerError) as ctx:
                client.build_argv(["team"])
            self.assertIn("task_pool.py path is not configured", str(ctx.exception))


class TruncationCircuitBreakerTest(FakePoolTestCase):
    """⑩ status --next 结果被截断 → 熔断，本周期禁止送令（design.md 4.2 规则 1）。"""

    def test_next_count_greater_than_visible_blocks_sending(self):
        helpers.set_response(
            self.pool_dir, "status_next",
            helpers.next_payload([{"id": "T-1"}], next_count=42),
        )
        facts = self.client.read_cycle(want_human=False)
        self.assertTrue(facts.send_blocked)
        self.assertIn("截断", facts.send_block_reason)
        self.assertEqual(facts.next_count, 42)
        self.assertEqual([row.get("id") for row in facts.next_items], ["T-1"])

    def test_skipped_count_greater_than_visible_blocks_sending(self):
        helpers.set_response(
            self.pool_dir, "status_next",
            helpers.next_payload([], skipped_items=[], skipped_count=5),
        )
        facts = self.client.read_cycle()
        self.assertTrue(facts.send_blocked)
        self.assertIn("截断", facts.send_block_reason)

    def test_full_page_does_not_block(self):
        helpers.set_response(
            self.pool_dir, "status_next",
            helpers.next_payload([{"id": "T-1"}, {"id": "T-2"}]),
        )
        facts = self.client.read_cycle()
        self.assertFalse(facts.send_blocked)
        self.assertEqual(facts.send_block_reason, "")


class SnapshotChangedCircuitBreakerTest(FakePoolTestCase):
    """⑪ snapshot_changed 同样熔断（两次读取之间账本被改动 → 只刷新界面）。"""

    def test_snapshot_changed_blocks_sending(self):
        helpers.set_response(
            self.pool_dir, "status_next",
            helpers.next_payload([], snapshot_changed=True),
        )
        facts = self.client.read_cycle()
        self.assertTrue(facts.send_blocked)
        self.assertIn("快照", facts.send_block_reason)

    def test_snapshot_unchanged_full_page_allows_sending(self):
        helpers.set_response(
            self.pool_dir, "status_next",
            helpers.next_payload([{"id": "T-9"}]),
        )
        facts = self.client.read_cycle()
        self.assertFalse(facts.send_blocked)


class PMExemptFromWatchTest(FakePoolTestCase):
    """⑫ PM 豁免 --watch：直接调用抛错；read_cycle 轮询时跳过 PM。"""

    def test_watch_pm_raises(self):
        with self.assertRaises(LedgerError) as ctx:
            self.client.watch("PM")
        self.assertIn("PM is exempt", str(ctx.exception))

    def test_read_cycle_never_polls_pm(self):
        helpers.set_response(self.pool_dir, "team", helpers.team_payload(["PM", "Cursor"]))
        facts = self.client.read_cycle()
        self.assertNotIn("PM", facts.watches)
        self.assertIn("Cursor", facts.watches)
        # 子进程侧也没有任何一次带 PM 的调用
        for argv in helpers.invocation_args(self.pool_dir):
            self.assertNotIn("PM", argv)


class WatchMandatoryTest(FakePoolTestCase):
    """⑬ 轮询成员必须带 --watch（不带会走推荐页，运行时禁用，design.md 4.2 规则 6）。"""

    def test_watch_argv_always_includes_watch_flag(self):
        self.client.watch("Cursor")
        argv_lists = helpers.invocation_args(self.pool_dir)
        self.assertTrue(argv_lists)
        argv = argv_lists[-1]
        self.assertEqual(argv[-4:], ["status", "--actor", "Cursor", "--watch"])

    def test_watch_requires_actor(self):
        with self.assertRaises(LedgerError) as ctx:
            self.client.watch("")
        self.assertIn("watch requires an actor", str(ctx.exception))


class WatchReadyClassificationTest(unittest.TestCase):
    """⑭ watch.ready 分类与 ready_count 语义（design.md 4.2 规则 7）。"""

    def test_full_visible_set_no_truncation(self):
        ready = [
            helpers.ready_item("resume", "T-1"),
            helpers.ready_item("claim", "T-2"),
            helpers.ready_item("merge", "T-3"),
            helpers.ready_item("review", "T-4"),
            helpers.ready_item("fix_notes", "T-5"),
        ]
        result = classify_watch_ready({"action": "continue", "ready": ready, "ready_count": 5})
        self.assertEqual(result["ready_count"], 5)
        self.assertFalse(result["visible_truncated"])
        self.assertFalse(result["fix_notes_unknown"])
        self.assertTrue(result["has_resume"])
        self.assertTrue(result["has_claim"])
        self.assertTrue(result["has_merge"])
        self.assertTrue(result["has_review"])
        self.assertTrue(result["has_fix_notes"])
        self.assertTrue(result["work_ready"])
        self.assertFalse(result["add_batch_standalone"])
        self.assertEqual(result["unknown_actions"], [])

    def test_truncated_without_fix_notes_marks_unknown(self):
        # standalone 判定只看 resume/reclaim/fix_notes 是否共存（design.md 4.2 规则 8），
        # claim/merge/review 不影响 standalone
        ready = [
            helpers.ready_item("claim", "T-2"),
            helpers.ready_item("merge", "T-3"),
            helpers.ready_item("review", "T-4"),
            helpers.ready_item("add_batch", "T-5"),
        ]
        result = classify_watch_ready({"action": "continue", "ready": ready, "ready_count": 7})
        self.assertTrue(result["visible_truncated"])
        self.assertTrue(result["fix_notes_unknown"])
        self.assertTrue(result["add_batch_standalone"])
        self.assertFalse(result["has_fix_notes"])
        self.assertTrue(result["work_ready"])  # claim 也算可开工

    def test_add_batch_not_standalone_when_resume_present(self):
        ready = [helpers.ready_item("resume", "T-1"), helpers.ready_item("add_batch", "T-5")]
        result = classify_watch_ready({"ready": ready, "ready_count": 2})
        self.assertTrue(result["has_add_batch"])
        self.assertFalse(result["add_batch_standalone"])

    def test_truncated_with_fix_notes_visible_not_unknown(self):
        ready = [helpers.ready_item(a) for a in ("resume", "claim", "merge", "review", "fix_notes")]
        result = classify_watch_ready({"ready": ready, "ready_count": 7})
        self.assertTrue(result["visible_truncated"])
        self.assertFalse(result["fix_notes_unknown"])

    def test_ready_count_defaults_to_visible_length(self):
        ready = [helpers.ready_item("resume"), helpers.ready_item("claim")]
        result = classify_watch_ready({"ready": ready})
        self.assertEqual(result["ready_count"], 2)
        self.assertFalse(result["visible_truncated"])

    def test_ready_count_zero_never_truncated(self):
        ready = [helpers.ready_item("resume")]
        result = classify_watch_ready({"ready": ready, "ready_count": 0})
        self.assertEqual(result["ready_count"], 0)
        self.assertFalse(result["visible_truncated"])

    def test_work_ready_only_for_actionable_states(self):
        result = classify_watch_ready({"ready": [helpers.ready_item("review"), helpers.ready_item("merge")]})
        self.assertFalse(result["work_ready"])
        result = classify_watch_ready({"ready": [helpers.ready_item("reclaim")]})
        self.assertTrue(result["work_ready"])

    def test_unknown_actions_collected(self):
        result = classify_watch_ready({"ready": [helpers.ready_item("weird_action"), helpers.ready_item("resume")]})
        self.assertEqual(result["unknown_actions"], ["weird_action"])

    def test_passthrough_fields(self):
        payload = {
            "action": "wait",
            "ready": [],
            "ready_count": 0,
            "wait": {"reason": "lease", "seconds": 30},
            "allowed": ["review"],
            "reason": "busy",
            "text": "文案",
        }
        result = classify_watch_ready(payload)
        self.assertEqual(result["action"], "wait")
        self.assertEqual(result["wait"], {"reason": "lease", "seconds": 30})
        self.assertEqual(result["allowed"], ["review"])
        self.assertEqual(result["reason"], "busy")
        self.assertEqual(result["text"], "文案")


class LeaseExpiryTest(FakePoolTestCase):
    """⑮ 租约到期 → 只提示可回收，运行时绝不代调 reclaim（design.md 4.2 规则 5）。"""

    NOW = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)

    def test_expired_when_older_than_lease_hours(self):
        self.assertTrue(lease_expired("2026-12-24T00:00:00Z", 12, now=self.NOW))

    def test_not_expired_within_lease_window(self):
        self.assertFalse(lease_expired("2026-12-25T08:00:00Z", 12, now=self.NOW))

    def test_boundary_exactly_lease_hours_is_not_expired(self):
        # lease_expired 用严格 > ：恰好等于租约时长不算过期
        self.assertFalse(lease_expired("2026-12-25T00:00:00Z", 12, now=self.NOW))

    def test_just_past_boundary_is_expired(self):
        self.assertTrue(lease_expired("2026-12-24T23:59:59Z", 12, now=self.NOW))

    def test_naive_iso_assumed_utc(self):
        self.assertTrue(lease_expired("2026-12-24T00:00:00", 12, now=self.NOW))

    def test_default_lease_is_twelve_hours(self):
        self.assertEqual(DEFAULT_LEASE_HOURS, 12)
        self.assertTrue(lease_expired("2026-12-24T00:00:00Z", None, now=self.NOW))
        self.assertFalse(lease_expired("2026-12-25T08:00:00Z", None, now=self.NOW))

    def test_empty_or_invalid_claimed_at_never_expired(self):
        self.assertFalse(lease_expired("", 12, now=self.NOW))
        self.assertFalse(lease_expired(None, 12, now=self.NOW))
        self.assertFalse(lease_expired("not-a-date", 12, now=self.NOW))

    def test_read_cycle_surfaces_lease_hint_from_show_brief(self):
        claimed = (datetime.now(timezone.utc) - timedelta(hours=13)).isoformat()
        helpers.set_response(
            self.pool_dir, "list",
            {"tasks": [{"id": "T-1", "status": "in_progress", "owner": "Cursor"}], "next_offset": None},
        )
        helpers.set_response(
            self.pool_dir, "show",
            {"T-1": {"id": "T-1", "status": "in_progress", "owner": "Cursor",
                     "claimed_at": claimed, "lease_hours": 12}},
        )
        facts = self.client.read_cycle()
        self.assertEqual(len(facts.lease_hints), 1)
        self.assertEqual(facts.lease_hints[0]["task_id"], "T-1")
        self.assertEqual(facts.lease_hints[0]["hint"], "租约已过期，可回收（运行时不代调 reclaim）")

    def test_non_in_progress_rows_are_not_shown(self):
        helpers.set_response(
            self.pool_dir, "list",
            {"tasks": [{"id": "T-2", "status": "blocked", "owner": "Cursor"}], "next_offset": None},
        )
        facts = self.client.read_cycle()
        self.assertEqual(facts.lease_hints, [])
        for argv in helpers.invocation_args(self.pool_dir):
            self.assertNotIn("show", argv)


class OldPoolRecognitionTest(unittest.TestCase):
    """⑯ 旧任务池识别：新版 .lan-collab/state/tasks.json 或旧版 docs/tasks/tasks.json。"""

    def test_new_pool_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".lan-collab" / "state").mkdir(parents=True)
            (repo / ".lan-collab" / "state" / "tasks.json").write_text("{}", encoding="utf-8")
            self.assertTrue(pool_is_initialized(repo))

    def test_legacy_pool_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "docs" / "tasks").mkdir(parents=True)
            (repo / "docs" / "tasks" / "tasks.json").write_text("{}", encoding="utf-8")
            self.assertTrue(pool_is_initialized(repo))

    def test_no_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "README.md").write_text("x", encoding="utf-8")
            self.assertFalse(pool_is_initialized(repo))

    def test_empty_repo_path(self):
        self.assertFalse(pool_is_initialized(""))
        self.assertFalse(pool_is_initialized(None))


class CliErrorVerbatimTest(FakePoolTestCase):
    """⑰ CLI 错误文本原样展示：不翻译、不截断、不美化（design.md 4.2 规则 10）。"""

    CUSTOM_TEXT = "任务池未初始化：请先在仓库根运行 init（自定义错误文案，必须原样展示）"

    def test_run_raises_with_verbatim_error_text(self):
        helpers.set_config_value(self.pool_dir, "fail_commands", ["team"])
        helpers.set_config_value(self.pool_dir, "fail", {"error_text": self.CUSTOM_TEXT, "exit_code": 1})
        with self.assertRaises(LedgerError) as ctx:
            self.client.run(["team"])
        self.assertEqual(str(ctx.exception), self.CUSTOM_TEXT)
        self.assertIn("error", ctx.exception.raw or "")

    def test_parse_cli_error_variants(self):
        self.assertEqual(parse_cli_error('{"error": "boom"}', ""), "boom")
        self.assertEqual(parse_cli_error("raw stderr text", ""), "raw stderr text")
        self.assertEqual(parse_cli_error("", '{"error": "from stdout"}'), "from stdout")
        self.assertEqual(parse_cli_error("   ", "   "), "task pool CLI failed without an error message")
        self.assertEqual(parse_cli_error('{"not_error": 1}', ""), '{"not_error": 1}')
        self.assertEqual(parse_cli_error("", "not json"), "not json")

    def test_read_cycle_captures_watch_error_verbatim(self):
        helpers.set_config_value(self.pool_dir, "fail_actors", ["Cursor"])
        helpers.set_config_value(
            self.pool_dir, "fail", {"error_text": "Cursor 忙：租约未到期（自定义文案）", "exit_code": 1},
        )
        helpers.set_response(self.pool_dir, "team", helpers.team_payload(["Cursor"]))
        facts = self.client.read_cycle()
        self.assertEqual(facts.watches, {})
        # read_cycle 把各失败以 "; " 拼接成单个字符串存到 facts.error
        self.assertEqual(facts.error, "watch Cursor: Cursor 忙：租约未到期（自定义文案）")

    def test_non_json_stdout_raises(self):
        helpers.set_config_value(self.pool_dir, "raw_stdout_commands", {"team": "hello not json"})
        with self.assertRaises(LedgerError) as ctx:
            self.client.run(["team"])
        self.assertIn("non-JSON output", str(ctx.exception))

    def test_empty_stdout_raises(self):
        helpers.set_config_value(self.pool_dir, "empty_output_commands", ["team"])
        with self.assertRaises(LedgerError) as ctx:
            self.client.run(["team"])
        self.assertIn("empty output", str(ctx.exception))


class TimeoutTest(FakePoolTestCase):
    """⑱ CLI 默认 15 秒超时；小 timeout_sec 快速验证超时路径。"""

    def test_default_timeout_constant_is_fifteen_seconds(self):
        self.assertEqual(CLI_TIMEOUT_SEC, 15.0)

    def test_client_default_timeout_is_fifteen_seconds(self):
        client = LedgerClient(str(self.repo), sys.executable, self.pool_dir / "task_pool.py")
        self.assertEqual(client.timeout_sec, 15.0)

    def test_slow_cli_is_killed_after_timeout(self):
        helpers.set_config_value(self.pool_dir, "delay_sec", 10)
        client = helpers.make_ledger_client(str(self.repo), self.pool_dir, timeout_sec=1)
        started = time.monotonic()
        with self.assertRaises(LedgerError) as ctx:
            client.run(["team"])
        elapsed = time.monotonic() - started
        self.assertIn("timed out", str(ctx.exception))
        # 假 CLI 睡 10 秒；1 秒超时应远早于睡眠结束就杀掉子进程
        self.assertLess(elapsed, 8.0)


class WorktreeGitTest(unittest.TestCase):
    """② 同仓库多 worktree：git 归一化把 worktree 解析回主仓库，list_worktrees 枚举全部入口。"""

    @classmethod
    def setUpClass(cls):
        if shutil.which("git") is None:
            raise unittest.SkipTest("git not available on this host")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.main_repo = self.base / "main_repo"
        self.main_repo.mkdir()
        self._git(self.main_repo, "init", "-q")
        (self.main_repo / "file.txt").write_text("hello", encoding="utf-8")
        self._git(self.main_repo, "add", "-A")
        self._git(self.main_repo, "-c", "user.name=rt", "-c", "user.email=rt@lan.test",
                  "commit", "-q", "-m", "init")
        self.worktree = self.main_repo / ".worktrees" / "feat"
        self._git(self.main_repo, "worktree", "add", "-q", "-b", "feature", str(self.worktree))

    def _git(self, cwd, *args):
        result = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError("git {} failed: {}".format(list(args), result.stderr))

    def test_worktree_normalizes_to_main_repo(self):
        self.assertEqual(
            normalize_repo_with_git(str(self.worktree)),
            normalize_repo_path(str(self.main_repo)),
        )

    def test_plain_repo_normalization_is_identity(self):
        self.assertEqual(
            normalize_repo_with_git(str(self.main_repo)),
            normalize_repo_path(str(self.main_repo)),
        )

    def test_list_worktrees_lists_all_entries(self):
        entries = list_worktrees(str(self.main_repo))
        self.assertIn(normalize_repo_path(str(self.main_repo)), entries)
        self.assertIn(normalize_repo_path(str(self.worktree)), entries)

    def test_non_repo_path_falls_back_to_normalization(self):
        plain = self.base / "not_a_repo"
        plain.mkdir()
        self.assertEqual(normalize_repo_with_git(str(plain)), normalize_repo_path(str(plain)))


class ReadCycleBasicsTest(FakePoolTestCase):
    """read_cycle 的其余契约：--human 原样文本、list 分页、truncated 标志。"""

    def test_human_status_is_raw_text_not_json(self):
        helpers.set_response(self.pool_dir, "status_human", "阶段：空闲（自定义中文文案）")
        facts = self.client.read_cycle(want_human=True)
        self.assertEqual(facts.human_text.strip(), "阶段：空闲（自定义中文文案）")
        # CLI 侧确实收到了 --human
        human_calls = [argv for argv in helpers.invocation_args(self.pool_dir) if "--human" in argv]
        self.assertTrue(human_calls)

    def test_get_next_sets_truncated_flag(self):
        helpers.set_response(self.pool_dir, "status_next", helpers.next_payload([{"id": "T-1"}], next_count=2))
        data = self.client.get_next()
        self.assertTrue(data["truncated"])

    def test_list_open_follows_next_offset_pages(self):
        helpers.set_config_value(
            self.pool_dir, "list_pages",
            {
                "0": {"tasks": [{"id": "T-1"}, {"id": "T-2"}], "next_offset": 100},
                "100": {"tasks": [{"id": "T-3"}], "next_offset": None},
            },
        )
        rows = self.client.list_open()
        self.assertEqual([row.get("id") for row in rows], ["T-1", "T-2", "T-3"])
        list_calls = [argv for argv in helpers.invocation_args(self.pool_dir) if argv[:1] == [] or "list" in argv]
        offsets = []
        for argv in helpers.invocation_args(self.pool_dir):
            if "list" in argv and "--offset" in argv:
                offsets.append(argv[argv.index("--offset") + 1])
        self.assertEqual(offsets, ["0", "100"])


if __name__ == "__main__":
    unittest.main()
