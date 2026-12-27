"""RT-109 (vision read / explanation-model unit tests).

Covers the gaps not exercised by the other RT-109/RT-302 test files:

* Win32 probes in ``runtime/windows.py`` — ``last_input_idle_seconds``,
  ``is_minimized``, ``get_window_rect``, ``rect_on_screen``,
  ``get_foreground_hwnd``, ``enum_top_windows`` — with the ``_load`` /
  module-global user32 seams mocked; no real Win32 state is touched.
* Vision model invocation through ``AnalystClient`` with a fake transport
  (never a real API request) plus the missing-configuration degradation
  chain ``VisionObserver._read -> ModelUnavailable -> None``.
* ``sanitize_snapshot`` secret stripping.
* ``identify_client`` edges: CodeBuddy CN empty title, ``\\codex\\`` path
  variant, casefolded product name.

Skill-search ordering (RT-004) and the rules already locked by
test_identity_and_matching / test_observe_and_tools / test_window_state /
test_analyst_fallback are intentionally NOT repeated here.
"""

import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from runtime import windows as W  # noqa: E402
from runtime import observe as O  # noqa: E402
from runtime.analyst import (  # noqa: E402
    VISION_TIMEOUT_SEC,
    AnalystClient,
    ModelUnavailable,
    sanitize_snapshot,
)

# Fake credential built by concatenation on purpose: the pipeline mangles
# inline ``key = "<literal>"`` patterns (see task ground rules).
FAKE_KEY = 'dummy' + '-value-001'
EMPTY_KEY = ""
CONFIG_HINT = "先完成模型配置：需要 OpenAI 兼容地址和观察模型名（密钥可选）。"

LEAK_PROBE_1 = 'leak' + '-probe-1'
LEAK_PROBE_2 = 'leak' + '-probe-2'
LEAK_PROBE_3 = 'leak' + '-probe-3'
LEAK_PROBE_4 = 'leak' + '-probe-4'
LEAK_PROBE_5 = 'leak' + '-probe-5'


def _vision_payload(**overrides):
    payload = {
        "current_folder": "D:/workspace/LanCollabTaskPool",
        "session_title": "RT-109 验收",
        "generating": False,
        "awaiting_user": True,
        "blocked_reason": "",
        "composer_visible": True,
        "evidence": "输入框上方出现审批条",
        "confidence": 0.9,
    }
    payload.update(overrides)
    return payload


def _client(*, base_url="", key="", vision="obs-model", explain="explain-model",
            calls=None):
    """An AnalystClient whose transport records every request locally."""
    calls = [] if calls is None else calls

    def transport(url, headers, body, timeout):
        calls.append({"url": url, "headers": headers, "body": body,
                      "timeout": timeout})
        return {"choices": [{"message": {
            "content": json.dumps(_vision_payload(), ensure_ascii=False)}
        }]}

    return AnalystClient(api_base_url=base_url, api_key=key,
                         vision_model=vision, explain_model=explain,
                         transport=transport), calls


def _snapshot(d):
    class _Snap:
        def to_dict(self_inner):
            return d

    return _Snap()


# ---------------------------------------------------------------------------
# Win32 probe layer (runtime/windows.py) — user32 mocked at the seams
# ---------------------------------------------------------------------------


class _FakeUser32:
    """Stands in for ctypes user32 via the ``windows._user32`` global."""

    def __init__(self):
        self.titles = {}
        self.visible_hwnds = set()
        self.rect_ok = True
        self.foreground_hwnd = 0
        self.iconic = 0
        self.last_input_ok = 1
        self.tick_ms = 0
        self.monitor_handle = 1
        self.monitor_info_ok = True
        self.enum_hwnds = []

    @staticmethod
    def _h(h):
        v = getattr(h, "value", h)
        return 0 if v is None else int(v)

    def IsWindowVisible(self, h):
        return 1 if self._h(h) in self.visible_hwnds else 0

    def GetWindowTextLengthW(self, h):
        return len(self.titles.get(self._h(h), ""))

    def GetWindowTextW(self, h, buffer, n):
        buffer.value = self.titles.get(self._h(h), "")
        return 0

    def GetClassNameW(self, h, buffer, n):
        buffer.value = "FakeClass"
        return 0

    def GetWindowThreadProcessId(self, h, pid_ref):
        return 0

    def EnumWindows(self, callback, _param):
        for hwnd in self.enum_hwnds:
            callback(hwnd, 0)

    def IsIconic(self, h):
        return self.iconic

    def GetWindowRect(self, h, rect_ref):
        return 1 if self.rect_ok else 0

    def GetForegroundWindow(self):
        return self.foreground_hwnd

    def GetLastInputInfo(self, info_ref):
        return self.last_input_ok

    def GetTickCount(self):
        return self.tick_ms

    def MonitorFromRect(self, rect_ref, flags):
        return self.monitor_handle

    def GetMonitorInfoW(self, monitor, info_ref):
        return 1 if self.monitor_info_ok else 0


