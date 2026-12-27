"""RT-103 模型客户端 + RT-301 说明降级单元测试（design.md §10 / §8.2.1 / §8.2.2）。

覆盖 tasks.md 自动验收项：

RT-103：
1. 本地无密钥接口（不发 Authorization 头）与带密钥远程接口（Bearer）都能调用；
2. 网络超时 / 接口报错时 read_vision 返回 None、explain 回退事实摘要——主循环
   不崩溃（两者都不向上抛，除未配置时的 ModelUnavailable）；
3. 观察模型不支持工具调用（探测被拒）时只截当前屏：read_vision_with_tools 回退
   纯读图，payload 不带 tools；
4. 事实摘要含视觉读到的当前文件夹与阻塞文字；脱敏（sanitize_snapshot）递归剥离
   密钥类键；模型 payload 不含 API Key、剪贴板原文和截图像素；
5. 说明模型名为空时与观察模型共用（同址同模型名）。

RT-301：
- 固定输出结构四节锁定；System Prompt 含"不得输出可直接复制执行的终端修改命令"
  "不得把窗口开始生成等同于任务已完成/已复核通过"等硬约束；
- 说明模型不可用（未配置 / 超时 / 报错 / 空回复）→ 回退事实摘要并标注
  「模型分析暂不可用」，source="fallback"，永不抛异常（分析失败不触发送令）；
- snapshot_changed 以 content_hash 判定实质变化（仅时间戳变化不触发）。

另锁定：读图超时 20s / 说明超时 15s；chat payload 契约（stream=False、
temperature=0.2、ensure_ascii=False）；工具探测只发一次（缓存）；
_urllib_transport 的错误分类（HTTPError 4xx+tool 字样 → ToolCallRejected、
URLError → unreachable、非 JSON / 非对象 → RuntimeError）。

从仓库根目录运行::

    python -m unittest discover -s tests/runtime -p "test_*.py" -v
"""
import io
import json
import sys
import unittest
import urllib.error
from unittest import mock

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.analyst import (  # noqa: E402
    EXPLANATION_SECTIONS,
    EXPLAIN_SYSTEM_PROMPT,
    EXPLAIN_TIMEOUT_SEC,
    VISION_SYSTEM_PROMPT,
    VISION_TIMEOUT_SEC,
    AnalystClient,
    ModelUnavailable,
    ToolCallRejected,
    fact_summary,
    sanitize_snapshot,
    _extract_content_text,
    _extract_json_object,
    _extract_tool_call,
    _urllib_transport,
)
from runtime.snapshot import (  # noqa: E402
    AskUserItem,
    ClientType,
    GlobalSnapshot,
    LedgerFacts,
    MemberSnapshot,
    ScheduleState,
    VisionReading,
    WindowState,
)

BASE_URL = "http://127.0.0.1:8321/v1"


# ---------------------------------------------------------------------------
# 构造 helpers
# ---------------------------------------------------------------------------


def chat_response(content):
    """OpenAI Chat Completions 成功响应外形。"""
    return {"choices": [{"message": {"content": content}}]}


def vision_payload(**overrides):
    data = {
        "current_folder": "proj",
        "session_title": "会话",
        "generating": False,
        "awaiting_user": False,
        "blocked_reason": "",
        "composer_visible": True,
        "evidence": "输入框可见",
        "confidence": 0.9,
    }
    data.update(overrides)
    return data


class FakeTransport:
    """记录 (url, headers, payload_dict, timeout) 的可注入传输层。"""

    def __init__(self, response=None, raises=None):
        self.response = response if response is not None else chat_response("{}")
        self.raises = raises
        self.calls = []

    def __call__(self, url, headers, body, timeout):
        payload = json.loads(body.decode("utf-8"))
        self.calls.append((url, headers, payload, timeout))
        if self.raises is not None:
            raise self.raises
        return self.response


def make_snapshot(**overrides) -> GlobalSnapshot:
    member = MemberSnapshot(
        actor="Cursor",
        roles=["developer"],
        client_type=ClientType.CURSOR.value,
        observable=True,
        bindable=True,
        window_state=WindowState.IDLE,
        window_reason="输入就绪",
        vision=VisionReading(
            current_folder="D:/a/App",
            session_title="s",
            generating=False,
            awaiting_user=False,
            blocked_reason="",
            composer_visible=True,
            evidence="输入框可见",
            confidence=0.9,
        ),
        watch={"action": "continue", "ready": [], "ready_count": 0, "reason": ""},
        schedule_state=ScheduleState.OBSERVE,
        schedule_reason="无就绪工作",
    )
    fields = dict(
        project_id="demo-abc",
        repo_path="D:/a/App",
        taken_at="2026-12-25T20:00:00+0800",
        initialized=True,
        ledger=LedgerFacts(
            project="Demo",
            participants=["Cursor"],
            summary={"open_count": 2, "done_count": 1, "open_by_status": {"pending": 2}},
            next_items=[],
            initialized=True,
        ),
        members=[member],
        ask_user=[],
    )
    fields.update(overrides)
    return GlobalSnapshot(**fields)


