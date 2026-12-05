"""星驰公益站的 `/v1/*` 转发实现。

## 上游能力边界（实测 2026-12-02）

| 端点 | 上游状态 |
|---|---|
| `POST /v1/responses` | 可用（需 Codex CLI 指纹） |
| `POST /v1/chat/completions` | **已停用**，回 400 `chat_completions_disabled` |
| `GET  /v1/models` | 可用（按 key 所属分组返回，GPT公益 组只有 `gpt-6.1-sol`） |

所以这里的核心工作是三件：

1. **协议兜底**：客户端用 chat 协议进来时，把 messages 转成 Responses 的
   `input`，再把 Responses 的 SSE 转回 chat 的 SSE（避免客户端必须会
   Responses 协议）。
2. **选号与换号**：每个请求从池里挑「本轮用量最少」的账号；命中限流/
   额度/鉴权类错误就把它短暂冷却，换下一个号重试，对客户端透明。
3. **指纹**：上游要 Codex CLI 的 UA + originator，见 `core/client.py`。
"""
from __future__ import annotations

import asyncio
import copy
import http.client
import json
import logging
import os
import time

from fastapi.responses import JSONResponse, StreamingResponse

from admin.db import SessionLocal
from admin.platform import shared
from admin.platform.xingchi import compaction
from admin.platform.xingchi import observe
from admin.platform.xingchi.core import client
from admin.platform.xingchi.services import accounts as xaccounts

logger = logging.getLogger("admin.platform.xingchi.gateway")

PLATFORM = "xingchi"
MAX_ATTEMPTS = 3
#: 命中「会话轮次上限」后，最多再折叠这么多次（预算每次都折半，两轮足够收敛）。
MAX_TIGHTEN = 2

PATHS = frozenset({
    "/v1/responses",
    "/v1/chat/completions",
    "/v1/models",
    "/v1/balance",
})

#: 这些上游状态表示「这个号不能用了」，换号重试没有副作用。
_SWITCH_STATUS = frozenset({401, 402, 403, 429})


def _err(status: int, code: str, message: str, *, typ: str = "api_error",
         param: str | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": typ, "code": code,
                           **({"param": param} if param is not None else {})}},
    )


def _client_ip(request) -> str:
    try:
        forwarded = request.headers.get("x-forwarded-for") or ""
        if forwarded:
            return forwarded.split(",")[0].strip()
        return request.client.host if request.client else ""
    except Exception:  # noqa: BLE001
        return ""


def _extract_usage(obj) -> dict:
    """从 responses 对象里挑出 usage（上游用 input/output_tokens 命名）。"""
    if not isinstance(obj, dict):
        return {}
    raw = obj.get("usage")
    if not isinstance(raw, dict):
        return {}

    def count(primary, alias):
        value = raw.get(primary)
        # 合法整数零不是缺失；其余旧值域/回退行为留给原有契约。
        if type(value) is int and value == 0:
            return value
        return value or raw.get(alias) or 0

    return {
        "prompt_tokens": count("input_tokens", "prompt_tokens"),
        "completion_tokens": count("output_tokens", "completion_tokens"),
        "total_tokens": raw.get("total_tokens")
        or ((raw.get("input_tokens") or 0) + (raw.get("output_tokens") or 0)),
    }


def _bill(request, acc, model: str, usage: dict, *, started: float | None = None,
          error: str = "", ttfb_ms: int | None = None, latency_ms: int | None = None) -> None:
    """落一条 usage_logs。**绝不抛** —— 记账失败不能影响转发。

    这一行是控制台「请求日志 / 用量统计 / 账号用量」的唯一数据源：
    `request_audits` 只记到了「有这次请求」，token 数、账号归属、耗时都在这里。
    """
    try:
        elapsed = int((time.perf_counter() - started) * 1000) if started else None
        latency = latency_ms or elapsed
        ttfb = ttfb_ms or latency
        if ttfb and latency and ttfb > latency:
            ttfb, latency = latency, ttfb
        with SessionLocal() as db:
            key = shared.key_row(db, request)
            shared.record_usage(
                db,
                key_id=int(getattr(key, "id", 0) or 0),
                account_id=int(getattr(acc, "id", 0) or 0),
                model=model,
                usage=usage if isinstance(usage, dict) else {},
                public_platform=PLATFORM,
                storage=xaccounts.PLATFORM,
                error_kind=error,
                client_ip=_client_ip(request),
                use_case="xingchi-chat", seq=1,
                ttfb_ms=ttfb, latency_ms=latency,
                reasoning_effort=shared.reasoning_effort_of_request(request),
                # 站点自己按 key 结算额度，本地账号余额只是展示；再扣一次会
                # 和站点侧的真实余额越差越多。Key 侧预算仍然要累计。
                deduct=False, charge_key=True,
            )
    except Exception:  # noqa: BLE001
        logger.exception("星驰记账失败")


async def _body_of(request) -> dict:
    raw = await request.body()
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return {}