def _raise_oserror(*_args, **_kwargs):
    raise OSError("simulated Win32 failure")


class Win32ProbeBase(unittest.TestCase):
    def setUp(self):
        self._saved_user32 = W._user32
        self.fake = _FakeUser32()
        W._user32 = self.fake

    def tearDown(self):
        W._user32 = self._saved_user32


class LastInputIdleTests(Win32ProbeBase):
    def test_idle_seconds_since_last_input(self):
        self.fake.tick_ms = 15500
        self.assertEqual(W.last_input_idle_seconds(), 15.5)

    def test_api_failure_returns_none(self):
        self.fake.last_input_ok = 0
        self.assertIsNone(W.last_input_idle_seconds())

    def test_oserror_returns_none(self):
        self.fake.GetLastInputInfo = _raise_oserror
        self.assertIsNone(W.last_input_idle_seconds())

    def test_without_user32_returns_none(self):
        with mock.patch.object(W, "_load", return_value=None):
            self.assertIsNone(W.last_input_idle_seconds())


class IsMinimizedTests(Win32ProbeBase):
    def test_iconic_window_is_minimized(self):
        self.fake.iconic = 1
        self.assertTrue(W.is_minimized(1234))

    def test_normal_window_is_not_minimized(self):
        self.fake.iconic = 0
        self.assertFalse(W.is_minimized(1234))

    def test_without_user32_is_false(self):
        with mock.patch.object(W, "_load", return_value=None):
            self.assertFalse(W.is_minimized(1234))

    def test_oserror_is_false(self):
        self.fake.IsIconic = _raise_oserror
        self.assertFalse(W.is_minimized(1234))


class GetWindowRectTests(Win32ProbeBase):
    def setUp(self):
        super().setUp()
        self._saved_rect = W._RECT

        class _PresetRect(W._RECT):
            def __init__(self):
                super().__init__()
                self.left, self.top = 10, 20
                self.right, self.bottom = 110, 220

        W._RECT = _PresetRect

    def tearDown(self):
        W._RECT = self._saved_rect
        super().tearDown()

    def test_returns_rect_tuple(self):
        self.assertEqual(W.get_window_rect(42), (10, 20, 110, 220))

    def test_api_failure_returns_none(self):
        self.fake.rect_ok = False
        self.assertIsNone(W.get_window_rect(42))

    def test_without_user32_returns_none(self):
        with mock.patch.object(W, "_load", return_value=None):
            self.assertIsNone(W.get_window_rect(42))

    def test_oserror_returns_none(self):
        self.fake.GetWindowRect = _raise_oserror
        self.assertIsNone(W.get_window_rect(42))


