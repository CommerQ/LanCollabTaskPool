"""RT-104 视觉读图引擎 + RT-105 补看工具与权限网关单元测试。

覆盖 tasks.md 自动验收项：

RT-104（design.md §8.2.1）：
1. 画面未变化（四块局部图 SHA-256 不变）时不重复请求视觉模型，复用上一周期结果；
2. 置信度 < 0.80 或 evidence 为空的校验契约在 test_snapshot.py 锁定；本文件锁定
   读图失败/模型超时 → reading=None（调用方记 unknown），且**失败结果不进缓存**
   （不让坏结果冻结"画面未变"捷径），观察循环不停；
3. 后台读图不阻塞 5 秒主循环：submit 立即返回 pending，gated 模型下 poll 先 None、
   放行后拿到结果；
4. 截图失败 / 输出非图像 / 全黑或面积异常 → CaptureResult 失败（调用方记 unknown）；
5. 裁剪比例与 §8.2.1 一致（sidebar 0–28%、header 28–100% 宽 + 12% 高、composer
   校准点 ±22% 宽 ±48px、banner 贴 composer 上方 14%、chat_tail 会话区底部 35%
   仅补看）；越界钳制为零面积盒；observe/ 只留当前局部截图由 save_crops 回调承载
   （落盘策略属 store/app 接线，此处锁定回调契约与 OSError 吞掉）。

RT-105（design.md §3.3.3/§8.2.2/§8.2.3）：
1. 未打开的工具被拒绝执行（拒绝同样记入观察记录）；NEVER_PROVIDED 四件套与
   调度开关永不出现在工具表；
2. 单轮补滚/展开上限 3 次，超出后拒绝（拒绝不消耗预算，非补看工具不占预算）；
3. restore_view：无执行器 → 直接完成；执行失败/异常 → restore_failed +
   「观察后侧栏位置可能已变化」提示（轮末编排在 app/RT-202，此处锁定工具规则）；
4. 已看清（非 unknown 或无 visibility_gap）不提供补看工具；键鼠未空闲满 15 秒
   或用户正在操作窗口时不滚不展开；
5. 默认权限与 §8.2.3 一致由 test_store_and_projects.PermissionDefaultsTest 锁定
   （DEFAULT_PERMISSIONS 在 store.py），本文件不重复；
6. 观察记录含工具名/原因/结果/序号（actor+hwnd+tool+reason+ok+detail+seq），
   画面内容不入记录；sink 异常吞掉。

另锁定：click_retry 30 秒同窗间隔 + 触发 180s 确认；每次调用必须说明缺什么；
ledger_snapshot_for_model 只读切片（成员仅 4 键、next/skipped 截断 20、无敏感键）。

从仓库根目录运行::

    python -m unittest discover -s tests/runtime -p "test_*.py" -v
"""
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from runtime.observe import (  # noqa: E402
    BANNER_HEIGHT_RATIO,
    CHAT_TAIL_HEIGHT_RATIO,
    COMPOSER_HALF_HEIGHT_PX,
    COMPOSER_WIDTH_RATIO,
    HEADER_HEIGHT_RATIO,
    MAIN_REGIONS,
    PW_RENDERFULLCONTENT,
    REGION_BANNER,
    REGION_CHAT_TAIL,
    REGION_COMPOSER,
    REGION_HEADER,
    REGION_SIDEBAR,
    SIDEBAR_WIDTH_RATIO,
    VisionObserver,
    capture_is_black,
    capture_window,
    compute_crops,
    crop_image,
    crops_sha256,
)
from runtime.observe_tools import (  # noqa: E402
    CLICK_RETRY_INTERVAL_SEC,
    MAX_RECHECK_ACTIONS,
    NEVER_PROVIDED,
    RECHECK_TOOLS,
    SCROLL_NOTCHES,
    SCHEDULER_SWITCHES,
    TOOL_PERMISSIONS,
    ObservationRound,
    ToolGateway,
    ledger_snapshot_for_model,
)
from runtime.snapshot import VisionReading  # noqa: E402


def make_reading(**overrides) -> VisionReading:
    fields = dict(
        current_folder="proj", session_title="会话", generating=False,
        awaiting_user=False, blocked_reason="", composer_visible=True,
        evidence="输入框可见", confidence=0.9, source="vision",
    )
    fields.update(overrides)
    return VisionReading(**fields)


def make_image(width=64, height=48, color=(10, 20, 30)) -> Image.Image:
    return Image.new("RGB", (width, height), color)


def make_crops(color=(10, 20, 30)) -> dict:
    img = make_image(color=color)
    return {name: img.copy() for name in MAIN_REGIONS}