def _session_key_of(request, body: dict) -> str:
    """算会话粘性键。

    优先级：`X-Session-Id` / `X-Conversation-Id` / `Idempotency-Key` 头，
    退而在请求体上取稳定指纹 —— `instructions`（Responses 的系统提示）或
    `messages[:2]`（chat 的系统提示 + 首条用户消息）。同一会话的连续请求
    这几段是不变的，所以能把它们钉在同一个号上。
    """
    import hashlib

    try:
        headers = getattr(request, "headers", {}) or {}
        for name in ("x-session-id", "x-conversation-id", "idempotency-key"):
            v = (headers.get(name) or "").strip() if hasattr(headers, "get") else ""
            if v:
                return "sid:" + v
    except Exception:  # noqa: BLE001
        pass

    parts: list[str] = []
    instr = body.get("instructions")
    if isinstance(instr, str) and instr:
        parts.append(instr[:400])
    msgs = body.get("messages") or []
    for m in msgs[:2]:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, str):
            parts.append(c[:400])
        else:
            parts.append(json.dumps(c, ensure_ascii=False)[:400])
    if not parts:
        return ""
    return "h:" + hashlib.sha1("\u0000".join(parts).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# chat/completions → responses 的请求体转换
# ---------------------------------------------------------------------------
def _chat_response_format_to_text(value):
    """Translate Chat JSON/text formatting to the Responses `text.format` shape."""
    if not isinstance(value, dict):
        raise _ChatConversionError("response_format", "expected a format object")
    kind = str(value.get("type") or "").strip().lower()
    if kind == "text":
        _chat_fields(value, {"type"}, "response_format")
        return {"type": "text"}
    if kind == "json_schema":
        _chat_fields(value, {"type", "json_schema"}, "response_format")
        source = value.get("json_schema")
        _chat_fields(source, {"name", "description", "schema", "strict"}, "response_format.json_schema")
        result = {"type": "json_schema"}
        for key in ("name", "description", "schema", "strict"):
            if key in source:
                result[key] = source[key]
        return result
    if kind == "json_object":
        _chat_fields(value, {"type"}, "response_format")
        # Responses-compatible permissive object schema for Chat's JSON mode.
        return {"type": "json_schema", "name": "json_object",
                "schema": {"type": "object", "additionalProperties": True},
                "strict": False}
    raise _ChatConversionError("response_format.type", "format has no verified equivalent")


class _ChatConversionError(ValueError):
    """A visible capability boundary, never a partially converted request."""

    def __init__(self, param: str, reason: str):
        self.param = param
        super().__init__(
            f"Cannot safely convert {param}: {reason}. "
            "Request was not forwarded; the original payload was not modified. "
            "Native /v1/responses input requires provider support for that form.")


def _chat_fields(value, allowed, path):
    if not isinstance(value, dict):
        raise _ChatConversionError(path, "expected an object")
    for key in value:
        if key not in allowed and value[key] is not None:
            raise _ChatConversionError(path + "." + key, "no equivalent Responses field")


def _chat_string(value, path, *, nonempty=False):
    if not isinstance(value, str) or (nonempty and not value):
        raise _ChatConversionError(path, "expected a nonempty string" if nonempty else "expected a string")
    return value


def _chat_parts(content, role, path):
    """Translate native media, retaining blocks, order, and image detail.

    Easy input messages retain assistant image history in its original role.
    This is a wire representation, not a claim that a provider/model accepts it.
    Audio/video/opaque extensions have no verified equivalent here: fail closed
    rather than dropping them or pretending their JSON is visible media.
    """
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        raise _ChatConversionError(path, "expected text or a content-block array")
    parts = []
    for index, part in enumerate(content):
        at = f"{path}[{index}]"
        if not isinstance(part, dict):
            raise _ChatConversionError(at, "expected a content-block object")
        kind = part.get("type")
        if kind in ("text", "input_text", "output_text"):
            _chat_fields(part, {"type", "text", "annotations"}, at)
            text = _chat_string(part.get("text"), at + ".text")
            parts.append({**part, "type": "output_text" if role == "assistant" else "input_text", "text": text})
        elif kind == "image_url":
            _chat_fields(part, {"type", "image_url"}, at)
            image = part.get("image_url")
            if isinstance(image, str):
                image = {"url": image}
            _chat_fields(image, {"url", "detail"}, at + ".image_url")
            image_part = {"type": "input_image", "image_url": _chat_string(
                image.get("url"), at + ".image_url.url", nonempty=True)}
            if "detail" in image:
                image_part["detail"] = image["detail"]
            parts.append(image_part)
        elif kind in ("file", "input_file", "input_image"):
            if kind == "file":
                _chat_fields(part, {"type", "file"}, at)
                media, target = part.get("file"), "input_file"
            else:
                media, target = part, kind
            keys = ({"type", "file_id", "file_data", "file_url", "filename"}
                    if target == "input_file" else {"type", "image_url", "file_id", "detail"})
            _chat_fields(media, keys, at)
            sources = ("file_id", "file_data", "file_url") if target == "input_file" else ("image_url", "file_id")
            if sum(isinstance(media.get(k), str) and bool(media[k]) for k in sources) != 1:
                raise _ChatConversionError(at, "media requires exactly one nonempty source")
            parts.append({**media, "type": target})
        elif kind == "refusal" and role == "assistant":
            _chat_fields(part, {"type", "refusal"}, at)
            parts.append({"type": "refusal", "refusal": _chat_string(part.get("refusal"), at + ".refusal")})
        else:
            raise _ChatConversionError(at + ".type", "unverified or unsupported content modality; it cannot be discarded or flattened")
    if role == "assistant" and any(p["type"] in ("input_image", "input_file") for p in parts):
        if any(p["type"] == "refusal" or "annotations" in p for p in parts):
            raise _ChatConversionError(path, "mixed assistant input media and output-only fields have no equivalent message shape")
        parts = [{**p, "type": "input_text"} if p["type"] == "output_text" else p for p in parts]
    return parts


def _chat_tool(value, path, *, choice=False):
    if not isinstance(value, dict) or value.get("type") not in ("function", "custom"):
        raise _ChatConversionError(path, "only function/custom tools have an equivalent Chat mapping")
    kind = value["type"]
    if kind in value:
        _chat_fields(value, {"type", kind}, path)
        definition = value[kind]
    else:
        definition = {k: v for k, v in value.items() if k != "type"}
    keys = {"name"} if choice else ({"name", "description", "parameters", "strict"}
                                        if kind == "function" else {"name", "description", "format"})
    _chat_fields(definition, keys, path + "." + kind)
    _chat_string(definition.get("name"), path + "." + kind + ".name", nonempty=True)
    return {"type": kind, **definition}


def _chat_tool_choice(value, path):
    if isinstance(value, str) and value in ("none", "auto", "required"):
        return value
    if isinstance(value, dict) and value.get("type") == "allowed_tools":
        nested = value.get("allowed_tools", value)
        _chat_fields(value, {"type", "allowed_tools"} if "allowed_tools" in value else {"type", "mode", "tools"}, path)
        _chat_fields(nested, {"type", "mode", "tools"}, path + ".allowed_tools")
        if nested.get("type") not in (None, "allowed_tools"):
            raise _ChatConversionError(path + ".allowed_tools.type", "invalid allowed_tools type")
        if nested.get("mode") not in ("auto", "required") or not isinstance(nested.get("tools"), list):
            raise _ChatConversionError(path, "invalid allowed_tools selection")
        return {"type": "allowed_tools", "mode": nested["mode"], "tools": [
            _chat_tool(t, f"{path}.tools[{i}]", choice=True) for i, t in enumerate(nested["tools"])]}
    return _chat_tool(value, path, choice=True)


def chat_to_responses(body: dict) -> dict:
    """Lossless supported Chat conversion; never silently drop unknown content.

    Preserve instruction roles in place, native image/file blocks, tool identity
    and schemas. Unsupported forms fail before account selection/network IO.
    Successful conversion alone does not establish upstream/model capability.
    """
    passthrough = {"model", "temperature", "top_p", "presence_penalty", "frequency_penalty",
                   "seed", "parallel_tool_calls", "user", "metadata", "reasoning", "text",
                   "instructions", "include", "truncation", "service_tier", "safety_identifier",
                   "prompt_cache_key", "prompt_cache_retention"}
    mapped = {"messages", "store", "stream", "max_tokens", "max_completion_tokens", "max_output_tokens",
              "tools", "tool_choice", "functions", "function_call", "response_format", "reasoning_effort",
              "n", "modalities", "logprobs", "top_logprobs", "stream_options", "verbosity"}
    _chat_fields(body, passthrough | mapped, "body")
    if body.get("stream") is not None and not isinstance(body["stream"], bool):
        raise _ChatConversionError("stream", "expected a boolean")
    for key, default in (("n", 1), ("modalities", ["text"]), ("logprobs", False), ("top_logprobs", 0)):
        if body.get(key) is not None and body[key] != default:
            raise _ChatConversionError(key, "requested output feature has no equivalent Chat response conversion")
    if body.get("stream_options") is not None:
        _chat_fields(body["stream_options"], {"include_usage"}, "stream_options")
        if body["stream_options"].get("include_usage") is not None and not isinstance(body["stream_options"]["include_usage"], bool):
            raise _ChatConversionError("stream_options.include_usage", "expected a boolean")
    msgs = body.get("messages")
    if not isinstance(msgs, list) or not msgs:
        raise _ChatConversionError("messages", "expected a nonempty message array")
    # Detach retained nested schema/media/metadata from the caller as well.
    body = copy.deepcopy(body)
    msgs = body["messages"]
    out = {key: body[key] for key in passthrough if key in body and body[key] is not None}
    items, calls, completed, legacy = [], {}, set(), {}
    explicit_ids = {tc.get("id") for m in msgs if isinstance(m, dict) and isinstance(m.get("tool_calls"), list)
                    for tc in m["tool_calls"] if isinstance(tc, dict) and isinstance(tc.get("id"), str)}
    for index, m in enumerate(msgs):
        at = f"messages[{index}]"
        if not isinstance(m, dict):
            raise _ChatConversionError(at, "expected a message object")
        role = m.get("role")
        if role not in ("system", "developer", "user", "assistant", "tool", "function"):
            raise _ChatConversionError(at + ".role", "unknown role cannot be reassigned")
        allowed = {"role", "content", "id"}
        if role == "assistant":
            allowed |= {"tool_calls", "function_call", "refusal"}
        elif role == "tool":
            allowed |= {"tool_call_id", "name"}
        elif role == "function":
            allowed |= {"name"}
        _chat_fields(m, allowed, at)
        content = m.get("content")
        if role in ("tool", "function"):
            cid = m.get("tool_call_id")
            if role == "function":
                name = _chat_string(m.get("name"), at + ".name", nonempty=True)
                pending = [c for c in legacy.get(name, []) if c not in completed]
                if len(pending) != 1:
                    raise _ChatConversionError(at, "legacy function result has no unique preceding call")
                cid = pending[0]
            _chat_string(cid, at + ".tool_call_id", nonempty=True)
            if cid not in calls or cid in completed:
                raise _ChatConversionError(at + ".tool_call_id", "result requires one matching preceding, unanswered call")
            kind, name = calls[cid]
            if m.get("name") is not None and m["name"] != name:
                raise _ChatConversionError(at + ".name", "tool result name conflicts with the referenced call")
            item = {"type": kind + "_call_output" if kind == "function" else "custom_tool_call_output",
                    "call_id": cid, "output": content if isinstance(content, str) else _chat_parts(content, "tool", at + ".content")}
            completed.add(cid)
            if "id" in m:
                item["id"] = m["id"]
            items.append(item)
            continue
        parts = _chat_parts(content, role, at + ".content") if content is not None else []
        if m.get("refusal") is not None:
            parts += _chat_parts([{"type": "refusal", "refusal": m["refusal"]}], role, at + ".refusal")
            # Revalidate the complete assistant message, including output-only refusal.
            if any(p["type"] in ("input_image", "input_file") for p in parts):
                raise _ChatConversionError(at, "assistant media and refusal cannot share an equivalent message shape")
        tool_calls = m.get("tool_calls")
        if tool_calls is not None and not isinstance(tool_calls, list):
            raise _ChatConversionError(at + ".tool_calls", "expected an array")
        if parts or content is not None or "id" in m:
            items.append({"type": "message", "role": role, "content": parts,
                          **({"id": m["id"]} if "id" in m else {})})
        elif role != "assistant" or not (tool_calls or m.get("function_call")):
            raise _ChatConversionError(at + ".content", "missing message content")
        if m.get("function_call") is not None:
            if tool_calls:
                raise _ChatConversionError(at, "legacy and modern tool calls cannot be combined in one message")
            _chat_fields(m["function_call"], {"name", "arguments"}, at + ".function_call")
            legacy_name = _chat_string(m["function_call"].get("name"), at + ".function_call.name", nonempty=True)
            cid = f"chat_function_call_{index}"
            while cid in explicit_ids:
                cid += "_"
            tool_calls = [{"id": cid, "type": "function", "function": m["function_call"]}]
            legacy.setdefault(legacy_name, []).append(cid)
        for slot, tc in enumerate(tool_calls or []):
            where = f"{at}.tool_calls[{slot}]"
            _chat_fields(tc, {"id", "type", "function", "custom"}, where)
            kind = tc.get("type", "function" if "function" in tc else None)
            if kind not in ("function", "custom"):
                raise _ChatConversionError(where + ".type", "tool-call type has no equivalent mapping")
            if ("custom" if kind == "function" else "function") in tc:
                raise _ChatConversionError(where, "conflicting tool-call payloads")
            call = tc.get(kind)
            value_key = "arguments" if kind == "function" else "input"
            _chat_fields(call, {"name", value_key}, where + "." + kind)
            cid = _chat_string(tc.get("id"), where + ".id", nonempty=True)
            if cid in calls:
                raise _ChatConversionError(where + ".id", "duplicate call identity")
            name = _chat_string(call.get("name"), where + "." + kind + ".name", nonempty=True)
            value = _chat_string(call.get(value_key), where + "." + kind + "." + value_key)
            calls[cid] = (kind, name)
            items.append({"type": "function_call" if kind == "function" else "custom_tool_call",
                          "call_id": cid, "name": name, value_key: value})
    out.update(input=items, store=False, stream=bool(body.get("stream")))
    limits = [body[k] for k in ("max_completion_tokens", "max_tokens", "max_output_tokens") if body.get(k) is not None]
    if limits:
        if any(v != limits[0] for v in limits):
            raise _ChatConversionError("max_completion_tokens", "conflicting output-token limits")
        out["max_output_tokens"] = limits[0]
    if body.get("tools") is not None and body.get("functions") is not None:
        raise _ChatConversionError("tools", "legacy and modern tool definitions conflict")
    tools = body.get("tools")
    if body.get("functions") is not None:
        if not isinstance(body["functions"], list):
            raise _ChatConversionError("functions", "expected an array")
        tools = [{"type": "function", "function": fn} for fn in body["functions"]]
    if tools is not None:
        if not isinstance(tools, list):
            raise _ChatConversionError("tools", "expected an array")
        out["tools"] = [_chat_tool(t, f"tools[{i}]") for i, t in enumerate(tools)]
    if body.get("response_format") is not None:
        converted = _chat_response_format_to_text(body["response_format"])
        text = out.setdefault("text", {})
        if not isinstance(text, dict) or ("format" in text and text["format"] != converted):
            raise _ChatConversionError("response_format", "conflicting text format constraints")
        text["format"] = converted
    if body.get("verbosity") is not None:
        text = out.setdefault("text", {})
        if not isinstance(text, dict) or ("verbosity" in text and text["verbosity"] != body["verbosity"]):
            raise _ChatConversionError("verbosity", "conflicting text verbosity constraints")
        text["verbosity"] = body["verbosity"]
    if body.get("reasoning_effort") is not None:
        effort = _chat_string(body["reasoning_effort"], "reasoning_effort", nonempty=True).strip().lower()
        if not effort:
            raise _ChatConversionError("reasoning_effort", "expected a nonempty effort")
        reasoning = out.setdefault("reasoning", {})
        if not isinstance(reasoning, dict) or ("effort" in reasoning and reasoning["effort"] != effort):
            raise _ChatConversionError("reasoning_effort", "conflicting reasoning constraints")
        reasoning["effort"] = effort
    choice = body.get("tool_choice")
    if body.get("function_call") is not None:
        if choice is not None:
            raise _ChatConversionError("tool_choice", "legacy and modern tool selections conflict")
        choice = body["function_call"]
        if isinstance(choice, dict):
            choice = {"type": "function", "function": choice}
    if choice is not None:
        out["tool_choice"] = _chat_tool_choice(choice, "tool_choice")
    return out


# ---------------------------------------------------------------------------
# Responses SSE → chat/completions SSE 的响应转换
# ---------------------------------------------------------------------------
def _sse(obj) -> bytes:
    if isinstance(obj, (dict, list)):
        return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")
    return ("data: " + str(obj) + "\n\n").encode("utf-8")


class _ChatStreamShim:
    """把 Responses 的事件流翻译成 chat.completion.chunk 流。"""

    def __init__(self, model: str, *, want_reasoning: bool = True):
        self.model = model
        self.want_reasoning = want_reasoning
        self.started = False
        self.tool_index = -1
        self.finish = None
        #: 上游在 response.completed 里给的 usage，流结束后记账用
        self.usage: dict = {}

    def _chunk(self, delta: dict, finish=None) -> dict:
        return {
            "id": "chatcmpl-xingchi",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }

    def feed(self, event: dict) -> list[bytes]:
        out: list[bytes] = []
        etype = event.get("type") or ""
        if not self.started:
            self.started = True
            out.append(_sse(self._chunk({"role": "assistant"})))
        if etype in ("response.output_text.delta", "response.refusal.delta"):
            text = event.get("delta") or ""
            if text:
                out.append(_sse(self._chunk({"content": text})))
        elif etype.startswith("response.reasoning") and etype.endswith(".delta"):
            if self.want_reasoning:
                text = event.get("delta") or ""
                if text:
                    out.append(_sse(self._chunk({"reasoning_content": text})))
        elif etype == "response.output_item.added":
            item = event.get("item") or {}
            if item.get("type") == "function_call":
                self.tool_index += 1
                out.append(_sse(self._chunk({"tool_calls": [{
                    "index": self.tool_index,
                    "id": item.get("call_id") or item.get("id") or "",
                    "type": "function",
                    "function": {"name": item.get("name") or "", "arguments": ""},
                }]})))
        elif etype == "response.function_call_arguments.delta":
            if self.tool_index >= 0:
                out.append(_sse(self._chunk({"tool_calls": [{
                    "index": self.tool_index,
                    "function": {"arguments": event.get("delta") or ""},
                }]})))
        elif etype == "response.completed":
            resp = event.get("response") or {}
            self.usage = _extract_usage(resp)
            if resp.get("status") == "incomplete":
                self.finish = "length"
            else:
                self.finish = "tool_calls" if self.tool_index >= 0 else "stop"
            out.append(_sse(self._chunk({}, self.finish)))
            usage = resp.get("usage") or {}
            if usage:
                out.append(_sse({
                    "id": "chatcmpl-xingchi",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": self.model,
                    "choices": [],
                    "usage": {
                        "prompt_tokens": usage.get("input_tokens") or 0,
                        "completion_tokens": usage.get("output_tokens") or 0,
                        "total_tokens": usage.get("total_tokens")
                        or ((usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)),
                    },
                }))
            out.append(b"data: [DONE]\n\n")
        elif etype == "response.failed":
            err = (event.get("response") or {}).get("error") or {}
            out.append(_sse({"error": {"message": err.get("message") or "upstream failed",
                                       "type": "api_error"}}))
            out.append(b"data: [DONE]\n\n")
        return out


def _drain(resp) -> bytes:
    """在线程里把上游响应读完并关闭（同步 IO，不能占事件循环）。"""
    try:
        return resp.read()
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass


def _aggregate(raw: bytes, body: dict, mode: str, model: str,
               usage_sink: dict | None = None) -> JSONResponse:
    """把整段响应聚合成一条非流式回复。"""
    text = raw.decode("utf-8", "replace")
    if mode == "responses":
        # 上游对 stream:false 直接回 Responses JSON；带 stream:true 时是 SSE
        stripped = text.lstrip()
        if stripped.startswith("{"):
            try:
                obj = json.loads(stripped)
                if obj.get("id") or obj.get("object") == "response":
                    if usage_sink is not None:
                        usage_sink.update(_extract_usage(obj))
                    return JSONResponse(content=obj)
            except Exception:  # noqa: BLE001
                pass
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("data:"):
                p = s[5:].strip()
                if p and p != "[DONE]":
                    try:
                        ev = json.loads(p)
                    except Exception:  # noqa: BLE001
                        continue
                    if ev.get("type") == "response.completed":
                        if usage_sink is not None:
                            usage_sink.update(_extract_usage(ev.get("response")))
                        return JSONResponse(content=ev.get("response") or {})
        return JSONResponse(content={"raw": text[:4000]})

    # chat 非流式：用 shim 把 SSE 聚合成一条完整回复
    shim = _ChatStreamShim(model)
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_by_index: dict[int, dict] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("data:"):
            continue
        p = s[5:].strip()
        if not p or p == "[DONE]":
            continue
        try:
            ev = json.loads(p)
        except Exception:  # noqa: BLE001
            continue
        for chunk in shim.feed(ev):
            try:
                obj = json.loads(chunk.decode("utf-8")[5:].strip())
            except Exception:  # noqa: BLE001
                continue
            for ch in obj.get("choices") or []:
                d = ch.get("delta") or {}
                if d.get("content"):
                    content_parts.append(d["content"])
                if d.get("reasoning_content"):
                    reasoning_parts.append(d["reasoning_content"])
                for tc in d.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    slot = tool_by_index.setdefault(
                        idx, {"id": tc.get("id") or "", "type": "function",
                              "function": {"name": "", "arguments": ""}})
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += fn["arguments"]
    if usage_sink is not None and getattr(shim, "usage", None):
        usage_sink.update(shim.usage)
    msg = {"role": "assistant", "content": "".join(content_parts)}
    if reasoning_parts:
        msg["reasoning_content"] = "".join(reasoning_parts)
    if tool_by_index:
        msg["tool_calls"] = [tool_by_index[k] for k in sorted(tool_by_index)]
    return JSONResponse(content={
        "id": "chatcmpl-xingchi",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": msg, "finish_reason": shim.finish or "stop"}],
    })


async def _relay(resp, *, mode: str, model: str, on_close=None, usage_sink=None,
                 observation=None):
    """把上游字节流转成客户端要的流。mode: `responses` 原样 / `chat` 翻译。

    `on_close` 在流真正结束（或异常）时调用一次 —— 用来释放账号并发槽，
    必须等流写完再放，否则同一个号会被下一个请求抢走。

    `observation` 只做旁路统计：每读到一行喂一次 `feed_line`，收尾时按
    结束原因（eof / cancelled / error）记一行最终记录；它从不改变转发行为。
    """
    shim = _ChatStreamShim(model) if mode == "chat" else None
    loop = asyncio.get_running_loop()
    reason = "eof"
    try:
        must_stop = False
        while True:
            if must_stop:
                break
            try:
                line = await loop.run_in_executor(None, resp.readline)
            except (OSError, TimeoutError, http.client.HTTPException) as exc:
                # 分块尾缺失（IncompleteRead）或连接被重置时，已经收到的字节仍然有效。
                # 先交给下面的解析/透传路径，再按 EOF 收尾 —— 在部分响应已经发出之后
                # 再抛异常，只会让 ASGI 层中断连接，客户端连已解析的内容都拿不到。
                line = bytes(getattr(exc, "partial", b"") or b"")
                must_stop = True
                logger.warning("星驰上游流读取中断：%s，已收到的 %d 字节仍照常下发",
                               type(exc).__name__, len(line))
            if not line:
                break
            observe.safe(observation, "feed_line", line)
            text = line.decode("utf-8", "replace")
            if shim is None:
                # responses 原样透传：顺手从 SSE 里捞 usage（只在含 usage 的行上解析）
                if usage_sink is not None and "usage" in text:
                    stripped = text.strip()
                    if stripped.startswith("data:"):
                        payload = stripped[5:].strip()
                        if payload and payload != "[DONE]":
                            try:
                                ev = json.loads(payload)
                            except Exception:  # noqa: BLE001
                                ev = None
                            if isinstance(ev, dict) and ev.get("type") == "response.completed":
                                got = _extract_usage(ev.get("response"))
                                if got:
                                    usage_sink.update(got)
                yield line
                continue
            stripped = text.strip()
            if not stripped.startswith("data:"):
                continue
            payload = stripped[5:].strip()
            if payload in ("", "[DONE]"):
                continue
            try:
                event = json.loads(payload)
            except Exception:  # noqa: BLE001
                continue
            for chunk in shim.feed(event):
                yield chunk
    except (asyncio.CancelledError, GeneratorExit):
        # 只为观测标注结束原因；异常照原样抛出，转发行为不变。
        reason = "cancelled"
        raise
    except BaseException:
        reason = "error"
        raise
    finally:
        try:
            await loop.run_in_executor(None, resp.close)
        except Exception:  # noqa: BLE001
            pass
        if shim is not None and usage_sink is not None and getattr(shim, "usage", None):
            usage_sink.update(shim.usage)
        observe.safe(observation, "finish", reason, http_status=200)
        if on_close is not None:
            try:
                on_close()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# Optional lossless history: default off; all modes have final-send guards.
# ---------------------------------------------------------------------------
COMPACT_TURNS_ENV = "XINGCHI_COMPACT_TURNS"
COMPACTION_HEADER = "X-Xingchi-Compaction"


class CompactionBlocked(RuntimeError):
    """Cannot safely send this history; nothing is truncated or sent upstream."""


def compact_turns_limit() -> int:
    """Legacy opt-in target. Nonpositive/unset values do not enable folding."""
    raw = (os.environ.get(COMPACT_TURNS_ENV) or "").strip()
    try:
        value = int(raw) if raw else 0
    except (TypeError, ValueError):
        logger.warning("%s is not an integer; optional folding remains off", COMPACT_TURNS_ENV)
        value = 0
    return min(value, compaction.GATEWAY_CALL_LIMIT) if value > 0 else 0


def _compaction_policy() -> tuple[str, int]:
    """Explicit MODE/file wins; otherwise only positive legacy TURNS opts in.

    Disabled means no budget folding, never legacy history.pack. Structural
    normalization and the native/reference/hard-budget send guard remain active.
    """
    mode = compaction.env_mode(default="fold" if compact_turns_limit() > 0 else "off")
    return mode, compaction.env_turns() if mode in {"fold", "flatten_all"} else 0


def _count_model_turns(upstream_body: dict) -> int:
    """Conservative budget: native user + agent_message + native tool calls."""
    items = upstream_body.get("input")
    if isinstance(items, str):
        return 1  # Canonical string input is one native user message.
    if isinstance(items, list):
        return compaction.count_model_turns(items, mode="turns")
    msgs = upstream_body.get("messages")
    if isinstance(msgs, list):
        return compaction.count_model_turns(msgs, mode="turns")
    return 0


def _model_runs_of(upstream_body: dict) -> int:
    """Diagnostic normalized segments; not a substitute for the request budget."""
    items = upstream_body.get("input")
    if isinstance(items, list):
        return compaction.count_model_runs(items)
    msgs = upstream_body.get("messages")
    if isinstance(msgs, list):
        return compaction.count_model_runs(msgs)
    return 0


def _fold_body(upstream_body: dict, max_turns: int, *,
               aggressive: bool = False, compact_mode: str | None = None,
               hard_limit: int | None = None) -> tuple[dict, dict]:
    """把超限的历史折叠成「pinned + 历史转录 + 尾部 K 回合」。

    不透明载荷、引用或预算不允许安全转换时返回 blocked_reason。
    禁止通过裁掉正文或缩小字符预算来伪装成折叠成功。

    `hard_limit` 默认 100（上游/网关硬限）；上游 400 收窄重试时传更小的
    new_target，避免“≤100 就放行”的回退把重试又变成原样发送。
    """
    items = upstream_body.get("input")
    if not isinstance(items, list) or not items:
        return upstream_body, {}
    normalized, normalization = compaction.normalize_native_history(items)
    if normalization.get("blocked_reason"):
        return upstream_body, normalization
    if normalized is not items:
        clean = dict(upstream_body)
        clean["input"] = normalized
        out, stats = _fold_body(clean, max_turns, aggressive=aggressive,
            compact_mode=compact_mode, hard_limit=hard_limit)
        stats = {**stats, **normalization,
            "before": _count_model_turns(upstream_body), "after": _count_model_turns(out),
            "folded": stats.get("folded", 0) + normalization["normalized"],
            "preserved_incomplete": stats.get("preserved_incomplete", 0)
                                      + normalization["preserved_incomplete"],
            "model_runs_before": _model_runs_of(upstream_body),
            "model_runs_after": _model_runs_of(out),
            "tool_calls_before": compaction.count_tool_calls(items),
            "tool_calls_after": compaction.count_tool_calls(out.get("input") or [])}
        return out, stats
    if max_turns <= 0:
        return upstream_body, {}
    try:
        limit = int(hard_limit) if hard_limit is not None else compaction.GATEWAY_CALL_LIMIT
    except (TypeError, ValueError):
        limit = compaction.GATEWAY_CALL_LIMIT
    limit = max(1, min(limit, compaction.GATEWAY_CALL_LIMIT))
    if compaction.is_compaction_request(items):
        logger.info("星驰收到 compaction_trigger：原样透传，不做折叠")
        runs = compaction.count_model_runs(items)
        # Native compact is exempt from the ordinary fold target, but the full
        # upstream budget still includes user and agent messages, not just calls.
        stats = {"skipped": "compaction_trigger", "model_runs_before": runs,
                 "model_runs_after": runs, "before": _count_model_turns(upstream_body),
                 "after": _count_model_turns(upstream_body)}
        if _count_model_turns(upstream_body) > limit:
            stats["blocked_reason"] = "compaction_trigger_exceeds_limit"
        return upstream_body, stats

    base_digest = compaction.env_digest_chars()
    block = compaction.env_block_calls()
    step_turns = compaction.env_step_turns()
    tail = compaction.env_tail_calls()
    flatten_all = (compact_mode or compaction.env_mode()) == "flatten_all"
    step_enabled = (not flatten_all and not aggressive and step_turns > 0
                    and step_turns < max_turns and limit == compaction.GATEWAY_CALL_LIMIT)
    if step_enabled:
        # The raw-turn staircase has its own unit. Keep the configured recent
        # call tail fixed instead of clamping it again to a dynamic target.
        resolved_tail, resolved_block = max(0, tail), max(1, block)
    else:
        # A softer target/retry limit cannot revoke the configured native-call
        # tail. Only coordinate the block unit; refuse if protection prevents
        # a safe result rather than silently exposing recent tool receipts as text.
        _, resolved_block = compaction.fold_settings(max_turns, tail, block)
        resolved_tail = max(0, tail)
    if (tail, block) != (resolved_tail, resolved_block):
        logger.warning("星驰折叠配置已协调：turns=%d tail=%d->%d block=%d->%d",
                       max_turns, tail, resolved_tail, block, resolved_block)
    new_items, stats = compaction.fold_items(
        items, max_calls=max_turns, tail_calls=resolved_tail,
        block_calls=resolved_block, digest_chars=base_digest,
        line_chars=compaction.env_line_chars(),
        aggressive=aggressive, flatten_all=flatten_all, count_mode="turns",
        step_turns=step_turns,
        hard_limit=limit,
    )
    runs_before = compaction.count_model_runs(items)
    runs_after = compaction.count_model_runs(new_items)
    budget_before = _count_model_turns(upstream_body)
    budget_after = compaction.count_model_turns(new_items, mode="turns")
    stats.update(before=budget_before, after=budget_after,
                 model_runs_before=runs_before, model_runs_after=runs_after,
                 tool_calls_before=compaction.count_tool_calls(items),
                 tool_calls_after=compaction.count_tool_calls(new_items))
    if (stats.get("blocked_reason") and budget_before > compaction.GATEWAY_CALL_LIMIT
            and (compact_mode or compaction.env_mode()) == "fold"
            and not any(upstream_body.get(key) for key in (
                "previous_response_id", "conversation", "conversation_id"))
            and not compaction.validate(items)):
        # Ordinary selection (including bounded rejection recovery) always runs
        # first. A rich fallback has a separate native-user cost and never calls
        # fold_items recursively. It uses the original complete valid history,
        # targets the hard limit, and protects at least 65 native call receipts.
        rich_items, rich_stats = compaction.fold_rich_items(
            items, hard_limit=limit, tail_calls=max(65, resolved_tail),
            digest_chars=base_digest, line_chars=compaction.env_line_chars())
        if not rich_stats.get("blocked_reason") and rich_stats.get("folded"):
            prior_reason = stats["blocked_reason"]
            stats = {**stats, **rich_stats}
            stats.pop("blocked_reason", None)
            stats.pop("quota_unavailable", None)
            stats.pop("quota_unavailable_reason", None)
            new_items = rich_items
            budget_after = compaction.count_model_turns(new_items, mode="turns")
            runs_after = compaction.count_model_runs(new_items)
            stats.update(after=budget_after, model_runs_after=runs_after,
                         tool_calls_after=compaction.count_tool_calls(new_items),
                         target=min(max_turns, limit),
                         target_unmet=budget_after > min(max_turns, limit),
                         fallback_target=limit, fallback_reason=prior_reason)
            if stats.get("step_turns"):
                stats["step_fallback"] = True
        else:
            stats.update(rich_fallback_attempted=True,
                         rich_fallback_reason=rich_stats.get("blocked_reason"))
    if stats.get("blocked_reason"):
        # Archive caps constrain generated transcripts, not a valid unchanged
        # request already within the hard limit. A soft target must not turn
        # an optional archive into a permanent rejection (also with step=0).
        if (budget_before <= limit and stats.get("blocked_reason") in (
                "line_budget_exceeded", "digest_budget_exceeded")
                and not compaction.validate(items)):
            stats = {**stats, "forwarded_unfolded": True}
            stats.pop("blocked_reason", None)
            return upstream_body, stats
        # 目标 90 是软目标；硬限是 100。请求本身 <=limit 时，
        # “折不到 90”不应变成 422（图片/富工具输出会话会被永久拒绝）。
        if budget_before <= limit and stats.get("blocked_reason") in (
                "protected_turns_exceed_target", "native_validation_failed"):
            stats = {**stats, "forwarded_unfolded": True}
            stats.pop("blocked_reason", None)
            return upstream_body, stats
        return upstream_body, stats
    if stats.get("quota_unavailable") and budget_before <= limit:
        # A stepped fold is all-or-nothing. Inside the upstream hard limit,
        # preserve the caller payload byte-for-byte when a full safe step
        # cannot be formed; do not rebuild an equivalent body object below.
        stats["forwarded_unfolded"] = True
        return upstream_body, stats
    if budget_after > limit:
        # The folder must exhaust safe candidates before declaring protection.
        if budget_before <= limit:
            return upstream_body, {**stats, "after": budget_before, "folded": 0,
                                   "forwarded_unfolded": True}
        return upstream_body, {"before": budget_before, "after": budget_before, "folded": 0,
            "model_runs_before": runs_before, "model_runs_after": runs_before,
            "blocked_reason": "protected_turns_exceed_limit"}
    if budget_after > min(max_turns, limit):
        if budget_after <= limit:
            # 原始请求 >100 时，软目标 90 达不到但已压到硬限内：允许发送。
            out = dict(upstream_body)
            out["input"] = new_items
            return out, stats
        if budget_before <= limit:
            return upstream_body, {**stats, "after": budget_before, "folded": 0,
                                   "forwarded_unfolded": True}
        return upstream_body, {"before": budget_before, "after": budget_before, "folded": 0,
            "model_runs_before": runs_before, "model_runs_after": runs_before,
            "blocked_reason": "protected_turns_exceed_target"}
    if not stats.get("folded"):
        return upstream_body, stats
    if compaction.validate(new_items):
        if budget_before <= limit:
            return upstream_body, {**stats, "after": budget_before, "folded": 0,
                                   "forwarded_unfolded": True}
        return upstream_body, {"blocked_reason": "native_validation_failed"}
    out = dict(upstream_body)
    out["input"] = new_items
    return out, stats


def _send_guard(upstream_body: dict, stats: dict, *, hard_limit: int | None = None) -> dict:
    """Check the actual outgoing history independently of archival mode.

    A native compact control exempts only the soft fold target, never the
    complete weighted hard limit or known native dependency validation.
    Successful requests retain the same history and statistics objects.
    """
    if stats.get("blocked_reason"):
        return stats
    try:
        limit = int(hard_limit) if hard_limit is not None else compaction.GATEWAY_CALL_LIMIT
    except (TypeError, ValueError):
        limit = compaction.GATEWAY_CALL_LIMIT
    limit = max(1, min(limit, compaction.GATEWAY_CALL_LIMIT))
    if _count_model_turns(upstream_body) > limit:
        return {**stats, "blocked_reason": "request_turn_limit_exceeded"}
    items = upstream_body.get("input")
    if (not isinstance(items, list) or not items
            or any(not isinstance(item, dict) for item in items)
            or compaction.validate(items)):
        return {**stats, "blocked_reason": "native_validation_failed"}
    # Native item references must resolve to one real native object. Neither
    # a call_id, an archived JSON string, nor str(non-string-id) is a referent.
    native_ids, references = {}, []
    for item in items:
        typ = str(item.get("type") or "").strip().lower()
        value = item.get("id")
        if typ == "item_reference":
            references.append(value)
        elif isinstance(value, str) and value.strip():
            native_ids[value] = native_ids.get(value, 0) + 1
    if any(not isinstance(value, str) or not value.strip()
           or native_ids.get(value, 0) != 1 for value in references):
        return {**stats, "blocked_reason": "unresolved_item_reference"}
    return stats


def _compact_fold(body: dict, limit: int, *, hard_limit: int | None = None,
                  compact_mode: str = "fold", aggressive: bool = False) -> tuple[dict, dict]:
    """Prepare the actual native history, then guard it in every mode."""
    prepared = body
    if isinstance(body.get("input"), str):
        prepared = dict(body)
        prepared["input"] = [{"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": body["input"]}]}]
    target = limit if compact_mode in {"fold", "flatten_all"} else 0
    sent, stats = _fold_body(prepared, target, hard_limit=hard_limit,
                             compact_mode=compact_mode, aggressive=aggressive)
    return sent, _send_guard(sent, stats, hard_limit=hard_limit)