class RectOnScreenTests(Win32ProbeBase):
    def setUp(self):
        super().setUp()
        self._saved_monitor_info = W._MONITORINFO

        class _PresetMonitorInfo(W._MONITORINFO):
            def __init__(self):
                super().__init__()
                self.rcMonitor.left, self.rcMonitor.top = 0, 0
                self.rcMonitor.right, self.rcMonitor.bottom = 1920, 1080

        W._MONITORINFO = _PresetMonitorInfo

    def tearDown(self):
        W._MONITORINFO = self._saved_monitor_info
        super().tearDown()

    def test_none_rect_is_off_screen(self):
        self.assertFalse(W.rect_on_screen(None))

    def test_without_user32_does_not_block(self):
        with mock.patch.object(W, "_load", return_value=None):
            self.assertTrue(W.rect_on_screen((0, 0, 100, 100)))

    def test_rect_inside_monitor_is_on_screen(self):
        self.assertTrue(W.rect_on_screen((100, 100, 200, 200)))

    def test_rect_entirely_right_of_monitor_is_off_screen(self):
        self.assertFalse(W.rect_on_screen((1920, 0, 1930, 10)))

    def test_rect_entirely_left_of_monitor_is_off_screen(self):
        self.assertFalse(W.rect_on_screen((-100, -100, -50, -50)))

    def test_rect_above_monitor_is_off_screen(self):
        self.assertFalse(W.rect_on_screen((0, -2000, 100, -1900)))

    def test_rect_touching_bottom_edge_is_off_screen(self):
        self.assertFalse(W.rect_on_screen((0, 1080, 100, 1180)))

    def test_no_monitor_for_rect_is_off_screen(self):
        self.fake.monitor_handle = 0
        self.assertFalse(W.rect_on_screen((100, 100, 200, 200)))

    def test_monitor_info_failure_does_not_block(self):
        self.fake.monitor_info_ok = False
        self.assertTrue(W.rect_on_screen((100, 100, 200, 200)))


class GetForegroundHwndTests(Win32ProbeBase):
    def test_returns_foreground_handle(self):
        self.fake.foreground_hwnd = 42
        self.assertEqual(W.get_foreground_hwnd(), 42)

    def test_no_foreground_window_returns_none(self):
        self.fake.foreground_hwnd = 0
        self.assertIsNone(W.get_foreground_hwnd())

    def test_without_user32_returns_none(self):
        with mock.patch.object(W, "_load", return_value=None):
            self.assertIsNone(W.get_foreground_hwnd())

    def test_oserror_returns_none(self):
        self.fake.GetForegroundWindow = _raise_oserror
        self.assertIsNone(W.get_foreground_hwnd())


class EnumTopWindowsTests(Win32ProbeBase):
    def _configure(self):
        self.fake.visible_hwnds = {101, 102, 103}
        self.fake.titles = {101: "Grok Build 1.0", 102: "", 103: "   "}
        self.fake.enum_hwnds = [101, 102, 103, 999]

    def test_filters_invisible_blank_and_whitespace_titles(self):
        self._configure()
        windows = W.enum_top_windows()
        self.assertEqual([w.hwnd for w in windows], [101])
        window = windows[0]
        self.assertEqual(window.title, "Grok Build 1.0")
        self.assertEqual(window.class_name, "FakeClass")
        self.assertTrue(window.is_visible)
        self.assertFalse(window.is_iconic)
        # pid 0 -> real OpenProcess(0) fails -> access denied, no name.
        self.assertEqual(window.pid, 0)
        self.assertEqual(window.process_name, "")
        self.assertTrue(window.access_denied)

    def test_without_user32_returns_empty(self):
        with mock.patch.object(W, "_load", return_value=None):
            self.assertEqual(W.enum_top_windows(), [])

    def test_enum_oserror_returns_collected_so_far(self):
        self._configure()
        self.fake.EnumWindows = _raise_oserror
        self.assertEqual(W.enum_top_windows(), [])


# ---------------------------------------------------------------------------
# identify_client edges (client-type detection, design.md 6.1)
# ---------------------------------------------------------------------------


class IdentifyClientEdgeTests(unittest.TestCase):
    def _window(self, **kwargs):
        base = {"hwnd": 1, "title": "", "class_name": "", "pid": 1,
                "process_name": "", "process_path": "", "product_name": ""}
        base.update(kwargs)
        return W.WindowInfo(**base)

    def test_codebuddy_cn_empty_title_counts_as_agent_window(self):
        window = self._window(process_name="CodeBuddy CN.exe")
        self.assertEqual(W.identify_client(window), "codebuddy")

    def test_codebuddy_cn_unrelated_title_is_not_agent_window(self):
        window = self._window(process_name="codebuddy cn.exe",
                              title="随便聊天的窗口")
        self.assertIsNone(W.identify_client(window))

    def test_codex_path_variant_backslash_codex(self):
        window = self._window(process_name="chatgpt.exe",
                              process_path=r"C:\Program Files\codex\ChatGPT.exe")
        self.assertEqual(W.identify_client(window), "codex")

    def test_codex_product_name_is_casefolded(self):
        window = self._window(process_name="chatgpt.exe",
                              product_name="Codex")
        self.assertEqual(W.identify_client(window), "codex")

    def test_chatgpt_without_product_or_path_hint_is_not_codex(self):
        window = self._window(process_name="chatgpt.exe",
                              process_path=r"C:\Program Files\ChatGPT\chatgpt.exe")
        self.assertIsNone(W.identify_client(window))


