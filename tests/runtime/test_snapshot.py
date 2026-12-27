"""RT-001 数据契约单元测试：快照哈希、枚举值、绑定、确认、视觉载荷（design.md §5.3/§7/§8.4/§9）。

覆盖 tasks.md RT-001 自动验收项：

1. 仅时间戳变化时 ``GlobalSnapshot.content_hash()`` 保持不变
   （``taken_at`` 与嵌套 ``updated_at`` / ``created_at`` 均被剥离）；
2. 任一成员状态、任务列表、待处理项、视觉字段或观察来源变化时哈希立即变更；
3. ``PendingConfirmation`` 能记录 ``merge`` / ``reclaim``、``baseline_in_progress``
   和送令时的 ``open_count``；
4. ``GlobalSnapshot`` 不含密钥、剪贴板原文和截图像素（递归键扫描 + HWND 不落快照）。

同时锁定数据模型表面：WindowState / ScheduleState / WakeType / ClientType
枚举值与 design 原文一致；ParticipantBinding 字段表与"idle_signature 第一期
为 None、HWND 不持久化"；§8.2.1 视觉载荷校验（置信度下限 0.80、证据非空、
布尔字段必须为布尔）；LedgerFacts 派生属性；canonical_json 的键序稳定、
非 ASCII 保留、紧凑分隔符。

本文件补齐 RT-001 验收项的测试位（tasks.md 计划清单未单列 snapshot 测试文件，
与 test_inject.py 同属计划外新增，见 docs/monitor/coverage-audit.md）。

从仓库根目录运行::

    python -m unittest discover -s tests/runtime -p "test_*.py" -v
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.snapshot import (  # noqa: E402
    VISION_CONFIDENCE_FLOOR,
    AskUserItem,
    ClientType,
    GlobalSnapshot,
    InputFocus,
    LedgerFacts,
    MemberSnapshot,
    ParticipantBinding,
    PendingConfirmation,
    ScheduleState,
    VisionReading,
    WakeType,
    WindowState,
    canonical_json,
    strip_timestamps,
    validate_vision_payload,
)

# ---------------------------------------------------------------------------
# 构造 helpers
# ---------------------------------------------------------------------------


def make_member(actor="Cursor", **overrides) -> MemberSnapshot:
    fields = dict(
        actor=actor,
        roles=["developer"],
        client_type=ClientType.CURSOR.value,
        observable=True,
        bindable=True,
        window_state=WindowState.IDLE,
        window_reason="输入就绪且会话属于本项目",
        vision=VisionReading(
            current_folder="proj",
            session_title="s",
            generating=False,
            awaiting_user=False,
            blocked_reason="",
            composer_visible=True,
            evidence="输入框可见",
            confidence=0.9,
            source="vision",
        ),
        schedule_state=ScheduleState.OBSERVE,
        ready_actions=["claim"],
        ready_count=1,
        in_progress_task_ids=[],
    )
    fields.update(overrides)
    return MemberSnapshot(**fields)


def make_snapshot(**overrides) -> GlobalSnapshot:
    ledger = LedgerFacts(
        project="Demo",
        participants=["Cursor", "OpenCode"],
        summary={"open_count": 2, "open_by_status": {"pending": 1, "in_progress": 1}},
        next_items=[{"task_id": "DEV-101", "action": "claim", "actor": "Cursor"}],
        next_count=1,
        rows=[{"id": "DEV-101", "status": "pending", "updated_at": "2026-12-25T10:00:00+0800"}],
        initialized=True,
    )
    fields = dict(
        project_id="demo-abcdef123456",
        repo_path="D:/a/App",
        taken_at="2026-12-25T20:00:00+0800",
        initialized=True,
        ledger=ledger,
        members=[make_member()],
        ask_user=[
            AskUserItem(
                kind="fix_notes", text="补说明", actor="Cursor",
                task_id="DEV-101", created_at="2026-12-25T19:00:00+0800",
            )
        ],
        holds={},
        explanation="",
        explanation_source="fact-summary",
    )
    fields.update(overrides)
    return GlobalSnapshot(**fields)


def walk_keys(obj):
    """递归收集 dict 键名。"""
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield str(key)
            yield from walk_keys(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from walk_keys(item)


# ---------------------------------------------------------------------------
# 验收 1-2：content_hash 稳定性与敏感性
# ---------------------------------------------------------------------------


class ContentHashTest(unittest.TestCase):
    def test_hash_is_64_hex_chars(self):
        digest = make_snapshot().content_hash()
        self.assertEqual(len(digest), 64)
        int(digest, 16)  # 合法十六进制

    def test_identical_content_hashes_identically(self):
        self.assertEqual(make_snapshot().content_hash(), make_snapshot().content_hash())

    def test_taken_at_change_keeps_hash(self):
        snapshot = make_snapshot()
        before = snapshot.content_hash()
        snapshot.taken_at = "2026-12-25T21:30:00+0800"
        self.assertEqual(snapshot.content_hash(), before)

    def test_nested_timestamps_keeps_hash(self):
        # rows 里的 updated_at 与 ask_user 的 created_at 都是时间戳键
        snapshot = make_snapshot()
        before = snapshot.content_hash()
        snapshot.ledger.rows[0]["updated_at"] = "2026-12-25T18:00:00+0800"
        snapshot.ask_user[0].created_at = "2026-12-25T19:30:00+0800"
        self.assertEqual(snapshot.content_hash(), before)

    def test_member_window_state_change_flips_hash(self):
        snapshot = make_snapshot()
        before = snapshot.content_hash()
        snapshot.members[0].window_state = WindowState.BUSY
        self.assertNotEqual(snapshot.content_hash(), before)

    def test_member_schedule_state_change_flips_hash(self):
        snapshot = make_snapshot()
        before = snapshot.content_hash()
        snapshot.members[0].schedule_state = ScheduleState.WAKE_WORK
        self.assertNotEqual(snapshot.content_hash(), before)

    def test_ready_actions_change_flips_hash(self):
        snapshot = make_snapshot()
        before = snapshot.content_hash()
        snapshot.members[0].ready_actions = ["claim", "merge"]
        self.assertNotEqual(snapshot.content_hash(), before)

    def test_task_list_change_flips_hash(self):
        snapshot = make_snapshot()
        before = snapshot.content_hash()
        snapshot.ledger.rows[0]["status"] = "in_progress"
        self.assertNotEqual(snapshot.content_hash(), before)

    def test_next_items_change_flips_hash(self):
        snapshot = make_snapshot()
        before = snapshot.content_hash()
        snapshot.ledger.next_items = []
        snapshot.ledger.next_count = 0
        self.assertNotEqual(snapshot.content_hash(), before)

    def test_ask_user_change_flips_hash(self):
        snapshot = make_snapshot()
        before = snapshot.content_hash()
        snapshot.ask_user.append(
            AskUserItem(kind="wake_timeout", text="叫醒超时", actor="Cursor")
        )
        self.assertNotEqual(snapshot.content_hash(), before)
        snapshot.ask_user.clear()
        self.assertNotEqual(snapshot.content_hash(), before)

    def test_vision_field_change_flips_hash(self):
        snapshot = make_snapshot()
        before = snapshot.content_hash()
        snapshot.members[0].vision.evidence = "停止按钮可见"
        self.assertNotEqual(snapshot.content_hash(), before)

    def test_vision_source_change_flips_hash(self):
        # 验收 2 的"观察来源"
        snapshot = make_snapshot()
        before = snapshot.content_hash()
        snapshot.members[0].vision.source = "cached"
        self.assertNotEqual(snapshot.content_hash(), before)

    def test_vision_absence_change_flips_hash(self):
        snapshot = make_snapshot()
        before = snapshot.content_hash()
        snapshot.members[0].vision = None
        self.assertNotEqual(snapshot.content_hash(), before)

    def test_observation_ready_flag_flips_hash(self):
        snapshot = make_snapshot()
        before = snapshot.content_hash()
        snapshot.window_observation_ready = True
        self.assertNotEqual(snapshot.content_hash(), before)

    def test_holds_change_flips_hash(self):
        snapshot = make_snapshot()
        before = snapshot.content_hash()
        snapshot.holds["Cursor"] = {"actor": "Cursor", "action": "wake_work"}
        self.assertNotEqual(snapshot.content_hash(), before)


# ---------------------------------------------------------------------------
# 数据模型表面：枚举值锁定（RT-001 描述原文）
# ---------------------------------------------------------------------------


class EnumContractsTest(unittest.TestCase):
    def test_window_state_values(self):
        self.assertEqual(
            {s.value for s in WindowState},
            {"unsupported", "absent", "unbound", "wrong_project", "conflict",
             "user_active", "busy", "awaiting_user", "idle", "unknown"},
        )

    def test_schedule_state_values(self):
        self.assertEqual(
            {s.value for s in ScheduleState},
            {"observe", "wake_work", "wake_review", "wake_architect", "hold", "ask_user"},
        )

    def test_wake_type_values(self):
        self.assertEqual(
            {w.value for w in WakeType},
            {"claim", "resume", "reclaim", "merge", "review", "architect_batch"},
        )

    def test_client_type_values(self):
        self.assertEqual(
            {c.value for c in ClientType},
            {"none", "cursor", "codebuddy", "workbuddy", "workbuddy_ai",
             "opencode", "codex", "vscode_agent"},
        )


# ---------------------------------------------------------------------------
# 绑定契约（RT-001：HWND 不持久化；idle_signature 第一期 None）
# ---------------------------------------------------------------------------


class BindingContractsTest(unittest.TestCase):
    def test_to_dict_field_table_locked(self):
        binding = ParticipantBinding(client_type=ClientType.CURSOR.value)
        self.assertEqual(
            set(binding.to_dict()),
            {"client_type", "process_name", "confirmed_project_path", "title_hint",
             "session_hint", "input_focus", "idle_signature", "submit_shortcut",
             "confirmed_at"},
        )

    def test_hwnd_never_persisted(self):
        binding = ParticipantBinding()
        self.assertNotIn("hwnd", binding.to_dict())

    def test_defaults(self):
        binding = ParticipantBinding()
        self.assertEqual(binding.client_type, ClientType.NONE.value)
        self.assertIsNone(binding.idle_signature)  # 第一期 idle_signature 为 null
        self.assertEqual(binding.submit_shortcut, "enter")
        self.assertEqual(binding.input_focus.mode, "relative_click")

    def test_round_trip_with_input_focus(self):
        original = ParticipantBinding(
            client_type=ClientType.OPENCODE.value,
            process_name="opencode-desktop.exe",
            confirmed_project_path="D:/a/App",
            title_hint="OpenCode",
            session_hint="s",
            input_focus=InputFocus(
                mode="relative_click", offset_x_ratio=0.25, offset_y_from_bottom=0.1
            ),
            submit_shortcut="ctrl+enter",
            confirmed_at="2026-12-25T20:00:00+0800",
        )
        self.assertEqual(ParticipantBinding.from_dict(original.to_dict()), original)


# ---------------------------------------------------------------------------
# 验收 3：PendingConfirmation
# ---------------------------------------------------------------------------


class PendingConfirmationTest(unittest.TestCase):
    def test_defaults(self):
        pending = PendingConfirmation(receipt_id="r1", actor="Cursor", hwnd=200, wake_type="claim")
        self.assertEqual(pending.timeout_sec, 180.0)
        self.assertEqual(pending.sent_at, 0.0)
        self.assertEqual(pending.baseline_in_progress, [])
        self.assertEqual(pending.baseline_open_count, 0)

    def test_from_dict_defaults(self):
        pending = PendingConfirmation.from_dict({})
        self.assertEqual(pending.wake_type, WakeType.CLAIM.value)
        self.assertEqual(pending.hwnd, 0)
        self.assertEqual(pending.timeout_sec, 180.0)

    def test_merge_and_reclaim_recordable(self):
        # 验收 3：merge / reclaim 均可记录，且带基线
        for wake in ("merge", "reclaim"):
            with self.subTest(wake=wake):
                pending = PendingConfirmation(
                    receipt_id="r1", actor="Cursor", hwnd=200, wake_type=wake,
                    target_task_ids=["DEV-101"], baseline_in_progress=["DEV-099"],
                    baseline_open_count=3, sent_at=123.5,
                )
                restored = PendingConfirmation.from_dict(pending.to_dict())
                self.assertEqual(restored, pending)
                self.assertEqual(restored.wake_type, wake)
                self.assertEqual(restored.baseline_in_progress, ["DEV-099"])
                self.assertEqual(restored.baseline_open_count, 3)

    def test_full_round_trip(self):
        pending = PendingConfirmation(
            receipt_id="abc", actor="OpenCode", hwnd=777, wake_type="architect_batch",
            target_task_ids=["DES-002"], baseline_in_progress=[], baseline_open_count=5,
            sent_at=99.0, timeout_sec=180.0,
        )
        self.assertEqual(PendingConfirmation.from_dict(pending.to_dict()), pending)


# ---------------------------------------------------------------------------
# 验收 4：快照不含密钥、剪贴板原文、截图像素
# ---------------------------------------------------------------------------


class NoSecretsNoPixelsTest(unittest.TestCase):
    FORBIDDEN = ("api_key", "password", "secret", "token", "clipboard",
                 "pixel", "screenshot", "image", "hwnd")

    def test_snapshot_keys_carry_no_sensitive_payload(self):
        snapshot = make_snapshot()
        snapshot.members[0].hwnd = 200  # 即使内存里有 HWND，也不得进入快照
        keys = list(walk_keys(snapshot.to_dict()))
        for key in keys:
            lowered = key.casefold()
            for forbidden in self.FORBIDDEN:
                self.assertNotIn(forbidden, lowered, f"快照出现敏感键 {key}")

    def test_member_dict_excludes_hwnd(self):
        member = make_member(hwnd=200)
        self.assertNotIn("hwnd", member.to_dict())

    def test_vision_dict_has_no_pixel_payload(self):
        keys = set(walk_keys(VisionReading(evidence="e").to_dict()))
        self.assertEqual(
            keys,
            {"current_folder", "session_title", "generating", "awaiting_user",
             "blocked_reason", "composer_visible", "evidence", "confidence", "source"},
        )


# ---------------------------------------------------------------------------
# §8.2.1 视觉载荷校验（数据契约的一部分）
# ---------------------------------------------------------------------------


class VisionPayloadValidationTest(unittest.TestCase):
    def _payload(self, **overrides):
        data = {
            "current_folder": "proj",
            "session_title": "s",
            "generating": False,
            "awaiting_user": False,
            "blocked_reason": "",
            "composer_visible": True,
            "evidence": "输入框可见",
            "confidence": 0.9,
        }
        data.update(overrides)
        return data

    def test_floor_constant_locked(self):
        self.assertEqual(VISION_CONFIDENCE_FLOOR, 0.80)

    def test_valid_payload(self):
        reading = validate_vision_payload(self._payload())
        self.assertIsNotNone(reading)
        self.assertEqual(reading.current_folder, "proj")
        self.assertTrue(reading.composer_visible)
        self.assertEqual(reading.confidence, 0.9)
        self.assertEqual(reading.source, "vision")  # 缺省来源

    def test_custom_source_preserved(self):
        reading = validate_vision_payload(self._payload(source="cached"))
        self.assertEqual(reading.source, "cached")

    def test_confidence_boundary_accepted(self):
        self.assertIsNotNone(validate_vision_payload(self._payload(confidence=0.80)))

    def test_low_confidence_rejected(self):
        self.assertIsNone(validate_vision_payload(self._payload(confidence=0.79)))

    def test_confidence_out_of_range_rejected(self):
        for value in (1.5, -0.1):
            with self.subTest(confidence=value):
                self.assertIsNone(validate_vision_payload(self._payload(confidence=value)))

    def test_missing_confidence_rejected(self):
        payload = self._payload()
        del payload["confidence"]
        self.assertIsNone(validate_vision_payload(payload))

    def test_empty_evidence_rejected(self):
        for evidence in ("", "   "):
            with self.subTest(evidence=evidence):
                self.assertIsNone(validate_vision_payload(self._payload(evidence=evidence)))

    def test_missing_evidence_rejected(self):
        payload = self._payload()
        del payload["evidence"]
        self.assertIsNone(validate_vision_payload(payload))

    def test_non_bool_fields_rejected(self):
        for name in ("generating", "awaiting_user", "composer_visible"):
            with self.subTest(field=name):
                payload = self._payload()
                payload[name] = "yes"
                self.assertIsNone(validate_vision_payload(payload))
                del payload[name]
                self.assertIsNone(validate_vision_payload(payload))  # 缺失也拒绝

    def test_non_dict_rejected(self):
        for payload in (None, "x", [], 42):
            with self.subTest(payload=payload):
                self.assertIsNone(validate_vision_payload(payload))


# ---------------------------------------------------------------------------
# LedgerFacts 派生属性
# ---------------------------------------------------------------------------


class LedgerFactsTest(unittest.TestCase):
    def test_open_count(self):
        self.assertEqual(LedgerFacts(summary={"open_count": 3}).open_count, 3)
        self.assertEqual(LedgerFacts().open_count, 0)
        self.assertEqual(LedgerFacts(summary={"open_count": None}).open_count, 0)

    def test_open_by_status_is_copy(self):
        facts = LedgerFacts(summary={"open_by_status": {"pending": 1}})
        result = facts.open_by_status
        result["pending"] = 99
        self.assertEqual(facts.open_by_status, {"pending": 1})
        self.assertEqual(LedgerFacts().open_by_status, {})


# ---------------------------------------------------------------------------
# canonical_json / strip_timestamps
# ---------------------------------------------------------------------------


class CanonicalJsonTest(unittest.TestCase):
    def test_strip_timestamps_recursive(self):
        data = {
            "taken_at": "t", "created_at": "t", "confirmed_at": "t", "sent_at": "t",
            "generated_at": "t", "last_opened_at": "t", "observed_at": "t",
            "resolved_at": "t", "updated_at": "t", "kept": {"nested_updated_at": "x",
            "items": [{"taken_at": "t", "id": 1}]},
        }
        stripped = strip_timestamps(data)
        self.assertEqual(set(stripped), {"kept"})
        self.assertEqual(set(stripped["kept"]), {"nested_updated_at", "items"})
        self.assertEqual(set(stripped["kept"]["items"][0]), {"id"})

    def test_key_order_stable(self):
        self.assertEqual(canonical_json({"a": 1, "b": 2}), canonical_json({"b": 2, "a": 1}))

    def test_non_ascii_preserved(self):
        self.assertIn("中文", canonical_json({"k": "中文"}))

    def test_compact_separators(self):
        self.assertEqual(canonical_json({"a": 1}), '{"a":1}')


# ---------------------------------------------------------------------------
# GlobalSnapshot 杂项契约
# ---------------------------------------------------------------------------


class GlobalSnapshotMiscTest(unittest.TestCase):
    def test_member_lookup(self):
        snapshot = make_snapshot()
        self.assertIsNotNone(snapshot.member("Cursor"))
        self.assertIsNone(snapshot.member("nobody"))

    def test_to_dict_top_level_keys_locked(self):
        self.assertEqual(
            set(make_snapshot().to_dict()),
            {"project_id", "repo_path", "taken_at", "initialized", "ledger", "members",
             "ask_user", "holds", "explanation", "explanation_source",
             "auto_send_enabled", "paused", "window_observation_ready", "ledger_error"},
        )

    def test_ledger_subdict_keys_locked(self):
        ledger = make_snapshot().to_dict()["ledger"]
        self.assertEqual(
            set(ledger),
            {"project", "participants", "roles", "pools", "merge_owner", "summary",
             "next_items", "skipped_items", "next_count", "skipped_count", "human_text",
             "watches", "rows", "lease_hints", "send_blocked", "send_block_reason",
             "initialized", "error"},
        )

    def test_ask_user_item_keys_locked(self):
        item = make_snapshot().ask_user[0].to_dict()
        self.assertEqual(
            set(item), {"kind", "text", "actor", "task_id", "hold_key", "created_at"}
        )


if __name__ == "__main__":
    unittest.main()