def _compaction_response_header(original: dict, sent: dict) -> dict[str, str]:
    """Retain the original PR receipt for explicit positive TURNS or MODE opt-in."""
    mode, _target = _compaction_policy()
    if compact_turns_limit() <= 0 and mode not in {"fold", "flatten_all"}:
        return {}
    return {COMPACTION_HEADER: "%d/%d" % (_count_model_turns(sent), _count_model_turns(original))}


async def _open_upstream_compaction(key: str, body: dict, turn_limit: int, *,
                                    compact_mode: str = "fold"):
    """Keep bounded same-account retries, with safety and progress before each send."""
    packed, stats = _compact_fold(body, turn_limit, compact_mode=compact_mode)
    if stats.get("blocked_reason"):
        raise CompactionBlocked(stats["blocked_reason"])
    send_limit = compaction.GATEWAY_CALL_LIMIT
    for attempt in range(MAX_TIGHTEN + 1):
        stats = _send_guard(packed, stats, hard_limit=send_limit)
        if stats.get("blocked_reason"):
            raise CompactionBlocked(stats["blocked_reason"])
        try:
            resp = await asyncio.to_thread(client.open_stream, "/v1/responses", packed, key)
            return resp, packed
        except client.UpstreamError as exc:
            reported = compaction.parse_upstream_reported_turns(exc.body) or 0
            if (compact_mode not in {"fold", "flatten_all"} or turn_limit <= 0
                    or exc.status != 400 or attempt >= MAX_TIGHTEN or reported <= 0):
                raise
            sent = _count_model_turns(packed)
            budget = max(1, min(turn_limit, reported, sent or reported) // 2)
            tighter, tighter_stats = _compact_fold(body, budget, hard_limit=budget,
                compact_mode=compact_mode, aggressive=True)
            if tighter_stats.get("blocked_reason") or _count_model_turns(tighter) >= sent:
                raise
            packed, stats, send_limit = tighter, tighter_stats, budget
    raise RuntimeError("unreachable")


async def _open_upstream(key: str, body: dict):
    """Single guarded history boundary; default off is lossless, not legacy packing.

    Explicit MODE/MODE_FILE or positive TURNS selects folding. Off/shadow keep
    valid history native and reject unsafe/over-budget history before any send.
    SSE and Chat conversion remain outside this history-only change.
    """
    if any(body.get(name) for name in ("previous_response_id", "conversation", "conversation_id")):
        raise CompactionBlocked("stateful_history_unsupported")
    mode, target = _compaction_policy()
    return await _open_upstream_compaction(key, body, target, compact_mode=mode)


# True requires a callable; False requires an exported value. Tests prove that
# this explicit contract covers every compaction reference in this module.
_COMPACTION_API_CONTRACT = {
    "GATEWAY_CALL_LIMIT": False,
    "count_model_turns": True,
    "count_model_runs": True,
    "count_tool_calls": True,
    "env_mode": True,
    "env_turns": True,
    "env_digest_chars": True,
    "env_block_calls": True,
    "env_step_turns": True,
    "env_tail_calls": True,
    "env_line_chars": True,
    "normalize_native_history": True,
    "is_compaction_request": True,
    "fold_settings": True,
    "fold_items": True,
    "fold_rich_items": True,
    "parse_upstream_reported_turns": True,
    "validate": True,
}


def validate_compaction_api() -> tuple[str, ...]:
    """Check required exports and turn semantics without reading source files."""
    invalid = sorted(name for name, must_call in _COMPACTION_API_CONTRACT.items()
                     if not hasattr(compaction, name)
                     or must_call and not callable(getattr(compaction, name)))
    if invalid:
        raise RuntimeError("xingchi compaction API missing/noncallable: " + ", ".join(invalid))
    probes = [({"role": "user"}, 1), ({"type": "agent_message"}, 1),
              ({"type": "function_call"}, 1), ({"type": "custom_tool_call"}, 1),
              ({"role": "developer"}, 0), ({"role": "assistant"}, 0),
              ({"type": "reasoning"}, 0), ({"type": "function_call_output"}, 0)]
    if any(compaction.count_model_turns([item], mode="turns") != expected for item, expected in probes):
        raise RuntimeError("xingchi compaction.count_model_turns turns contract is incomplete")
    return tuple(sorted(_COMPACTION_API_CONTRACT))


async def _forward(request, path: str, body: dict, *, mode: str) -> object:
    db = SessionLocal()
    tried: set[int] = set()
    last_error = None
    started = time.perf_counter()
    observation, observation_deferred = None, False

    def failed(status: int, code: str, message: str, *, typ: str = "api_error",
               param: str | None = None) -> JSONResponse:
        """先落观测再返回错误；错误响应体与不观测时完全一致。"""
        observe.safe(observation, "finish", "http_error", http_status=status, error_kind=code)
        return _err(status, code, message, typ=typ, param=param)

    try:
        if mode == "chat":
            try:
                prepared_chat = chat_to_responses(body)
            except _ChatConversionError as exc:
                return failed(422, "chat_conversion_unsupported", str(exc),
                              typ="invalid_request_error", param=exc.param)
        session_key = _session_key_of(request, body)
        # 观测是旁路：只记有界元数据，任何失败都在 observe.safe 里被吞掉。
        observation = observe.start(session_key, mode=mode, stream=bool(body.get("stream")))
        observe.safe(observation, "request", {
            "model": body.get("model"),
            "stream": bool(body.get("stream")),
            "tools": len(body.get("tools") or []),
            "body": observe.body_stats(body.get("input") if isinstance(body.get("input"), list)
                                       else body.get("messages") or []),
        })

        for _ in range(MAX_ATTEMPTS):
            acc = xaccounts.pick(db, exclude=tried, session_key=session_key)
            if acc is None:
                if last_error:
                    return failed(503, "no_account", f"星驰号池无可用账号：{last_error}")
                return failed(503, "no_account",
                              "星驰号池为空、全部在冷却、或并发槽已满（每号同时只接 "
                              f"{xaccounts.account_inflight_limit()} 个请求）")
            tried.add(acc.id)
            info = xaccounts.export_record(acc)
            key = info.get("key")
            if not key:
                continue
            # 占住这个号的并发槽：请求结束（含异常）才释放
            xaccounts.hold(acc.id)
            model = body.get("model") or "gpt-6.1-sol"
            upstream_body = dict(body)
            if mode == "chat":
                upstream_body = copy.deepcopy(prepared_chat)
                upstream_body["model"] = model
                # 强制上游走流式：chat 侧要按事件翻译，非 SSE 的整段 JSON 没法转。
                # 客户端要非流式时在下面聚合，不把这条约束外泄。
                upstream_body["stream"] = True
            request_body = upstream_body
            try:
                observe.safe(observation, "attempt")
                resp, upstream_body = await _open_upstream(key, upstream_body)
            except client.UpstreamError as exc:
                observe.safe(observation, "upstream_error", exc.status)
                last_error = f"{exc.status} {exc.body[:120]}"
                if exc.status in _SWITCH_STATUS:
                    xaccounts.cooldown(db, acc, 10, last_error)
                    xaccounts.release(acc.id)
                    continue
                xaccounts.release(acc.id)
                if exc.status == 400 and "client_not_allowed" in exc.body:
                    return failed(403, "client_not_allowed", "上游要求 Codex 客户端指纹")
                return failed(exc.status if exc.status >= 400 else 502,
                              "upstream_error", exc.body[:400] or "upstream error")
            except CompactionBlocked as exc:
                xaccounts.release(acc.id)
                return failed(422, "compaction_unsupported",
                              "无法安全折叠此请求（" + str(exc)
                              + "）；原始历史未发送、未裁剪，请先生成可核验的检查点。")
            except Exception as exc:  # noqa: BLE001
                observe.safe(observation, "transport_error", exc, stage="connect")
                last_error = str(exc)[:160]
                xaccounts.cooldown(db, acc, 3, last_error)
                xaccounts.release(acc.id)
                continue

            xaccounts.mark_used(db, acc)
            xaccounts.sticky_set(session_key, acc.id)
            fold_headers = _compaction_response_header(request_body, upstream_body)
            usage_sink: dict = {}
            if not body.get("stream"):
                try:
                    raw = await asyncio.to_thread(_drain, resp)
                    observe.safe(observation, "feed_response", raw)
                    out = _aggregate(raw, body, mode, model, usage_sink)
                    # 非流式也要回执「这次用的哪个号」，否则并发验证与排障都看不见
                    out.headers["X-Xingchi-Account"] = str(acc.id)
                    out.headers["X-Xingchi-Round"] = str(xaccounts.export_record(acc).get("round_used") or 0)
                    out.headers["X-Xingchi-Inflight"] = str(xaccounts.inflight_of(acc.id))
                    out.headers.update(fold_headers)
                    _bill(request, acc, model, usage_sink, started=started)
                    observe.safe(observation, "finish",
                                 "http_error" if out.status_code >= 400 else "eof",
                                 http_status=out.status_code)
                    return out
                except (OSError, TimeoutError) as exc:
                    # 只补一条观测，异常照原样抛出，槽位仍由下面的 finally 释放。
                    observe.safe(observation, "transport_error", exc, stage="drain")
                    raise
                finally:
                    xaccounts.release(acc.id)

            def _finish(_acc_id: int = acc.id, _acc=acc, _usage=usage_sink) -> None:
                # 流真正结束才记账 + 放槽：中途断开也要落一行，否则额度消耗看不见
                try:
                    _bill(request, _acc, model, _usage, started=started,
                          latency_ms=int((time.perf_counter() - started) * 1000))
                finally:
                    xaccounts.release(_acc_id)

            observation_deferred = True
            return StreamingResponse(
                _relay(resp, mode=mode, model=model, usage_sink=usage_sink,
                       on_close=_finish, observation=observation),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-store",
                         "X-Xingchi-Account": str(acc.id),
                         "X-Xingchi-Inflight": str(xaccounts.inflight_of(acc.id)),
                         **fold_headers})
    except asyncio.CancelledError:
        observe.safe(observation, "finish", "cancelled")
        raise
    except BaseException:
        observe.safe(observation, "finish", "error")
        raise
    finally:
        if not observation_deferred:
            observe.safe(observation, "finish", "eof")
        db.close()