def make_client(**overrides) -> AnalystClient:
    fields = dict(
        api_base_url=BASE_URL,
        api_key="",
        vision_model="vision-x",
        explain_model="",
        transport=FakeTransport(),
    )
    fields.update(overrides)
    return AnalystClient(**fields)


# ---------------------------------------------------------------------------
# 常量与 Prompt 锁定
# ---------------------------------------------------------------------------


class ConstantsTest(unittest.TestCase):
    def test_timeouts_locked(self):
        self.assertEqual(VISION_TIMEOUT_SEC, 20.0)  # 读图超时 20s
        self.assertEqual(EXPLAIN_TIMEOUT_SEC, 15.0)  # 说明超时 15s

    def test_explanation_sections_locked(self):
        self.assertEqual(
            EXPLANATION_SECTIONS,
            ("【当前阶段】", "【成员动态】", "【调度与未唤醒原因】", "【需您决定的事项】"),
        )

    def test_explain_prompt_hard_constraints(self):
        for fragment in (
            "不得包含可直接复制执行的终端修改命令",
            "不得将“窗口开始生成”等同于“任务已完成/已复核通过”",
            "严格基于快照事实",
            "【当前阶段】",
            "【成员动态】",
            "【调度与未唤醒原因】",
            "【需您决定的事项】",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, EXPLAIN_SYSTEM_PROMPT)

    def test_vision_prompt_constraints(self):
        for fragment in (
            "current_folder", "evidence", "confidence",
            "只能观察", "不能点击", "不能送令", "不能改任务状态", "不能决定叫醒谁",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, VISION_SYSTEM_PROMPT)

    def test_model_unavailable_is_runtime_error(self):
        self.assertTrue(issubclass(ModelUnavailable, RuntimeError))


# ---------------------------------------------------------------------------
# RT-103 验收 5 + 配置门槛
# ---------------------------------------------------------------------------


class ConfigurationTest(unittest.TestCase):
    def test_defaults_not_ready(self):
        client = AnalystClient()
        self.assertFalse(client.observation_ready)
        self.assertFalse(client.explanation_ready)
        self.assertIn("先完成模型配置", client.configuration_hint())

    def test_url_alone_not_ready(self):
        client = AnalystClient(api_base_url=BASE_URL)
        self.assertFalse(client.observation_ready)

    def test_url_and_vision_model_ready(self):
        client = make_client()
        self.assertTrue(client.observation_ready)
        self.assertEqual(client.configuration_hint(), "")

    def test_empty_explain_model_shares_vision_model(self):
        # RT-103 验收 5：说明模型名为空时使用观察模型
        client = make_client(vision_model="v1", explain_model="")
        self.assertEqual(client.explain_model, "v1")
        self.assertTrue(client.explanation_ready)

    def test_explicit_explain_model_wins(self):
        client = make_client(vision_model="v1", explain_model="e2")
        self.assertEqual(client.explain_model, "e2")

    def test_base_url_trailing_slash_stripped(self):
        client = make_client(api_base_url=BASE_URL + "/")
        client.chat([{"role": "user", "content": "x"}], model="m", timeout=1.0)
        url = client._transport.calls[0][0]
        self.assertEqual(url, BASE_URL + "/chat/completions")

    def test_read_vision_requires_observation_ready(self):
        client = make_client(api_base_url="", vision_model="")
        with self.assertRaises(ModelUnavailable) as ctx:
            client.read_vision({"sidebar": "abc"})
        self.assertIn("先完成模型配置", str(ctx.exception))

    def test_read_vision_with_tools_requires_observation_ready(self):
        client = make_client(api_base_url="")
        with self.assertRaises(ModelUnavailable):
            client.read_vision_with_tools({"sidebar": "abc"}, [{"type": "function"}])


# ---------------------------------------------------------------------------
# RT-103 验收 1：无密钥本地 / 带密钥远程
# ---------------------------------------------------------------------------