# ---------------------------------------------------------------------------
# Vision model invocation (mocked transport — never a real API request)
# ---------------------------------------------------------------------------


class AnalystConfigTests(unittest.TestCase):
    def test_observation_ready_requires_base_url_and_vision_model(self):
        full, _ = _client(base_url="http://127.0.0.1:9/v1", key=FAKE_KEY)
        self.assertTrue(full.observation_ready)
        no_base, _ = _client(base_url="", key=FAKE_KEY)
        self.assertFalse(no_base.observation_ready)
        no_model, _ = _client(base_url="http://127.0.0.1:9/v1", vision="")
        self.assertFalse(no_model.observation_ready)
        no_key, _ = _client(base_url="http://127.0.0.1:9/v1", key=EMPTY_KEY)
        self.assertTrue(no_key.observation_ready)  # key is optional

    def test_explanation_ready_and_explain_model_fallback(self):
        # When no explain model is named, the client falls back to the
        # observation model, so readiness still holds once a base URL exists.
        client, _ = _client(base_url="http://127.0.0.1:9/v1", key=FAKE_KEY,
                            explain="")
        self.assertTrue(client.explanation_ready)
        self.assertEqual(client.explain_model, "obs-model")
        no_base, _ = _client(base_url="", key=FAKE_KEY, explain="")
        self.assertFalse(no_base.explanation_ready)
        client2, _ = _client(base_url="http://127.0.0.1:9/v1", key=FAKE_KEY,
                             explain="explain-model")
        self.assertEqual(client2.explain_model, "explain-model")

    def test_configuration_hint_text(self):
        client, _ = _client(base_url="", key=EMPTY_KEY, vision="")
        self.assertEqual(client.configuration_hint(), CONFIG_HINT)

    def test_read_vision_unconfigured_raises_model_unavailable(self):
        client, calls = _client(base_url="", key=FAKE_KEY)
        with self.assertRaises(ModelUnavailable) as ctx:
            client.read_vision({"sidebar": "QUJD"})
        self.assertIn(CONFIG_HINT, str(ctx.exception))
        self.assertEqual(calls, [])  # no request attempted

        client2, calls2 = _client(base_url="http://127.0.0.1:9/v1",
                                  vision="")
        with self.assertRaises(ModelUnavailable):
            client2.read_vision({"sidebar": "QUJD"})
        self.assertEqual(calls2, [])

    def test_read_vision_with_tools_unconfigured_raises(self):
        client, calls = _client(base_url="", key=EMPTY_KEY)
        with self.assertRaises(ModelUnavailable):
            client.read_vision_with_tools({"sidebar": "QUJD"}, [])
        self.assertEqual(calls, [])

    def test_headers_carry_bearer_only_when_key_present(self):
        with_key, _ = _client(base_url="http://127.0.0.1:9/v1", key=FAKE_KEY)
        headers = with_key._headers()
        self.assertEqual(headers["Authorization"], "Bearer " + FAKE_KEY)
        self.assertEqual(headers["Content-Type"], "application/json")

        no_key, _ = _client(base_url="http://127.0.0.1:9/v1", key=EMPTY_KEY)
        headers2 = no_key._headers()
        self.assertNotIn("Authorization", headers2)


class ReadVisionRequestTests(unittest.TestCase):
    def test_request_shape_and_result_mapping(self):
        client, calls = _client(base_url="http://127.0.0.1:9/v1",
                                key=FAKE_KEY)
        reading = client.read_vision({"sidebar": "QUJD", "header": "QkRF"})
        self.assertIsNotNone(reading)
        self.assertEqual(reading.source, "vision")
        self.assertTrue(reading.awaiting_user)
        self.assertFalse(reading.generating)
        self.assertEqual(reading.current_folder, "D:/workspace/LanCollabTaskPool")
        self.assertEqual(reading.confidence, 0.9)
        self.assertEqual(len(calls), 1)
        request = calls[0]
        self.assertTrue(request["url"].endswith("/chat/completions"))
        body = json.loads(request["body"])  # transport receives JSON bytes
        self.assertEqual(body["model"], "obs-model")
        self.assertEqual(body["messages"][0]["role"], "system")
        self.assertEqual(body["temperature"], 0.2)
        self.assertFalse(body["stream"])
        self.assertEqual(request["timeout"], VISION_TIMEOUT_SEC)