async def dispatch(request, path: str):
    """平台网关入口：由 `admin/platform/dispatch.py` 在命中 PATHS 时调用。"""
    if path == "/v1/models":
        db = SessionLocal()
        try:
            acc = xaccounts.pick(db)
            if acc is None:
                return _err(503, "no_account", "星驰号池为空或全部在冷却中")
            info = xaccounts.export_record(acc)
            try:
                models = await asyncio.to_thread(client.list_models, info["key"])
            except client.UpstreamError as exc:
                return _err(exc.status, "upstream_error", exc.body[:300])
            return JSONResponse(content={"object": "list", "data": models})
        finally:
            db.close()

    if path == "/v1/balance":
        db = SessionLocal()
        try:
            rows = []
            for acc in xaccounts.list_accounts(db):
                rec = xaccounts.export_record(acc)
                rows.append({"account": rec["email"], "balance": rec.get("balance"),
                             "round_used": rec.get("round_used"), "status": rec.get("status")})
            return JSONResponse(content={"object": "balance", "accounts": rows})
        finally:
            db.close()

    body = await _body_of(request)
    if not body.get("input") and not body.get("messages"):
        return _err(400, "invalid_request", "empty input", typ="invalid_request_error")

    if path == "/v1/responses":
        return await _forward(request, path, body, mode="responses")
    if path == "/v1/chat/completions":
        return await _forward(request, path, body, mode="chat")
    return _err(404, "not_found", f"unsupported path {path}")


validate_compaction_api()