class HeadersAndTransportTest(unittest.TestCase):
    def test_empty_key_sends_no_authorization(self):
        transport = FakeTransport()
        client = make_client(api_key="", transport=transport)
        client.chat([{"role": "user", "content": "x"}], model="m", timeout=1.0)
        headers = transport.calls[0][1]
        self.assertNotIn("Authorization", headers)
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_key_present_sends_bearer(self):
        transport = FakeTransport()
        client = make_client(api_key="sk-secret", transport=transport)
        client.chat([{"role": "user", "content": "x"}], model="m", timeout=1.0)
        self.assertEqual(transport.calls[0][1]["Authorization"], "Bearer sk-secret")

    def test_both_flavors_call_through(self):
        # 验收 1：本地无密钥与远程带密钥都能完成调用
        local = make_client(api_key="", transport=FakeTransport(chat_response("ok-local")))
        remote = make_client(
            api_base_url="https://api.remote.example/v1",
            api_key="sk-r",
            transport=FakeTransport(chat_response("ok-remote")),
        )
        resp_local = local.chat([{"role": "user", "content": "x"}], model="m", timeout=1.0)
        resp_remote = remote.chat([{"role": "user", "content": "x"}], model="m", timeout=1.0)
        self.assertEqual(_extract_content_text(resp_local), "ok-local")
        self.assertEqual(_extract_content_text(resp_remote), "ok-remote")

    def test_chat_payload_contract(self):
        transport = FakeTransport()
        client = make_client(transport=transport)
        client.chat(
            [{"role": "user", "content": "中文指令"}],
            model="m1",
            timeout=7.5,
            tools=[{"type": "function", "function": {"name": "f"}}],
        )
        url, _headers, payload, timeout = transport.calls[0]
        self.assertEqual(url, BASE_URL + "/chat/completions")
        self.assertEqual(timeout, 7.5)
        self.assertEqual(payload["model"], "m1")
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["temperature"], 0.2)
        self.assertEqual(payload["tools"], [{"type": "function", "function": {"name": "f"}}])
        # ensure_ascii=False：中文原样保留在请求体
        self.assertIn("中文指令", json.dumps(payload, ensure_ascii=False))

    def test_tools_key_absent_when_not_provided(self):
        transport = FakeTransport()
        client = make_client(transport=transport)
        client.chat([{"role": "user", "content": "x"}], model="m", timeout=1.0)
        self.assertNotIn("tools", transport.calls[0][2])


# ---------------------------------------------------------------------------
# 工具调用探测（RT-103 验收 3 的前半）
# ---------------------------------------------------------------------------


class ToolSupportProbeTest(unittest.TestCase):
    def test_not_ready_short_circuits_without_probe(self):
        transport = FakeTransport()
        client = make_client(api_base_url="", transport=transport)
        self.assertFalse(client.supports_tool_calls())
        self.assertEqual(len(transport.calls), 0)

    def test_probe_uses_vision_model_and_caches(self):
        transport = FakeTransport(chat_response("probe-ok"))
        client = make_client(transport=transport)
        self.assertTrue(client.supports_tool_calls())
        self.assertTrue(client.supports_tool_calls())  # 第二次不再发请求
        self.assertEqual(len(transport.calls), 1)
        payload = transport.calls[0][2]
        self.assertEqual(payload["model"], "vision-x")
        self.assertIn("tools", payload)
        self.assertEqual(payload["tools"][0]["function"]["name"], "probe_capability")

    def test_rejection_means_unsupported_and_cached(self):
        transport = FakeTransport(raises=ToolCallRejected("tools unsupported"))
        client = make_client(transport=transport)
        self.assertFalse(client.supports_tool_calls())
        self.assertFalse(client.supports_tool_calls())
        self.assertEqual(len(transport.calls), 1)

    def test_network_error_means_unsupported_not_crash(self):
        # 验收 2：网络报错不崩溃；本次会话按不支持处理
        transport = FakeTransport(raises=RuntimeError("unreachable"))
        client = make_client(transport=transport)
        self.assertFalse(client.supports_tool_calls())


# ---------------------------------------------------------------------------
# RT-104 读图（经 AnalystClient 的传输契约）
# ---------------------------------------------------------------------------