class FakeAnalyst:
    """立即返回的读图模型替身；finished 事件用于同步。"""

    def __init__(self, reading=None, raises=False):
        self.reading = reading if reading is not None else make_reading()
        self.raises = raises
        self.calls = []
        self.finished = threading.Event()

    def read_vision(self, encoded, extra_note=""):
        self.calls.append((encoded, extra_note))
        self.finished.set()
        if self.raises:
            raise RuntimeError("model timeout")
        return self.reading


class GatedAnalyst:
    """闸门控速的读图模型替身：验证后台执行与在途去重。"""

    def __init__(self, reading=None):
        self.reading = reading if reading is not None else make_reading()
        self.calls = 0
        self.started = threading.Event()
        self.gate = threading.Event()

    def read_vision(self, encoded, extra_note=""):
        self.calls += 1
        self.started.set()
        self.gate.wait(5)
        return self.reading


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def poll_until(observer, actor, hwnd, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        record = observer.poll(actor, hwnd)
        if record is not None:
            return record
        time.sleep(0.01)
    return None


# ===========================================================================
# RT-104：裁剪几何（验收 5）
# ===========================================================================


class RatioConstantsTest(unittest.TestCase):
    def test_locked_ratios(self):
        self.assertEqual(SIDEBAR_WIDTH_RATIO, 0.28)
        self.assertEqual(HEADER_HEIGHT_RATIO, 0.12)
        self.assertEqual(COMPOSER_WIDTH_RATIO, 0.22)
        self.assertEqual(COMPOSER_HALF_HEIGHT_PX, 48)
        self.assertEqual(BANNER_HEIGHT_RATIO, 0.14)
        self.assertEqual(CHAT_TAIL_HEIGHT_RATIO, 0.35)
        self.assertEqual(PW_RENDERFULLCONTENT, 2)
        self.assertEqual(
            MAIN_REGIONS, (REGION_SIDEBAR, REGION_HEADER, REGION_COMPOSER, REGION_BANNER)
        )


class ComputeCropsTest(unittest.TestCase):
    def test_geometry_on_round_numbers(self):
        crops = compute_crops(1000, 800, 40, 0.5, 100)
        self.assertEqual(crops[REGION_SIDEBAR], (0, 40, 280, 800))
        self.assertEqual(crops[REGION_HEADER], (280, 40, 1000, 136))
        # composer：cx=500, cy=700，±220 宽、±48px 高
        self.assertEqual(crops[REGION_COMPOSER], (280, 652, 720, 748))
        # banner：紧贴 composer 上方 14% 高（112px），顶不越过标题栏
        self.assertEqual(crops[REGION_BANNER], (280, 540, 720, 652))
        # chat_tail：会话区（标题栏以下）底部 35% 高
        self.assertEqual(crops[REGION_CHAT_TAIL], (280, 534, 1000, 800))

    def test_focus_at_left_edge_clamps_composer(self):
        crops = compute_crops(1000, 800, 40, 0.0, 100)
        self.assertEqual(crops[REGION_COMPOSER], (0, 652, 220, 748))
        self.assertEqual(crops[REGION_BANNER], (0, 540, 220, 652))

    def test_out_of_bounds_focus_yields_zero_boxes(self):
        crops = compute_crops(1000, 800, 40, 0.5, 5000)
        self.assertEqual(crops[REGION_COMPOSER], (0, 0, 0, 0))
        # composer 越界时 banner 无从贴合 → 同样零面积
        self.assertEqual(crops[REGION_BANNER], (0, 0, 0, 0))
        # 其余区域不受影响
        self.assertEqual(crops[REGION_SIDEBAR], (0, 40, 280, 800))

    def test_title_bar_height_is_clamped(self):
        crops = compute_crops(1000, 800, 5000, 0.5, 100)
        self.assertEqual(crops[REGION_SIDEBAR][1], 799)  # title = height - 1

    def test_degenerate_window_is_clamped_to_one_pixel(self):
        crops = compute_crops(0, 0, 0, 0.5, 0)
        for box in crops.values():
            l, t, r, b = box
            self.assertGreaterEqual(r, l)
            self.assertGreaterEqual(b, t)


class CropImageTest(unittest.TestCase):
    def test_zero_area_box_returns_none(self):
        self.assertIsNone(crop_image(make_image(), (0, 0, 0, 0)))
        self.assertIsNone(crop_image(make_image(), (50, 50, 10, 10)))

    def test_valid_box_crops(self):
        image = make_image(100, 80)
        cropped = crop_image(image, (10, 20, 60, 50))
        self.assertEqual(cropped.size, (50, 30))


class CaptureBlackTest(unittest.TestCase):
    def test_all_black_is_black(self):
        self.assertTrue(capture_is_black(make_image(100, 100, (0, 0, 0))))

    def test_dark_below_threshold_is_black(self):
        self.assertTrue(capture_is_black(make_image(100, 100, (5, 5, 5))))

    def test_normal_image_is_not_black(self):
        self.assertFalse(capture_is_black(make_image(100, 100, (200, 200, 200))))

    def test_tiny_or_missing_image_is_degenerate(self):
        self.assertTrue(capture_is_black(make_image(4, 4)))
        self.assertTrue(capture_is_black(None))


class CaptureWindowProbeTest(unittest.TestCase):
    """验收 4：截图失败/全黑 → 调用方记 unknown；probe 注入真实 Win32 调用。"""

    def test_probe_failure(self):
        result = capture_window(100, probe=lambda hwnd: None)
        self.assertFalse(result.ok)
        self.assertIn("PrintWindow 失败", result.reason)

    def test_probe_non_image(self):
        result = capture_window(100, probe=lambda hwnd: "not-an-image")
        self.assertFalse(result.ok)
        self.assertIn("不是图像", result.reason)

    def test_probe_all_black(self):
        result = capture_window(100, probe=lambda hwnd: make_image(100, 100, (0, 0, 0)))
        self.assertFalse(result.ok)
        self.assertIn("全黑", result.reason)

    def test_probe_valid_image(self):
        image = make_image(200, 150, (90, 90, 90))
        result = capture_window(100, probe=lambda hwnd: image)
        self.assertTrue(result.ok)
        self.assertIs(result.image, image)


class CropsSha256Test(unittest.TestCase):
    def test_identical_crops_same_hash(self):
        self.assertEqual(crops_sha256(make_crops()), crops_sha256(make_crops()))

    def test_one_pixel_change_flips_hash(self):
        crops = make_crops()
        crops[REGION_SIDEBAR] = make_image(color=(11, 20, 30))
        self.assertNotEqual(crops_sha256(crops), crops_sha256(make_crops()))

    def test_chat_tail_excluded_from_hash(self):
        base = make_crops()
        with_tail = dict(base)
        with_tail[REGION_CHAT_TAIL] = make_image(color=(200, 10, 10))
        self.assertEqual(crops_sha256(with_tail), crops_sha256(base))

    def test_missing_regions_hash_as_missing(self):
        # 缺键与显式 None 等价（都按 <missing> 计入）
        self.assertEqual(
            crops_sha256({}),
            crops_sha256({name: None for name in MAIN_REGIONS}),
        )
        partial = {name: None for name in MAIN_REGIONS}
        partial[REGION_HEADER] = make_image()
        self.assertNotEqual(crops_sha256(partial), crops_sha256({}))


class VisionObserverTest(unittest.TestCase):
    def setUp(self):
        self.observers = []

    def _observer(self, analyst, save_crops=None):
        observer = VisionObserver(analyst, save_crops=save_crops)
        self.addCleanup(observer.shutdown)
        self.observers.append(observer)
        return observer

    # -- 验收 1：画面未变不重复请求 ------------------------------------------

    def test_unchanged_picture_reuses_without_reasking(self):
        analyst = FakeAnalyst()
        observer = self._observer(analyst)
        crops = make_crops()
        record = observer.submit("Cursor", 100, crops)
        self.assertTrue(record.pending)
        self.assertTrue(analyst.finished.wait(5))
        fresh = poll_until(observer, "Cursor", 100)
        self.assertIsNotNone(fresh)
        self.assertIsNotNone(fresh.reading)
        again = observer.submit("Cursor", 100, make_crops())
        self.assertTrue(again.reused)
        self.assertIsNotNone(again.reading)  # 复用记录直接携带缓存读数
        self.assertEqual(len(analyst.calls), 1)
        self.assertIn("哈希未变", again.reason)

    def test_reused_record_carries_cached_reading(self):
        analyst = FakeAnalyst(reading=make_reading(evidence="缓存证据"))
        observer = self._observer(analyst)
        observer.submit("Cursor", 100, make_crops())
        self.assertTrue(analyst.finished.wait(5))
        poll_until(observer, "Cursor", 100)
        again = observer.submit("Cursor", 100, make_crops())
        self.assertTrue(again.reused)
        self.assertIsNotNone(again.reading)
        self.assertEqual(again.reading.evidence, "缓存证据")

    def test_changed_picture_reasks(self):
        analyst = FakeAnalyst()
        observer = self._observer(analyst)
        observer.submit("Cursor", 100, make_crops())
        self.assertTrue(analyst.finished.wait(5))
        poll_until(observer, "Cursor", 100)
        second = observer.submit("Cursor", 100, make_crops(color=(11, 20, 30)))
        self.assertFalse(second.reused)
        self.assertTrue(second.pending)
        fresh = poll_until(observer, "Cursor", 100)
        self.assertIsNotNone(fresh)
        self.assertEqual(len(analyst.calls), 2)

    # -- 验收 2/循环不停：失败不进缓存 ----------------------------------------

    def test_failed_read_is_not_cached(self):
        analyst = FakeAnalyst(raises=True)
        observer = self._observer(analyst)
        crops = make_crops()
        observer.submit("Cursor", 100, crops)
        self.assertTrue(analyst.finished.wait(5))
        fresh = poll_until(observer, "Cursor", 100)
        self.assertIsNotNone(fresh)
        self.assertIsNone(fresh.reading)  # 调用方据此记 unknown
        again = observer.submit("Cursor", 100, crops)
        self.assertFalse(again.reused)    # 坏结果没有冻结"画面未变"捷径
        # 等第二次后台读图真正完成再断言（否则与执行器竞态）
        second = poll_until(observer, "Cursor", 100)
        self.assertIsNotNone(second)
        self.assertIsNone(second.reading)
        self.assertEqual(len(analyst.calls), 2)

    def test_empty_crops_skip_model(self):
        analyst = FakeAnalyst()
        observer = self._observer(analyst)
        observer.submit("Cursor", 100, {name: None for name in MAIN_REGIONS})
        fresh = poll_until(observer, "Cursor", 100)
        self.assertIsNotNone(fresh)
        self.assertIsNone(fresh.reading)
        self.assertEqual(len(analyst.calls), 0)

    # -- 验收 3：后台执行、不阻塞主循环 ---------------------------------------

    def test_submit_never_blocks_and_poll_waits(self):
        analyst = GatedAnalyst()
        observer = self._observer(analyst)
        started = time.monotonic()
        record = observer.submit("Cursor", 100, make_crops())
        elapsed = time.monotonic() - started
        self.assertTrue(record.pending)
        self.assertLess(elapsed, 0.5)  # submit 只是入队
        self.assertTrue(analyst.started.wait(5))  # 读图确实在后台发生
        self.assertIsNone(observer.poll("Cursor", 100))  # 未完成 → None（沿用上一周期）
        analyst.gate.set()
        fresh = poll_until(observer, "Cursor", 100)
        self.assertIsNotNone(fresh)
        self.assertIsNotNone(fresh.reading)

    def test_in_flight_dedup(self):
        analyst = GatedAnalyst()
        observer = self._observer(analyst)
        observer.submit("Cursor", 100, make_crops())
        self.assertTrue(analyst.started.wait(5))
        second = observer.submit("Cursor", 100, make_crops())
        self.assertTrue(second.pending)
        self.assertIn("读图进行中", second.reason)
        self.assertEqual(analyst.calls, 1)  # 在途请求未被重复发起
        analyst.gate.set()
        fresh = poll_until(observer, "Cursor", 100)
        self.assertIsNotNone(fresh)
        self.assertEqual(analyst.calls, 1)

    def test_poll_without_pending_is_none(self):
        observer = self._observer(FakeAnalyst())
        self.assertIsNone(observer.poll("Cursor", 100))

    def test_latest_without_cache_is_none(self):
        observer = self._observer(FakeAnalyst())
        self.assertIsNone(observer.latest("Cursor", 100))

    def test_latest_returns_cached_reading(self):
        analyst = FakeAnalyst()
        observer = self._observer(analyst)
        observer.submit("Cursor", 100, make_crops())
        self.assertTrue(analyst.finished.wait(5))
        poll_until(observer, "Cursor", 100)
        cached = observer.latest("Cursor", 100)
        self.assertIsNotNone(cached)
        self.assertTrue(cached.reused)
        self.assertIn("沿用上一周期", cached.reason)

    # -- 验收 5：裁剪产出与 observe/ 落盘回调 ---------------------------------

    def test_prepare_and_save_controls_chat_tail(self):
        saved = []
        observer = self._observer(FakeAnalyst(), save_crops=lambda actor, crops: saved.append((actor, crops)))
        image = make_image(400, 300, (80, 80, 80))
        crops = observer.prepare_and_save("Cursor", image, 20, 0.5, 30)
        self.assertNotIn(REGION_CHAT_TAIL, crops)
        self.assertEqual(set(crops), set(MAIN_REGIONS))
        self.assertEqual(saved[-1][0], "Cursor")
        crops_with_tail = observer.prepare_and_save(
            "Cursor", image, 20, 0.5, 30, include_tail=True
        )
        self.assertIn(REGION_CHAT_TAIL, crops_with_tail)

    def test_save_crops_oserror_is_swallowed(self):
        def boom(actor, crops):
            raise OSError("disk full")

        observer = self._observer(FakeAnalyst(), save_crops=boom)
        crops = observer.prepare_and_save("Cursor", make_image(200, 150), 10, 0.5, 20)
        self.assertEqual(set(crops), set(MAIN_REGIONS))  # 落盘尽力而为，观察继续


# ===========================================================================
# RT-105：工具表与权限网关
# ===========================================================================


def all_perms(**overrides) -> dict:
    perms = {
        "observe_capture": True, "vision_assist": True, "observe_scroll": True,
        "observe_expand": True, "switch_session": True, "restore_window": True,
        "move_onscreen": True, "click_retry": True, "click_approve": True,
        "scroll_file_tree": True,
    }
    perms.update(overrides)
    return perms


class ToolTableTest(unittest.TestCase):
    def test_tool_permission_table_locked(self):
        self.assertEqual(
            TOOL_PERMISSIONS,
            {
                "capture_window": "observe_capture",
                "crop_region": "observe_capture",
                "read_vision": "vision_assist",
                "scroll_pane": "observe_scroll",
                "expand_folded": "observe_expand",
                "restore_view": None,           # 轮末必做（8.2.2 rule 5）
                "switch_session": "switch_session",
                "restore_window": "restore_window",
                "move_onscreen": "move_onscreen",
                "click_retry": "click_retry",
                "click_approve": "click_approve",
                "scroll_file_tree": "scroll_file_tree",
                "read_ledger_snapshot": None,   # 运行时预读，模型只看快照
            },
        )

    def test_never_provided_locked(self):
        self.assertEqual(NEVER_PROVIDED, frozenset({"click", "type", "send", "run_pool_write"}))
        # 永不提供的名字不得出现在工具权限表里
        self.assertFalse(NEVER_PROVIDED & set(TOOL_PERMISSIONS))

    def test_scheduler_switches_are_not_tools(self):
        self.assertEqual(
            SCHEDULER_SWITCHES,
            frozenset({"auto_send", "wake_architect_batch", "send_codex", "send_vscode_agent"}),
        )
        self.assertFalse(SCHEDULER_SWITCHES & set(TOOL_PERMISSIONS))

    def test_rule_constants_locked(self):
        self.assertEqual(SCROLL_NOTCHES, 3)
        self.assertEqual(MAX_RECHECK_ACTIONS, 3)
        self.assertEqual(CLICK_RETRY_INTERVAL_SEC, 30.0)
        self.assertEqual(RECHECK_TOOLS, frozenset({"scroll_pane", "expand_folded"}))


class OpenToolNamesTest(unittest.TestCase):
    """验收 1/4：工具面按权限与观察状态开合。"""

    def test_all_open_when_fully_permitted_and_unknown(self):
        gateway = ToolGateway(all_perms())
        offered = gateway.open_tool_names(observation_unknown=True, visibility_gap="侧栏被截断")
        self.assertEqual(set(offered), set(TOOL_PERMISSIONS))

    def test_closed_permission_withholds_tool(self):
        gateway = ToolGateway(all_perms(observe_scroll=False))
        offered = gateway.open_tool_names(observation_unknown=True, visibility_gap="x")
        self.assertNotIn("scroll_pane", offered)
        self.assertIn("expand_folded", offered)

    def test_clear_observation_withholds_recheck_tools(self):
        # 已经看清就不再滚：非 unknown 或无缺口都不提供补看工具
        gateway = ToolGateway(all_perms())
        self.assertNotIn(
            "scroll_pane", gateway.open_tool_names(observation_unknown=False, visibility_gap="x")
        )
        self.assertNotIn(
            "scroll_pane", gateway.open_tool_names(observation_unknown=True, visibility_gap="  ")
        )
        offered = gateway.open_tool_names(observation_unknown=True, visibility_gap="侧栏被截断")
        self.assertIn("scroll_pane", offered)

    def test_ungated_tools_always_offered(self):
        gateway = ToolGateway({})
        offered = gateway.open_tool_names(observation_unknown=False, visibility_gap="")
        self.assertEqual(set(offered), {"restore_view", "read_ledger_snapshot"})

    def test_schemas_require_reason(self):
        gateway = ToolGateway(all_perms())
        schemas = gateway.tool_schemas(observation_unknown=True, visibility_gap="侧栏被截断")
        self.assertEqual({s["function"]["name"] for s in schemas}, set(TOOL_PERMISSIONS))
        for schema in schemas:
            self.assertEqual(schema["type"], "function")
            self.assertTrue(schema["function"]["description"])
            self.assertEqual(schema["function"]["parameters"]["required"], ["reason"])


class GatewayRefusalTest(unittest.TestCase):
    """验收 1/6：拒绝路径与观察记录。"""

    def setUp(self):
        self.round = ObservationRound(actor="Cursor", hwnd=100, visibility_gap="侧栏被截断")
        self.records = []
        self.gateway = ToolGateway(all_perms(), record_sink=self.records.append)

    def test_never_provided_refused_and_recorded(self):
        for tool in sorted(NEVER_PROVIDED):
            with self.subTest(tool=tool):
                result = self.gateway.execute(tool, self.round, {"reason": "x"})
                self.assertFalse(result.ok)
                self.assertEqual(result.detail, "该工具不提供")
        self.assertEqual(len(self.records), len(NEVER_PROVIDED))

    def test_scheduler_switch_refused(self):
        for tool in sorted(SCHEDULER_SWITCHES):
            with self.subTest(tool=tool):
                result = self.gateway.execute(tool, self.round, {"reason": "x"})
                self.assertFalse(result.ok)
                self.assertEqual(result.detail, "该工具不提供")

    def test_unknown_tool_refused(self):
        result = self.gateway.execute("format_c_drive", self.round, {"reason": "x"})
        self.assertFalse(result.ok)
        self.assertEqual(result.detail, "未知工具")

    def test_missing_reason_refused_for_every_tool(self):
        # 每次调用必须说明当前屏缺什么（8.2.2 rule 7）——包括 restore_view
        for tool in ("scroll_pane", "restore_view", "click_retry"):
            with self.subTest(tool=tool):
                result = self.gateway.execute(tool, self.round, {})
                self.assertFalse(result.ok)
                self.assertEqual(result.detail, "缺少原因说明，拒绝执行")

    def test_closed_permission_refused_with_key_name(self):
        gateway = ToolGateway(all_perms(observe_scroll=False))
        round_state = ObservationRound(actor="Cursor", hwnd=100)
        result = gateway.execute(
            "scroll_pane", round_state, {"reason": "侧栏截断"}, idle_seconds=30.0
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.detail, "权限 observe_scroll 未打开，拒绝执行")

    def test_permission_closed_mid_project_stops_calls(self):
        # 权限关闭后下一周期停止调用：网关每次执行都现读权限表
        gateway = ToolGateway(all_perms())
        round_state = ObservationRound(actor="Cursor", hwnd=100)
        calls = []
        gateway.actions["scroll_pane"] = lambda **kw: calls.append(kw) or True
        first = gateway.execute("scroll_pane", round_state, {"reason": "x"}, idle_seconds=30.0)
        self.assertTrue(first.ok)
        gateway.permissions["observe_scroll"] = False
        second = gateway.execute("scroll_pane", round_state, {"reason": "x"}, idle_seconds=30.0)
        self.assertFalse(second.ok)
        self.assertEqual(len(calls), 1)

    def test_records_carry_tool_reason_and_sequence(self):
        # 验收 6：观察记录含工具名与原因；画面内容不入记录
        self.gateway.execute("scroll_pane", self.round, {"reason": "侧栏截断"}, idle_seconds=30.0)
        self.gateway.execute("unknown_tool", self.round, {"reason": "y"})
        entries = self.round.calls
        self.assertEqual([e["tool"] for e in entries], ["scroll_pane", "unknown_tool"])
        self.assertEqual([e["seq"] for e in entries], [0, 1])
        for entry, record in zip(entries, self.records):
            self.assertEqual(
                set(record), {"actor", "hwnd", "tool", "reason", "ok", "detail", "seq"}
            )
            self.assertEqual(record["actor"], "Cursor")
            self.assertEqual(record["hwnd"], 100)
            self.assertEqual(record["reason"], entry["reason"])

    def test_record_sink_exception_swallowed(self):
        def boom(record):
            raise RuntimeError("sink down")

        gateway = ToolGateway(all_perms(), record_sink=boom)
        round_state = ObservationRound(actor="Cursor", hwnd=100)
        result = gateway.execute("restore_view", round_state, {"reason": "本轮结束"})
        self.assertTrue(result.ok)  # sink 异常不影响工具结果


class GatewayActionTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.round = ObservationRound(actor="Cursor", hwnd=100, visibility_gap="侧栏被截断")
        self.gateway = ToolGateway(all_perms(), clock=self.clock)
        # ToolGateway 构造时复制 actions——直接接它的内部表才能注入执行器
        self.actions = self.gateway.actions

    def test_success_requires_reread_and_passes_args_without_reason(self):
        seen = []

        def scroll(**kwargs):
            seen.append(kwargs)
            return True

        self.actions["scroll_pane"] = scroll
        result = self.gateway.execute(
            "scroll_pane", self.round, {"reason": "侧栏截断", "target": "sidebar", "notches": 3},
            idle_seconds=30.0,
        )
        self.assertTrue(result.ok)
        self.assertTrue(result.requires_reread)  # 8.2.2 rule 3：动作后必须重新截图读图
        self.assertEqual(result.detail, "动作完成，需重新截图读图")
        self.assertEqual(seen, [{"target": "sidebar", "notches": 3}])  # reason 不进动作参数

    def test_action_false_is_failure(self):
        self.actions["scroll_pane"] = lambda **kw: False
        result = self.gateway.execute("scroll_pane", self.round, {"reason": "x"}, idle_seconds=30.0)
        self.assertFalse(result.ok)
        self.assertEqual(result.detail, "动作执行失败")
        self.assertEqual(self.round.actions_used, 0)  # 失败不消耗预算

    def test_action_exception_is_failure(self):
        def boom(**kw):
            raise ValueError("bad args")

        self.actions["scroll_pane"] = boom
        result = self.gateway.execute("scroll_pane", self.round, {"reason": "x"}, idle_seconds=30.0)
        self.assertFalse(result.ok)
        self.assertIn("bad args", result.detail)

    def test_unwired_action_is_accepted_for_observer_layer(self):
        result = self.gateway.execute("capture_window", self.round, {"reason": "重截"})
        self.assertTrue(result.ok)
        self.assertIn("观察层执行", result.detail)
        self.assertTrue(result.requires_reread)

    def test_recheck_budget_exhausted(self):
        # 验收 2：单轮补滚/展开最多 3 次
        self.actions["scroll_pane"] = lambda **kw: True
        self.actions["expand_folded"] = lambda **kw: True
        for tool in ("scroll_pane", "expand_folded", "scroll_pane"):
            result = self.gateway.execute(tool, self.round, {"reason": "x"}, idle_seconds=30.0)
            self.assertTrue(result.ok)
        self.assertEqual(self.round.recheck_budget_left, 0)
        fourth = self.gateway.execute("scroll_pane", self.round, {"reason": "x"}, idle_seconds=30.0)
        self.assertFalse(fourth.ok)
        self.assertIn("已达 3 次上限", fourth.detail)

    def test_non_recheck_tools_do_not_consume_budget(self):
        self.actions["switch_session"] = lambda **kw: True
        for _ in range(3):
            result = self.gateway.execute("switch_session", self.round, {"reason": "点回本项目会话"})
            self.assertTrue(result.ok)
        self.assertEqual(self.round.recheck_budget_left, MAX_RECHECK_ACTIONS)
        self.assertEqual(self.round.actions_used, 0)

    def test_user_on_window_blocks_recheck(self):
        # 验收 4：用户正在操作该窗口时不滚不展开
        result = self.gateway.execute(
            "scroll_pane", self.round, {"reason": "x"},
            idle_seconds=60.0, user_on_window=True,
        )
        self.assertFalse(result.ok)
        self.assertIn("不滚不展开", result.detail)

    def test_idle_below_15s_blocks_recheck(self):
        result = self.gateway.execute(
            "scroll_pane", self.round, {"reason": "x"}, idle_seconds=14.9
        )
        self.assertFalse(result.ok)
        self.assertIn("键鼠未空闲满 15 秒", result.detail)
        allowed = self.gateway.execute("scroll_pane", self.round, {"reason": "x"}, idle_seconds=15.0)
        self.assertTrue(allowed.ok)  # 无执行器 → 受理路径
        unknown_idle = self.gateway.execute("scroll_pane", self.round, {"reason": "x"}, idle_seconds=None)
        self.assertTrue(unknown_idle.ok)

    def test_click_retry_interval_and_confirmation(self):
        self.actions["click_retry"] = lambda **kw: True
        first = self.gateway.execute("click_retry", self.round, {"reason": "画面是失败重试条"})
        self.assertTrue(first.ok)
        self.assertTrue(first.requires_reread)
        self.assertTrue(first.triggers_confirmation)  # 进入 180s 确认（design.md 8.4）
        self.assertIn("180s 确认", first.detail)
        self.assertEqual(self.round.last_click_retry_at, 1000.0)

        too_soon = self.gateway.execute("click_retry", self.round, {"reason": "还是重试条"})
        self.assertFalse(too_soon.ok)
        self.assertIn("至少间隔 30 秒", too_soon.detail)

        self.clock.now = 1000.0 + CLICK_RETRY_INTERVAL_SEC - 0.1
        still_soon = self.gateway.execute("click_retry", self.round, {"reason": "x"})
        self.assertFalse(still_soon.ok)

        self.clock.now = 1000.0 + CLICK_RETRY_INTERVAL_SEC
        later = self.gateway.execute("click_retry", self.round, {"reason": "x"})
        self.assertTrue(later.ok)

    def test_click_retry_does_not_consume_recheck_budget(self):
        self.actions["click_retry"] = lambda **kw: True
        self.gateway.execute("click_retry", self.round, {"reason": "x"})
        self.assertEqual(self.round.recheck_budget_left, MAX_RECHECK_ACTIONS)


class GatewayRestoreViewTest(unittest.TestCase):
    """验收 3：restore_view 的三条路径。"""

    def setUp(self):
        self.round = ObservationRound(actor="Cursor", hwnd=100)
        self.records = []
        self.gateway = ToolGateway(all_perms(), record_sink=self.records.append)
        # 同上：接网关内部动作表（构造时复制外部字典）
        self.actions = self.gateway.actions

    def test_without_executor_marks_restored(self):
        result = self.gateway.execute("restore_view", self.round, {"reason": "本轮结束"})
        self.assertTrue(result.ok)
        self.assertTrue(self.round.restored)
        self.assertEqual(self.records[-1]["detail"], "视图恢复完成")
        self.assertEqual(self.records[-1]["reason"], "本轮结束")

    def test_failed_restore_sets_hint_flag(self):
        self.actions["restore_view"] = lambda **kw: False
        result = self.gateway.execute("restore_view", self.round, {"reason": "本轮结束"})
        self.assertFalse(result.ok)
        self.assertTrue(result.restore_failed)
        self.assertTrue(self.round.restore_failed)
        self.assertEqual(result.detail, "观察后侧栏位置可能已变化")
        self.assertFalse(self.round.restored)

    def test_restore_exception_is_failure_not_crash(self):
        def boom(**kw):
            raise RuntimeError("win32 gone")

        self.actions["restore_view"] = boom
        result = self.gateway.execute("restore_view", self.round, {"reason": "本轮结束"})
        self.assertFalse(result.ok)
        self.assertTrue(result.restore_failed)


class LedgerSnapshotForModelTest(unittest.TestCase):
    """read_ledger_snapshot 的只读切片契约。"""

    def _data(self, next_count=25):
        return {
            "ledger": {
                "project": "Demo",
                "summary": {"open_count": 2, "done_count": 5},
                "next_items": [{"task_id": f"T{i}"} for i in range(next_count)],
                "skipped_items": [{"task_id": "S1"}],
            },
            "members": [
                {"actor": "Cursor", "window_state": "idle", "schedule_state": "observe",
                 "ready_actions": ["claim"], "hwnd": 100, "wait": {"secret": "x"}}
            ],
        }

    def test_slice_fields_and_truncation(self):
        out = ledger_snapshot_for_model(self._data())
        self.assertEqual(out["project"], "Demo")
        self.assertEqual(out["open_count"], 2)
        self.assertEqual(out["done_count"], 5)
        self.assertEqual(len(out["next"]), 20)  # 截断到 20
        self.assertEqual(out["skipped"], [{"task_id": "S1"}])

    def test_member_slice_excludes_sensitive_keys(self):
        out = ledger_snapshot_for_model(self._data())
        self.assertEqual(
            set(out["members"][0]), {"actor", "window_state", "schedule_state", "ready_actions"}
        )

    def test_accepts_to_dict_objects(self):
        data = self._data(next_count=1)

        class Stub:
            def to_dict(self):
                return data

        out = ledger_snapshot_for_model(Stub())
        self.assertEqual(out["project"], "Demo")
        self.assertEqual(len(out["next"]), 1)

    def test_empty_input_defaults(self):
        out = ledger_snapshot_for_model(None)
        self.assertEqual(
            out, {"project": "", "open_count": 0, "done_count": 0,
                  "next": [], "skipped": [], "members": []}
        )


if __name__ == "__main__":
    unittest.main()
