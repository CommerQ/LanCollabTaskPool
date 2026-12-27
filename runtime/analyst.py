"""OpenAI-compatible model client, fact summary and phase-3 explanation
(RT-103 / RT-301, design.md section 10).

The model does exactly two read-only jobs: help window observation read
crops it cannot fully see, and explain an already-formed snapshot to the
user. It never decides wake-ups, never changes the ledger, never authors
injection text. HTTP goes through ``urllib`` so the runtime adds no HTTP
dependency; the transport is injectable for tests.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from .snapshot import (
    GlobalSnapshot,
    ScheduleState,
    VisionReading,
    WindowState,
    validate_vision_payload,
)

#: Vision read timeout in seconds (design.md 8.2.1 rule 5 / 16).
VISION_TIMEOUT_SEC = 20.0

#: Explanation timeout in seconds (design.md 10.2 / 16).
EXPLAIN_TIMEOUT_SEC = 15.0

#: Keys whose values must never be sent to a model (design.md 10.2 / 12).
_FORBIDDEN_KEYS = frozenset(
    {"api_key", "apikey", "secret", "token", "password", "clipboard", "pixels", "screenshot_b64"}
)

#: The fixed explanation output structure (design.md 10.2 rule 4).
EXPLANATION_SECTIONS = ("【当前阶段】", "【成员动态】", "【调度与未唤醒原因】", "【需您决定的事项】")

EXPLAIN_SYSTEM_PROMPT = (
    "你是 LanCollab 任务池的进度说明员。硬性约束：\n"
    "1. 严格基于快照事实用中文总结，不编造未出现在快照中的任务状态或代码进度。\n"
    "2. 输出中不得包含可直接复制执行的终端修改命令，不得将“窗口开始生成”等同于“任务已完成/已复核通过”。\n"
    "3. 按技能口径说明两条循环：编排队列是否还在补任务，执行者手里是否还有可做任务，复核是否只是在等待旁路处理。\n"
    "4. 固定输出结构：【当前阶段】、【成员动态】、【调度与未唤醒原因】、【需您决定的事项】。"
)

VISION_SYSTEM_PROMPT = (
    "你是 IDE 窗口观察员。只看给出的局部截图，回答当前会话文件夹、忙闲与阻断状态。"
    "只输出一个 JSON 对象，字段固定为：current_folder、session_title、generating、awaiting_user、"
    "blocked_reason、composer_visible、evidence、confidence。"
    "generating / awaiting_user / composer_visible 只能是布尔值；confidence 是 0 到 1 的小数；"
    "evidence 必须写明画面上支持结论的文字或控件。看不清时 confidence 给低值并把 evidence 留空。"
    "你只能观察，不能点击、不能输入、不能送令、不能改任务状态、不能决定叫醒谁。"
)


def sanitize_snapshot(snapshot: GlobalSnapshot) -> Dict[str, Any]:
    """Strip anything forbidden before a snapshot leaves the machine (10.2).

    ``GlobalSnapshot.to_dict`` already excludes screenshot pixels, clipboard
    text and HWNDs; this is the second belt — secret-looking keys are removed
    recursively so a mis-wired field can never leak an API key to a model.
    """

    def _clean(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: _clean(item)
                for key, item in value.items()
                if str(key).strip().casefold() not in _FORBIDDEN_KEYS
            }
        if isinstance(value, list):
            return [_clean(item) for item in value]
        return value

    return _clean(snapshot.to_dict())


def fact_summary(snapshot: GlobalSnapshot) -> str:
    """Deterministic phase-1/2 explanation: facts only, no model needed.

    Includes the vision-read current folder and blocked text (design.md
    10.2: phases 1 and 2 show a fact summary), never secrets or pixels.
    """
    lines: List[str] = []
    lines.append("项目：{}（{}）".format(snapshot.project_id or "未登记", snapshot.repo_path or "-"))
    ledger = snapshot.ledger
    if ledger.error:
        lines.append("账本读取异常：{}".format(ledger.error))
    if snapshot.initialized:
        summary = ledger.summary or {}
        lines.append(
            "未结 {} / 完成 {}{}".format(
                summary.get("open_count", 0),
                summary.get("done_count", 0),
                _format_open_by_status(summary.get("open_by_status") or {}),
            )
        )
        if ledger.send_blocked:
            lines.append("本周期禁止送令：{}".format(ledger.send_block_reason or "账本门禁未通过"))
    else:
        lines.append("仓库尚未初始化任务池。")

    for member in snapshot.members:
        parts = [member.actor]
        if member.roles:
            parts.append("/".join(member.roles))
        parts.append("窗口={}".format(member.window_state.value))
        if member.window_reason:
            parts.append("({})".format(member.window_reason))
        if member.vision and member.vision.current_folder:
            parts.append("当前文件夹={}".format(member.vision.current_folder))
        if member.watch:
            parts.append("账本 action={}".format(member.watch.get("action", "?")))
            if member.watch.get("reason"):
                parts.append("reason={}".format(member.watch["reason"]))
        if member.vision and member.vision.blocked_reason:
            parts.append("阻断={}".format(member.vision.blocked_reason))
        lines.append(" ".join(parts))

    if snapshot.ask_user:
        lines.append("待用户处理 {} 项：".format(len(snapshot.ask_user)))
        for item in snapshot.ask_user:
            lines.append("- [{}] {}".format(item.kind, item.text))
    else:
        lines.append("待用户处理：无。")

    if ledger.next_items:
        lines.append("下一步建议：")
        for item in ledger.next_items[:5]:
            lines.append(
                "- {} -> {}（{}）".format(
                    item.get("task_id", "?"), item.get("action", "?"), item.get("actor", "?")
                )
            )
    if ledger.skipped_items:
        lines.append("跳过原因：")
        for item in ledger.skipped_items[:5]:
            lines.append("- {}：{}".format(item.get("task_id", "?"), item.get("reason", "")))
    for hint in ledger.lease_hints:
        lines.append("租约提示：{}（{}）可回收".format(hint.get("task_id", "?"), hint.get("owner", "?")))
    return "\n".join(lines)


def _format_open_by_status(open_by_status: Dict[str, int]) -> str:
    if not open_by_status:
        return ""
    return "（" + "，".join("{}={}".format(k, v) for k, v in sorted(open_by_status.items())) + "）"


class ModelUnavailable(RuntimeError):
    """Raised internally when address/model is not configured (design.md 10.1)."""


class AnalystClient:
    """OpenAI-compatible Chat Completions client (design.md section 10).

    ``transport`` is ``Callable[[url, headers, payload_bytes, timeout], dict]``
    and defaults to a ``urllib`` implementation; tests inject a fake.
    """

    def __init__(
        self,
        *,
        api_base_url: str = "",
        api_key: str = "",
        vision_model: str = "",
        explain_model: str = "",
        transport: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> None:
        self.api_base_url = str(api_base_url or "").strip().rstrip("/")
        self.api_key = str(api_key or "")
        self.vision_model = str(vision_model or "").strip()
        # Empty explain model shares the vision model (design.md 10 / 16).
        self.explain_model = str(explain_model or "").strip() or self.vision_model
        self._transport = transport or _urllib_transport
        self._tool_support: Optional[bool] = None

    # -- configuration gates -------------------------------------------------
    @property
    def observation_ready(self) -> bool:
        """Window observation only starts with address AND vision model set."""
        return bool(self.api_base_url and self.vision_model)

    @property
    def explanation_ready(self) -> bool:
        return bool(self.api_base_url and self.explain_model)

    def configuration_hint(self) -> str:
        if not self.observation_ready:
            return "先完成模型配置：需要 OpenAI 兼容地址和观察模型名（密钥可选）。"
        return ""

    # -- low level ------------------------------------------------------------
    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        # No Authorization header at all when the key is empty (design.md 10).
        if self.api_key:
            headers["Authorization"] = "Bearer {}".format(self.api_key)
        return headers

    def chat(
        self,
        messages: List[Dict[str, Any]],
        *,
        model: str,
        timeout: float,
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: float = 0.2,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
        url = self.api_base_url + "/chat/completions"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self._transport(url, self._headers(), body, timeout)

    # -- tool support probing (design.md 8.2.2 rule 1 / 10.1) ------------------
    def supports_tool_calls(self) -> bool:
        """Probe once; an interface that rejects tools counts as unsupported."""
        if not self.observation_ready:
            return False
        if self._tool_support is None:
            probe_tool = {
                "type": "function",
                "function": {
                    "name": "probe_capability",
                    "description": "Probe only; never call.",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
            try:
                self.chat(
                    [{"role": "user", "content": "probe"}],
                    model=self.vision_model,
                    timeout=VISION_TIMEOUT_SEC,
                    tools=[probe_tool],
                )
                self._tool_support = True
            except ToolCallRejected:
                self._tool_support = False
            except Exception:
                # Network/HTTP failure is not proof of tool rejection; treat as
                # unsupported for this session and retry on the next probe.
                self._tool_support = False
        return bool(self._tool_support)

    # -- vision reading (design.md 8.2.1) ---------------------------------------
    def read_vision(
        self,
        crops_b64: Dict[str, str],
        *,
        extra_note: str = "",
    ) -> Optional[VisionReading]:
        """Send local crops to the vision model; validated fields only.

        ``crops_b64`` maps region names to base64 PNG data. Only crops of the
        current project's bound window are ever passed (design.md 10.1).
        Returns ``None`` on timeout, malformed output, low confidence or empty
        evidence — the caller records ``unknown`` and keeps observing.
        """
        if not self.observation_ready:
            raise ModelUnavailable(self.configuration_hint())
        content: List[Dict[str, Any]] = [{"type": "text", "text": _vision_user_text(extra_note)}]
        for name in ("sidebar", "header", "composer", "banner", "chat_tail", "window"):
            data = crops_b64.get(name)
            if data:
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,{}".format(data)},
                    }
                )
        if len(content) == 1:
            return None  # nothing to look at
        messages = [
            {"role": "system", "content": VISION_SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ]
        try:
            response = self.chat(
                messages, model=self.vision_model, timeout=VISION_TIMEOUT_SEC
            )
        except Exception:
            return None
        text = _extract_content_text(response)
        payload = _extract_json_object(text)
        if payload is None:
            return None
        payload.setdefault("source", "vision")
        return validate_vision_payload(payload)

    def read_vision_with_tools(
        self,
        crops_b64: Dict[str, str],
        tools: List[Dict[str, Any]],
        *,
        extra_note: str = "",
    ) -> Tuple[Optional[VisionReading], Optional[Dict[str, Any]]]:
        """Vision read that may return a tool call instead of a reading.

        Returns ``(reading, tool_call)`` — exactly one is non-None on success,
        both None on failure. Tool calls are only offered when the model
        supports them and the observation round is still ``unknown`` because
        the current screen is not enough (design.md 8.2.2 rule 1); the
        permission gateway lives in ``observe_tools.py``.
        """
        if not self.observation_ready:
            raise ModelUnavailable(self.configuration_hint())
        if not tools or not self.supports_tool_calls():
            return self.read_vision(crops_b64, extra_note=extra_note), None
        content: List[Dict[str, Any]] = [{"type": "text", "text": _vision_user_text(extra_note)}]
        for name in ("sidebar", "header", "composer", "banner", "chat_tail", "window"):
            data = crops_b64.get(name)
            if data:
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,{}".format(data)},
                    }
                )
        messages = [
            {"role": "system", "content": VISION_SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ]
        try:
            response = self.chat(
                messages, model=self.vision_model, timeout=VISION_TIMEOUT_SEC, tools=tools
            )
        except ToolCallRejected:
            # Interface rejects tool calls: unsupported -> current screen only.
            self._tool_support = False
            return self.read_vision(crops_b64, extra_note=extra_note), None
        except Exception:
            return None, None
        tool_call = _extract_tool_call(response)
        if tool_call is not None:
            return None, tool_call
        text = _extract_content_text(response)
        payload = _extract_json_object(text)
        if payload is None:
            return None, None
        payload.setdefault("source", "vision")
        return validate_vision_payload(payload), None

    # -- explanation (design.md 10.2, phase 3) -----------------------------------
    def explain(self, snapshot: GlobalSnapshot) -> Tuple[str, str]:
        """Chinese progress explanation; falls back to the fact summary.

        Returns ``(text, source)`` where source is ``"model"`` or
        ``"fallback"``. Timeout, errors or missing configuration never break
        monitoring: the fallback carries the "模型分析暂不可用" marker.
        """
        fallback = fact_summary(snapshot)
        if not self.explanation_ready:
            return "{}\n（模型分析暂不可用：未配置说明模型）".format(fallback), "fallback"
        payload = sanitize_snapshot(snapshot)
        messages = [
            {"role": "system", "content": EXPLAIN_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": "以下是脱敏后的任务池快照 JSON，请严格按固定结构输出中文说明：\n{}".format(
                    json.dumps(payload, ensure_ascii=False)
                ),
            },
        ]
        try:
            response = self.chat(
                messages, model=self.explain_model, timeout=EXPLAIN_TIMEOUT_SEC
            )
        except Exception:
            return "{}\n（模型分析暂不可用）".format(fallback), "fallback"
        text = _extract_content_text(response).strip()
        if not text:
            return "{}\n（模型分析暂不可用）".format(fallback), "fallback"
        return text, "model"


class ToolCallRejected(RuntimeError):
    """The API refused the ``tools`` parameter (design.md 8.2.2: unsupported)."""


# ---------------------------------------------------------------------------
# urllib transport + response helpers
# ---------------------------------------------------------------------------


def _urllib_transport(
    url: str, headers: Dict[str, str], body: bytes, timeout: float
) -> Dict[str, Any]:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        lowered = detail.casefold()
        if exc.code in (400, 404, 422) and (
            "tool" in lowered or "function" in lowered or "unsupported" in lowered
        ):
            raise ToolCallRejected(detail or "HTTP {}".format(exc.code)) from exc
        raise RuntimeError("model API HTTP {}: {}".format(exc.code, detail[:500])) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError("model API unreachable: {}".format(exc.reason)) from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError("model API returned non-JSON output") from exc
    if not isinstance(data, dict):
        raise RuntimeError("model API returned a non-object payload")
    return data


def _extract_content_text(response: Dict[str, Any]) -> str:
    choices = response.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        return "\n".join(part for part in parts if part)
    return ""


def _extract_tool_call(response: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    choices = response.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message") or {}
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        first = tool_calls[0]
        if isinstance(first, dict):
            function = first.get("function") or {}
            name = str(function.get("name", ""))
            if name:
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments or "{}")
                    except ValueError:
                        arguments = {}
                return {"name": name, "arguments": arguments if isinstance(arguments, dict) else {}}
    return None


def _extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
        raw = raw.strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(raw[start : end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _vision_user_text(extra_note: str) -> str:
    note = str(extra_note or "").strip()
    if note:
        return "请观察这些局部截图并输出固定 JSON。补充说明：{}".format(note)
    return "请观察这些局部截图并输出固定 JSON。"