class ReadVisionTest(unittest.TestCase):
    def test_valid_reading(self):
        transport = FakeTransport(chat_response(json.dumps(vision_payload(), ensure_ascii=False)))
        client = make_client(transport=transport)
        reading = client.read_vision({"sidebar": "QUJD"})
        self.assertIsNotNone(reading)
        self.assertEqual(reading.current_folder, "proj")
        self.assertEqual(reading.source, "vision")
        self.assertEqual(reading.confidence, 0.9)

    def test_timeout_returns_none(self):
        # 验收 2：读图超时/网络错误 → None（调用方记 unknown），不抛
        transport = FakeTransport(raises=TimeoutError("read timeout"))
        client = make_client(transport=transport)
        self.assertIsNone(client.read_vision({"sidebar": "QUJD"}))

    def test_api_error_returns_none(self):
        transport = FakeTransport(raises=RuntimeError("model API HTTP 500"))
        client = make_client(transport=transport)
        self.assertIsNone(client.read_vision({"sidebar": "QUJD"}))

    def test_malformed_output_returns_none(self):
        transport = FakeTransport(chat_response("我无法看清，请重试"))
        client = make_client(transport=transport)
        self.assertIsNone(client.read_vision({"sidebar": "QUJD"}))

    def test_fenced_json_block_parsed(self):
        fenced = "```json\n" + json.dumps(vision_payload()) + "\n```"
        transport = FakeTransport(chat_response(fenced))
        client = make_client(transport=transport)
        self.assertIsNotNone(client.read_vision({"sidebar": "QUJD"}))

    def test_low_confidence_rejected(self):
        transport = FakeTransport(
            chat_response(json.dumps(vision_payload(confidence=0.5)))
        )
        client = make_client(transport=transport)
        self.assertIsNone(client.read_vision({"sidebar": "QUJD"}))

    def test_empty_evidence_rejected(self):
        transport = FakeTransport(
            chat_response(json.dumps(vision_payload(evidence="  ")))
        )
        client = make_client(transport=transport)
        self.assertIsNone(client.read_vision({"sidebar": "QUJD"}))

    def test_empty_crops_short_circuits(self):
        transport = FakeTransport()
        client = make_client(transport=transport)
        self.assertIsNone(client.read_vision({}))
        self.assertEqual(len(transport.calls), 0)

    def test_region_order_and_data_urls(self):
        crops = {
            "window": "dWlu", "sidebar": "c2lk", "header": "aGRy",
            "composer": "Y29tcA==", "banner": "YmFu", "chat_tail": "dGFpbA==",
        }
        transport = FakeTransport(
            chat_response(json.dumps(vision_payload(), ensure_ascii=False))
        )
        client = make_client(transport=transport)
        client.read_vision(crops)
        content = transport.calls[0][2]["messages"][1]["content"]
        self.assertEqual(content[0]["type"], "text")
        urls = [part["image_url"]["url"] for part in content[1:]]
        self.assertEqual(
            urls,
            [
                "data:image/png;base64,c2lk",
                "data:image/png;base64,aGRy",
                "data:image/png;base64,Y29tcA==",
                "data:image/png;base64,YmFu",
                "data:image/png;base64,dGFpbA==",
                "data:image/png;base64,dWlu",
            ],
        )

    def test_missing_regions_omitted(self):
        transport = FakeTransport(
            chat_response(json.dumps(vision_payload(), ensure_ascii=False))
        )
        client = make_client(transport=transport)
        client.read_vision({"composer": "Y29tcA=="})
        content = transport.calls[0][2]["messages"][1]["content"]
        self.assertEqual(len(content), 2)  # text + 1 image

    def test_extra_note_embedded(self):
        transport = FakeTransport(
            chat_response(json.dumps(vision_payload(), ensure_ascii=False))
        )
        client = make_client(transport=transport)
        client.read_vision({"sidebar": "c2lk"}, extra_note="侧栏被截断")
        text = transport.calls[0][2]["messages"][1]["content"][0]["text"]
        self.assertIn("侧栏被截断", text)

    def test_timeout_is_20s(self):
        transport = FakeTransport(
            chat_response(json.dumps(vision_payload(), ensure_ascii=False))
        )
        client = make_client(transport=transport)
        client.read_vision({"sidebar": "c2lk"})
        self.assertEqual(transport.calls[0][3], VISION_TIMEOUT_SEC)

    def test_system_prompt_and_no_secret_in_payload(self):
        # 验收 4（不传密钥）：API Key 不出现在发往模型的任何消息里
        transport = FakeTransport(
            chat_response(json.dumps(vision_payload(), ensure_ascii=False))
        )
        client = make_client(api_key="sk-secret-key", transport=transport)
        client.read_vision({"sidebar": "c2lk"})
        messages = transport.calls[0][2]["messages"]
        self.assertEqual(messages[0], {"role": "system", "content": VISION_SYSTEM_PROMPT})
        self.assertNotIn("sk-secret-key", json.dumps(messages, ensure_ascii=False))

    def test_content_list_parts_extracted(self):
        response = {
            "choices": [
                {"message": {"content": [
                    {"type": "text", "text": "前言"},
                    {"type": "image", "text": ""},
                    {"type": "text", "text": json.dumps(vision_payload())},
                ]}}
            ]
        }
        transport = FakeTransport(response)
        client = make_client(transport=transport)
        # 前言与 JSON 被换行拼接后，_extract_json_object 取首个 { 到末个 }
        reading = client.read_vision({"sidebar": "c2lk"})
        self.assertIsNotNone(reading)


# ---------------------------------------------------------------------------
# read_vision_with_tools（RT-103 验收 3：不支持工具时只截当前屏）
# ---------------------------------------------------------------------------