class VisionObserverDegradationTests(unittest.TestCase):
    """Missing model configuration must degrade to unknown, never crash."""

    def _unconfigured_observer(self, calls):
        analyst, _ = _client(base_url="", key=EMPTY_KEY, vision="",
                             calls=calls)
        return O.VisionObserver(analyst)

    def test_read_returns_none_when_model_unconfigured(self):
        calls = []
        observer = self._unconfigured_observer(calls)
        image = Image.new("RGB", (32, 32), (200, 30, 30))
        reading = observer._read({"sidebar": image}, extra_note="note-x")
        self.assertIsNone(reading)
        self.assertEqual(calls, [])  # ModelUnavailable raised pre-transport

    def test_read_empty_crops_returns_none_without_analyst_call(self):
        class _CountingAnalyst:
            def __init__(self_inner):
                self_inner.calls = 0

            def read_vision(self_inner, encoded, extra_note=""):
                self_inner.calls += 1
                return None

        analyst = _CountingAnalyst()
        observer = O.VisionObserver(analyst)
        self.assertIsNone(observer._read({"sidebar": None, "header": None},
                                         extra_note=""))
        self.assertEqual(analyst.calls, 0)

    def test_submit_poll_chain_degrades_to_unknown(self):
        calls = []
        observer = self._unconfigured_observer(calls)
        image = Image.new("RGB", (32, 32), (200, 30, 30))
        crops = {"sidebar": image, "header": image, "composer": image,
                 "banner": image}
        submitted = observer.submit("memberA", 1234, crops,
                                    extra_note="degradation")
        self.assertTrue(submitted.pending)
        self.assertIsNone(submitted.reading)

        # poll() returns None while the background future is in flight and
        # exactly one completed record once it finishes.
        record = None
        deadline = time.monotonic() + 5.0
        while record is None and time.monotonic() < deadline:
            record = observer.poll("memberA", 1234)
            if record is None:
                time.sleep(0.02)
        self.assertIsNotNone(record)
        self.assertFalse(record.pending)
        self.assertIsNone(record.reading)  # unknown, cycle keeps running
        self.assertEqual(calls, [])


# ---------------------------------------------------------------------------
# sanitize_snapshot — strip secrets before anything reaches a model
# ---------------------------------------------------------------------------


class SanitizeSnapshotTests(unittest.TestCase):
    def test_forbidden_keys_stripped_at_top_level(self):
        snapshot = _snapshot({
            "api_key": LEAK_PROBE_1,
            "secret": LEAK_PROBE_2,
            "keep": "yes",
        })
        result = sanitize_snapshot(snapshot)
        self.assertEqual(result, {"keep": "yes"})
        for probe in (LEAK_PROBE_1, LEAK_PROBE_2):
            self.assertNotIn(probe, json.dumps(result, ensure_ascii=False))

    def test_key_matching_is_casefold_and_trimmed(self):
        snapshot = _snapshot({
            "API_KEY ": LEAK_PROBE_1,
            " Token ": LEAK_PROBE_2,
            "PASSWORD": LEAK_PROBE_3,
            "ok": 1,
        })
        self.assertEqual(sanitize_snapshot(snapshot), {"ok": 1})

    def test_recurses_into_nested_dicts_and_lists(self):
        snapshot = _snapshot({
            "nested": {
                "Secret": LEAK_PROBE_4,
                "list": [{"PASSWORD": LEAK_PROBE_5}, "ok"],
            },
            "keep": "yes",
        })
        result = sanitize_snapshot(snapshot)
        self.assertEqual(result, {"nested": {"list": [{}, "ok"]},
                                 "keep": "yes"})

    def test_normal_payload_untouched(self):
        snapshot = _snapshot({"message": "hi", "count": 2,
                              "evidence": "输入框可见"})
        self.assertEqual(sanitize_snapshot(snapshot),
                         {"message": "hi", "count": 2, "evidence": "输入框可见"})


if __name__ == "__main__":
    unittest.main()