class ReadVisionWithToolsTest(unittest.TestCase):
    TOOLS = [{"type": "function", "function": {"name": "scroll_pane"}}]

    def test_no_tools_delegates_to_plain_read(self):
        transport = FakeTransport(
            chat_response(json.dumps(vision_payload(), ensure_ascii=False))
        )
        client = make_client(transport=transport)
        reading, tool_call = client.read_vision_with_tools({"sidebar": "c2lk"}, [])
        self.assertIsNotNone(reading)
        self.assertIsNone(tool_call)
        self.assertNotIn("tools", transport.calls[0][2])  # 未发探测也未带工具

    def test_unsupported_model_falls_back_to_current_screen(self):
        # 验收 3：探测被拒 → 回退纯读图，回退请求不带 tools
        def transport(url, headers, body, timeout):
            payload = json.loads(body.decode("utf-8"))
            if "tools" in payload:
                raise ToolCallRejected("tools unsupported")
            return chat_response(json.dumps(vision_payload(), ensure_ascii=False))

        client = make_client(transport=transport)
        reading, tool_call = client.read_vision_with_tools({"sidebar": "c2lk"}, self.TOOLS)
        self.assertIsNotNone(reading)
        self.assertIsNone(tool_call)
        self.assertFalse(client.supports_tool_calls())  # 已缓存为不支持

    def test_tool_call_returned(self):
        response = {
            "choices": [{"message": {
                "content": "",
                "tool_calls": [{
                    "function": {
                        "name": "scroll_pane",
                        "arguments": '{"target": "sidebar", "notches": 3}',
                    }
                }],
            }}]
        }
        transport = FakeTransport(response)
        client = make_client(transport=transport)
        # 先让探测成功
        reading, tool_call = client.read_vision_with_tools({"sidebar": "c2lk"}, self.TOOLS)
        self.assertIsNone(reading)
        self.assertEqual(tool_call["name"], "scroll_pane")
        self.assertEqual(tool_call["arguments"], {"target": "sidebar", "notches": 3})

    def test_malformed_tool_arguments_become_empty_dict(self):
        response = {
            "choices": [{"message": {
                "tool_calls": [{"function": {"name": "f", "arguments": "not-json"}}],
            }}]
        }
        client = make_client(transport=FakeTransport(response))
        _reading, tool_call = client.read_vision_with_tools({"sidebar": "c2lk"}, self.TOOLS)
        self.assertEqual(tool_call["arguments"], {})

    def test_generic_failure_returns_pair_of_none(self):
        transport = FakeTransport(raises=RuntimeError("boom"))
        client = make_client(transport=transport)
        # 探测失败 → 不支持 → 回退纯读图也失败 → (None, None)，不抛
        reading, tool_call = client.read_vision_with_tools({"sidebar": "c2lk"}, self.TOOLS)
        self.assertIsNone(reading)
        self.assertIsNone(tool_call)


# ---------------------------------------------------------------------------
# RT-301：说明模型与降级
# ---------------------------------------------------------------------------


class ExplainTest(unittest.TestCase):
    def test_success_uses_model_and_fixed_prompt(self):
        transport = FakeTransport(chat_response("【当前阶段】研发中"))
        client = make_client(transport=transport)
        text, source = client.explain(make_snapshot())
        self.assertEqual(source, "model")
        self.assertEqual(text, "【当前阶段】研发中")
        url, _headers, payload, timeout = transport.calls[0]
        self.assertEqual(url, BASE_URL + "/chat/completions")
        self.assertEqual(timeout, EXPLAIN_TIMEOUT_SEC)
        self.assertEqual(payload["messages"][0], {"role": "system", "content": EXPLAIN_SYSTEM_PROMPT})
        self.assertIn("任务池快照 JSON", payload["messages"][1]["content"])
        self.assertIn("demo-abc", payload["messages"][1]["content"])

    def test_empty_explain_model_shares_vision_model_name(self):
        # 验收 5：说明请求使用观察模型名
        transport = FakeTransport(chat_response("说明"))
        client = make_client(vision_model="shared-v", explain_model="", transport=transport)
        client.explain(make_snapshot())
        self.assertEqual(transport.calls[0][2]["model"], "shared-v")

    def test_not_configured_falls_back_with_marker(self):
        # 验收 2：未配置 → 事实摘要 + 标注，source=fallback
        client = make_client(api_base_url="", explain_model="", transport=FakeTransport())
        text, source = client.explain(make_snapshot())
        self.assertEqual(source, "fallback")
        self.assertIn(fact_summary(make_snapshot()), text)
        self.assertIn("模型分析暂不可用", text)
        self.assertIn("未配置说明模型", text)

    def test_timeout_falls_back(self):
        transport = FakeTransport(raises=TimeoutError("slow"))
        client = make_client(transport=transport)
        text, source = client.explain(make_snapshot())
        self.assertEqual(source, "fallback")
        self.assertTrue(text.endswith("（模型分析暂不可用）"))
        self.assertIn("项目：demo-abc", text)

    def test_api_error_falls_back(self):
        client = make_client(transport=FakeTransport(raises=RuntimeError("HTTP 500")))
        text, source = client.explain(make_snapshot())
        self.assertEqual(source, "fallback")
        self.assertIn("（模型分析暂不可用）", text)

    def test_empty_content_falls_back(self):
        client = make_client(transport=FakeTransport(chat_response("   ")))
        text, source = client.explain(make_snapshot())
        self.assertEqual(source, "fallback")
        self.assertIn("（模型分析暂不可用）", text)

    def test_weird_response_never_raises(self):
        # 验收 3：分析失败不触发送令的前提是 explain 永不抛、总返回二元组
        for response in ({}, {"choices": []}, {"choices": [{}]}, {"choices": [{"message": {}}]}):
            with self.subTest(response=response):
                client = make_client(transport=FakeTransport(response))
                text, source = client.explain(make_snapshot())
                self.assertEqual(source, "fallback")

    def test_payload_is_sanitized(self):
        # 验收 4：脱敏快照出机——summary 里误接线进来的密钥类键不得发给模型
        snapshot = make_snapshot()
        snapshot.ledger.summary = {
            "open_count": 1,
            "api_key": "sk-leak",
            "nested": {"clipboard": "剪贴板原文", "keep": 1},
        }
        transport = FakeTransport(chat_response("说明"))
        client = make_client(api_key="sk-client", transport=transport)
        client.explain(snapshot)
        user_text = transport.calls[0][2]["messages"][1]["content"]
        self.assertNotIn("sk-leak", user_text)
        self.assertNotIn("sk-client", user_text)
        self.assertNotIn("剪贴板原文", user_text)
        self.assertNotIn("api_key", user_text)
        self.assertNotIn("clipboard", user_text)
        self.assertIn('"keep":1', user_text.replace(" ", ""))


# ---------------------------------------------------------------------------
# sanitize_snapshot
# ---------------------------------------------------------------------------


class SanitizeSnapshotTest(unittest.TestCase):
    def test_forbidden_keys_stripped_recursively(self):
        snapshot = make_snapshot()
        snapshot.ledger.summary = {
            "open_count": 2,
            "api_key": "x", "apikey": "x", "secret": "x", "token": "x",
            "password": "x", "clipboard": "x", "pixels": "x", "screenshot_b64": "x",
            "nested": [{"TOKEN": "x", "ok": True}],
        }
        cleaned = sanitize_snapshot(snapshot)
        summary = cleaned["ledger"]["summary"]
        self.assertEqual(summary["open_count"], 2)
        for key in ("api_key", "apikey", "secret", "token", "password",
                    "clipboard", "pixels", "screenshot_b64"):
            self.assertNotIn(key, summary)
        self.assertEqual(summary["nested"], [{"ok": True}])

    def test_key_matching_is_casefold_and_trimmed(self):
        snapshot = make_snapshot()
        snapshot.ledger.summary = {" Api_Key ": "x", "Token": "x", "keep": 1}
        cleaned = sanitize_snapshot(snapshot)["ledger"]["summary"]
        self.assertEqual(cleaned, {"keep": 1})

    def test_normal_payload_untouched(self):
        snapshot = make_snapshot()
        cleaned = sanitize_snapshot(snapshot)
        self.assertEqual(cleaned, snapshot.to_dict())


# ---------------------------------------------------------------------------
# 事实摘要（RT-103 验收 4 / RT-110 验收 5 / RT-301 验收 1）
# ---------------------------------------------------------------------------


class FactSummaryTest(unittest.TestCase):
    def test_header_and_counts(self):
        text = fact_summary(make_snapshot())
        self.assertIn("项目：demo-abc（D:/a/App）", text)
        self.assertIn("未结 2 / 完成 1", text)

    def test_open_by_status_sorted(self):
        snapshot = make_snapshot()
        snapshot.ledger.summary = {
            "open_count": 6,
            "open_by_status": {"pending": 1, "in_progress": 2, "blocked": 3},
        }
        self.assertIn("（blocked=3，in_progress=2，pending=1）", fact_summary(snapshot))

    def test_unregistered_project(self):
        text = fact_summary(make_snapshot(project_id="", repo_path=""))
        self.assertIn("项目：未登记（-）", text)

    def test_ledger_error_line(self):
        snapshot = make_snapshot()
        snapshot.ledger.error = "CLI 超时"
        self.assertIn("账本读取异常：CLI 超时", fact_summary(snapshot))

    def test_send_blocked_line(self):
        snapshot = make_snapshot()
        snapshot.ledger.send_blocked = True
        snapshot.ledger.send_block_reason = "账本在锁间变化"
        self.assertIn("本周期禁止送令：账本在锁间变化", fact_summary(snapshot))
        snapshot.ledger.send_block_reason = ""
        self.assertIn("本周期禁止送令：账本门禁未通过", fact_summary(snapshot))

    def test_uninitialized(self):
        snapshot = make_snapshot(initialized=False)
        snapshot.ledger.initialized = False
        self.assertIn("仓库尚未初始化任务池。", fact_summary(snapshot))

    def test_member_line_carries_folder_and_blocked_text(self):
        # RT-103 验收 4：含视觉读到的当前文件夹和阻塞文字
        snapshot = make_snapshot()
        snapshot.members[0].vision.blocked_reason = "额度用尽，请添加额度"
        snapshot.members[0].watch = {"action": "continue", "reason": "等待复核"}
        text = fact_summary(snapshot)
        self.assertIn("Cursor", text)
        self.assertIn("developer", text)
        self.assertIn("窗口=idle", text)
        self.assertIn("输入就绪", text)
        self.assertIn("当前文件夹=D:/a/App", text)
        self.assertIn("账本 action=continue", text)
        self.assertIn("reason=等待复核", text)
        self.assertIn("阻断=额度用尽，请添加额度", text)

    def test_ask_user_section(self):
        snapshot = make_snapshot()
        snapshot.ask_user = [AskUserItem(kind="fix_notes", text="需要补充说明")]
        text = fact_summary(snapshot)
        self.assertIn("待用户处理 1 项：", text)
        self.assertIn("- [fix_notes] 需要补充说明", text)
        self.assertIn("待用户处理：无。", fact_summary(make_snapshot()))

    def test_next_items_truncated_to_five(self):
        snapshot = make_snapshot()
        snapshot.ledger.next_items = [
            {"task_id": f"T{i}", "action": "claim", "actor": "Cursor"} for i in range(7)
        ]
        text = fact_summary(snapshot)
        self.assertIn("下一步建议：", text)
        self.assertIn("- T0 -> claim（Cursor）", text)
        self.assertNotIn("T5", text)  # 第 6 条起截断

    def test_skipped_truncated_to_five(self):
        snapshot = make_snapshot()
        snapshot.ledger.skipped_items = [
            {"task_id": f"S{i}", "reason": "无独立复核人"} for i in range(7)
        ]
        text = fact_summary(snapshot)
        self.assertIn("跳过原因：", text)
        self.assertNotIn("S6", text)

    def test_lease_hint_says_reclaimable_only(self):
        # RT-110 验收 5：租约到期只提示可回收
        snapshot = make_snapshot()
        snapshot.ledger.lease_hints = [{"task_id": "T-1", "owner": "Cursor"}]
        self.assertIn("租约提示：T-1（Cursor）可回收", fact_summary(snapshot))

    def test_deterministic(self):
        self.assertEqual(fact_summary(make_snapshot()), fact_summary(make_snapshot()))

    def test_no_pixel_or_base64_payload(self):
        # 验收 4：摘要不含截图像素（视觉字段是文本，payload 无 base64 通道）
        text = fact_summary(make_snapshot())
        self.assertNotIn("base64", text)
        self.assertNotIn("data:image", text)


# ---------------------------------------------------------------------------
# RT-301 触发条件：snapshot_changed 按 content_hash 判定
# ---------------------------------------------------------------------------


class SnapshotChangedTest(unittest.TestCase):
    def test_change_detection(self):
        from runtime.scheduler import Scheduler

        sched = Scheduler()
        first = make_snapshot()
        self.assertTrue(sched.snapshot_changed(first))
        self.assertFalse(sched.snapshot_changed(make_snapshot()))  # 同内容
        moved = make_snapshot()
        moved.members[0].window_state = WindowState.BUSY
        self.assertTrue(sched.snapshot_changed(moved))
        stamped = moved  # 在"已变"的基础上只改时间戳
        stamped.taken_at = "2026-12-25T23:59:59+0800"
        self.assertFalse(sched.snapshot_changed(stamped))  # 仅时间戳不算变化


# ---------------------------------------------------------------------------
# 响应解析 helper
# ---------------------------------------------------------------------------


class ResponseHelpersTest(unittest.TestCase):
    def test_extract_content_text_forms(self):
        self.assertEqual(_extract_content_text(chat_response("hi")), "hi")
        self.assertEqual(_extract_content_text({}), "")
        self.assertEqual(_extract_content_text({"choices": []}), "")
        self.assertEqual(
            _extract_content_text({"choices": [{"message": {"content": [
                {"type": "text", "text": "a"}, {"type": "image"}, {"type": "text", "text": "b"},
            ]}}]}),
            "a\nb",
        )
        self.assertEqual(_extract_content_text({"choices": [{"message": {"content": 42}}]}), "")

    def test_extract_json_object_forms(self):
        self.assertEqual(_extract_json_object('{"a": 1}'), {"a": 1})
        self.assertEqual(_extract_json_object('前言 {"a": 1} 后语'), {"a": 1})
        self.assertEqual(_extract_json_object('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertIsNone(_extract_json_object(""))
        self.assertIsNone(_extract_json_object("no braces"))
        self.assertIsNone(_extract_json_object("{invalid}"))
        self.assertIsNone(_extract_json_object("[1, 2]"))  # 非对象

    def test_extract_tool_call_forms(self):
        self.assertIsNone(_extract_tool_call({}))
        self.assertIsNone(_extract_tool_call({"choices": [{"message": {}}]}))
        self.assertIsNone(_extract_tool_call(
            {"choices": [{"message": {"tool_calls": [{"function": {"name": ""}}]}}]}
        ))
        # 只认第一个 tool call：首个元素非 dict → None（源码契约）
        self.assertIsNone(_extract_tool_call({"choices": [{"message": {"tool_calls": [
            "not-a-dict",
            {"function": {"name": "scroll_pane"}},
        ]}}]}))
        call = _extract_tool_call({"choices": [{"message": {"tool_calls": [
            {"function": {"name": "scroll_pane", "arguments": {"target": "sidebar"}}},
        ]}}]})
        self.assertEqual(call, {"name": "scroll_pane", "arguments": {"target": "sidebar"}})


# ---------------------------------------------------------------------------
# _urllib_transport 错误分类（验收 2：接口报错可判别）
# ---------------------------------------------------------------------------


def _http_error(code, body):
    return urllib.error.HTTPError(
        BASE_URL, code, "err", {}, io.BytesIO(body.encode("utf-8"))
    )


class UrllibTransportTest(unittest.TestCase):
    def test_success_returns_dict(self):
        cm = mock.MagicMock()
        cm.__enter__.return_value.read.return_value = b'{"choices": []}'
        with mock.patch("urllib.request.urlopen", return_value=cm):
            out = _urllib_transport(BASE_URL + "/chat/completions", {}, b"{}", 5.0)
        self.assertEqual(out, {"choices": []})

    def test_http_400_with_tool_word_is_tool_rejected(self):
        exc = _http_error(400, '{"error": "tools are unsupported"}')
        with mock.patch("urllib.request.urlopen", side_effect=exc):
            with self.assertRaises(ToolCallRejected):
                _urllib_transport(BASE_URL, {}, b"{}", 5.0)

    def test_http_422_unsupported_is_tool_rejected(self):
        exc = _http_error(422, "function calling not available")
        with mock.patch("urllib.request.urlopen", side_effect=exc):
            with self.assertRaises(ToolCallRejected):
                _urllib_transport(BASE_URL, {}, b"{}", 5.0)

    def test_http_400_without_tool_word_is_plain_error(self):
        exc = _http_error(400, '{"error": "bad model"}')
        with mock.patch("urllib.request.urlopen", side_effect=exc):
            with self.assertRaises(RuntimeError) as ctx:
                _urllib_transport(BASE_URL, {}, b"{}", 5.0)
            self.assertNotIsInstance(ctx.exception, ToolCallRejected)
            self.assertIn("HTTP 400", str(ctx.exception))

    def test_http_500_with_tool_word_is_plain_error(self):
        exc = _http_error(500, "tool exploded")
        with mock.patch("urllib.request.urlopen", side_effect=exc):
            with self.assertRaises(RuntimeError) as ctx:
                _urllib_transport(BASE_URL, {}, b"{}", 5.0)
            self.assertNotIsInstance(ctx.exception, ToolCallRejected)

    def test_url_error_is_unreachable(self):
        exc = urllib.error.URLError("connection refused")
        with mock.patch("urllib.request.urlopen", side_effect=exc):
            with self.assertRaises(RuntimeError) as ctx:
                _urllib_transport(BASE_URL, {}, b"{}", 5.0)
            self.assertIn("unreachable", str(ctx.exception))

    def test_non_json_body(self):
        cm = mock.MagicMock()
        cm.__enter__.return_value.read.return_value = b"<html>gateway</html>"
        with mock.patch("urllib.request.urlopen", return_value=cm):
            with self.assertRaises(RuntimeError) as ctx:
                _urllib_transport(BASE_URL, {}, b"{}", 5.0)
            self.assertIn("non-JSON", str(ctx.exception))

    def test_json_list_body(self):
        cm = mock.MagicMock()
        cm.__enter__.return_value.read.return_value = b"[1, 2]"
        with mock.patch("urllib.request.urlopen", return_value=cm):
            with self.assertRaises(RuntimeError) as ctx:
                _urllib_transport(BASE_URL, {}, b"{}", 5.0)
            self.assertIn("non-object", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
