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
2. **选号与换号**：已有健康 owner 优先；新会话按余额和动态软水位分配账号；命中限流/
   额度/鉴权类错误就把它短暂冷却，换下一个号重试，对客户端透明。
3. **指纹**：上游要 Codex CLI 的 UA + originator，见 `core/client.py`。
"""
from __future__ import annotations

import asyncio
import copy
import http.client
import inspect
import json
import logging
import os
import socket
import threading
import time
import urllib.error

import anyio

from fastapi.responses import JSONResponse, StreamingResponse

from admin.db import SessionLocal
from admin.platform import shared
from admin.platform.xingchi import compaction
from admin.platform.xingchi import observe
from admin.platform.xingchi.response_stream import (
    MAX_EVENT_BYTES as _SSE_MAX_EVENT_BYTES, RESPONSE_TERMINALS as _RESPONSE_TERMINALS,
    SSEDecoder as _SSEDecoder, SSEProtocolError as _SSEProtocolError,
    terminal_status as _terminal_status,
)
from admin.platform.xingchi.core import client
from admin.platform.xingchi.services import accounts as xaccounts

logger = logging.getLogger("admin.platform.xingchi.gateway")

PLATFORM = "xingchi"
MAX_ATTEMPTS = 3
_PREOPEN_503_DELAYS = (0.25, 0.75)
_MAX_ERROR_CODE_CHARS = 16_384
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


def _retryable_preopen_503(exc: client.UpstreamError) -> bool:
    """Only an explicit pre-response 503 without a known balance failure."""
    # Oversized/deep error bodies stay outside the automatic replay boundary.
    if exc.status != 503 or len(exc.body) > _MAX_ERROR_CODE_CHARS:
        return False
    try:
        payload = json.loads(exc.body)
    except (TypeError, ValueError):
        return True
    except RecursionError:
        return False
    if not isinstance(payload, dict):
        return True
    return not any(isinstance(value, dict) and value.get("code") == "INSUFFICIENT_BALANCE"
                   for value in (payload, payload.get("error")))


def _err(status: int, code: str, message: str, *, typ: str = "api_error",
         param: str | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": typ, "code": code,
                           **({"param": param} if param is not None else {})}},
    )


def _http_upstream_error(body: str) -> dict:
    """Project bounded HTTP JSON onto public scalar error fields only."""
    error = {"message": "upstream error", "type": "api_error", "code": "upstream_error"}
    if not isinstance(body, str) or len(body) > _MAX_ERROR_CODE_CHARS:
        return error

    def invalid_constant(value):
        raise ValueError("invalid JSON constant")

    try:
        payload = json.loads(body, parse_constant=invalid_constant)
        pending = [(payload, 0)]
        while pending:
            value, depth = pending.pop()
            if isinstance(value, (dict, list)):
                if depth >= 16:
                    return error
                pending.extend((item, depth + 1) for item in
                               (value.values() if isinstance(value, dict) else value))
    except (TypeError, ValueError, RecursionError):
        return error
    if not isinstance(payload, dict):
        return error
    raw = payload.get("error", payload)
    if not isinstance(raw, dict):
        return error
    for field in ("message", "type", "code", "param"):
        if field not in raw:
            continue
        value = raw[field]
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeError:
                continue
        elif not (field == "code" and type(value) is int or field == "param" and value is None):
            continue
        error[field] = value
    return error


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

    优先级：明确的 `X-Session-Id` / `X-Conversation-Id` / `session_id`，
    然后是稳定的 `prompt_cache_key`，最后才从请求体构造有界指纹。
    `Idempotency-Key` 通常每个请求变化，不作为会话 ID，以免覆盖稳定的会话标识。
    """
    import hashlib

    try:
        headers = getattr(request, "headers", {}) or {}
        for name in ("x-session-id", "x-conversation-id", "session_id"):
            v = (headers.get(name) or "").strip() if hasattr(headers, "get") else ""
            if v:
                return "sid:" + v[:200]
    except Exception:  # noqa: BLE001
        pass

    parts: list[str] = []
    # Responses 请求可使用已有稳定 prompt_cache_key；缺少显式会话标识时，
    # 再用有界 input 构造内部指纹。
    cache_key = body.get("prompt_cache_key")
    if isinstance(cache_key, str) and cache_key.strip():
        return "pck:" + cache_key.strip()[:200]
    instr = body.get("instructions")
    if isinstance(instr, str) and instr:
        parts.append(instr[:400])

    def bounded(value, depth=0):
        """Keep the fallback signature small before JSON encoding large inputs."""
        if isinstance(value, str):
            return value[:128]
        if isinstance(value, dict):
            if depth >= 3:
                return {"_type": "object"}
            rows = []
            for key, item in value.items():
                rows.append((key, item))
                if len(rows) >= 8:
                    break
            rows.sort(key=lambda pair: str(pair[0]))
            return {str(key)[:64]: bounded(item, depth + 1) for key, item in rows}
        if isinstance(value, (list, tuple)):
            if depth >= 3:
                return {"_type": "array", "length": len(value)}
            return [bounded(item, depth + 1) for item in value[:3]]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return {"_type": type(value).__name__}

    items = body.get("input")
    if isinstance(items, list):
        for it in items[:2]:
            parts.append(json.dumps(bounded(it), ensure_ascii=False, sort_keys=True)[:400])
    msgs = body.get("messages") or []
    for m in msgs[:2]:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, str):
            parts.append(c[:400])
        else:
            parts.append(json.dumps(bounded(c), ensure_ascii=False, sort_keys=True)[:400])
    if not parts:
        return ""
    return "h:" + hashlib.sha1("\u0000".join(parts).encode("utf-8")).hexdigest()[:16]


def _has_context(body: dict, *, mode: str = "responses") -> bool:
    """Recognize continuity from the original history, before any folding.

    A client session header or prompt-cache key alone is only an identity. A
    single user prompt with system/developer instructions is a fresh allocation.
    Stateful references retain the existing explicit unsupported-history guard.
    """
    if any(body.get(name) for name in ("previous_response_id", "conversation", "conversation_id")):
        return True
    items = body.get("messages") if mode == "chat" else body.get("input")
    if not isinstance(items, list):
        return not isinstance(items, (str, type(None)))
    def ordinary_part(part):
        if not isinstance(part, dict):
            return False
        fields = {
            "text": {"type", "text"},
            "input_text": {"type", "text"},
            "input_image": {"type", "image_url", "detail", "file_id"},
            "image_url": {"type", "image_url"},
            "input_file": {"type", "file_data", "file_url", "filename", "file_id"},
            "file": {"type", "file"},
        }
        kind = part.get("type")
        if not isinstance(kind, str) or kind not in fields or not set(part) <= fields[kind]:
            return False
        if kind in ("text", "input_text"):
            return isinstance(part.get("text"), str)
        if kind == "image_url":
            image = part.get("image_url")
            if isinstance(image, str):
                return bool(image)
            return (isinstance(image, dict) and set(image) <= {"url", "detail"}
                    and isinstance(image.get("url"), str) and bool(image["url"])
                    and ("detail" not in image or isinstance(image["detail"], str)))
        media = part.get("file") if kind == "file" else part
        allowed = {"file_data", "file_url", "filename", "file_id"}
        if not isinstance(media, dict) or (kind == "file" and not set(media) <= allowed):
            return False
        sources = ("image_url", "file_id") if kind == "input_image" else ("file_data", "file_url", "file_id")
        return (all(isinstance(value, str) for key, value in media.items() if key != "type")
                and sum(bool(media.get(key)) for key in sources) == 1)
    user_turns = 0
    for item in items:
        if not isinstance(item, dict):
            return True
        role = item.get("role")
        kind = item.get("type")
        if kind not in (None, "message"):
            if role is None and ordinary_part(item):
                continue
            return True
        if role not in ("system", "developer", "user") or not set(item) <= {"type", "role", "content"}:
            return True
        content = item.get("content")
        if not isinstance(content, str) and (not isinstance(content, list) or not all(ordinary_part(part) for part in content)):
            return True
        if role == "user":
            user_turns += 1
            if user_turns > 1:
                return True
    return False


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


def _upstream_error(raw=None, *, code="upstream_error", message="upstream failed") -> dict:
    raw = raw if isinstance(raw, dict) else {}
    error = {k: raw[k] for k in ("message", "type", "code", "param") if k in raw}
    error["message"] = error.get("message") or message
    error["type"] = error.get("type") or "api_error"
    error["code"] = error.get("code") or code
    return error


def _mark_response_error(state: dict, error: dict, *, status="error") -> None:
    if not state.get("terminal_received"):
        state["status"] = status
    state.setdefault("terminal_received", False)
    state["error"] = error
    state["error_kind"] = error["code"]


def _capture_response_event(event: dict, usage_sink, state: dict) -> None:
    """Certify one semantic terminal, shared by relay, aggregation and billing."""
    if state.get("terminal_received"):
        return
    try:
        status = _terminal_status(event)
    except _SSEProtocolError as exc:
        _mark_response_error(state, _upstream_error(code="upstream_protocol_error", message=str(exc)))
        return
    if status is None:
        return
    response = event.get("response") or {}
    if not isinstance(response, dict):
        response = {}
    if usage_sink is not None:
        usage_sink.update(_extract_usage(response))
    state.update(status=status, terminal_received=True, error_kind="",
                 response_has_error=bool(response.get("error")))
    if status in {"failed", "cancelled", "error"}:
        raw = response.get("error") if status != "error" else event.get("error")
        if not isinstance(raw, dict) and status == "error":
            raw = {k: event[k] for k in ("code", "message", "param") if k in event}
        _mark_response_error(state, _upstream_error(raw,
            code="upstream_cancelled" if status == "cancelled" else "upstream_error"))
    elif status == "incomplete":
        details = response.get("incomplete_details") or {}
        state["incomplete_reason"] = details.get("reason") if isinstance(details, dict) else None


def _chat_usage(usage: dict) -> dict:
    result = {k: usage.get(k, 0) for k in ("prompt_tokens", "completion_tokens", "total_tokens")}
    if "cached_tokens" in usage:
        result["prompt_tokens_details"] = {"cached_tokens": usage["cached_tokens"]}
    return result


class _ChatStreamShim:
    """把 Responses 事件翻译成 Chat；工具参数必须按显式身份关联。"""

    def __init__(self, model: str, *, want_reasoning: bool = True, response_state=None,
                 include_usage: bool = False):
        self.model = model
        self.want_reasoning = want_reasoning
        self.started = False
        self.tool_index = -1
        self.finish = None
        self.usage: dict = {}
        self.error = None
        self.done = False
        self.state = response_state if response_state is not None else {}
        self.include_usage = include_usage is True
        self._tool_ids: dict[tuple, int] = {}
        self._tools: list[dict] = []
        self._text_parts: list[str] = []
        self._content_length = 0
        self._content_has_astral = False
        self._refusal_parts: list[str] = []
        self._reasoning_summary_parts: list[str] = []
        self._reasoning_text_parts: list[str] = []
        self._text_slots: list[dict] = []
        self._text_ids: dict[tuple, int] = {}
        self._output_items: list[dict] = []
        self._output_ids: dict[tuple, int] = {}

    def _chunk(self, delta: dict, finish=None) -> dict:
        obj = {
            "id": "chatcmpl-xingchi", "object": "chat.completion.chunk",
            "created": int(time.time()), "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        if self.include_usage:
            obj["usage"] = None
        return obj

    def _ending(self) -> list[bytes]:
        out = []
        if self.include_usage and self.usage:
            obj = self._chunk({})
            obj.update(choices=[], usage=_chat_usage(self.usage))
            out.append(_sse(obj))
        return out + [b"data: [DONE]\n\n"]

    def fail(self, error: dict) -> list[bytes]:
        if self.done:
            return []
        self.done, self.error = True, error
        if error.get("code") == "upstream_protocol_error":
            # A syntactic completed event cannot certify an invalid tool call.
            self.state.update(status="error", terminal_received=False)
        _mark_response_error(self.state, error)
        return [_sse({"error": error})] + self._ending()

    def end(self) -> list[bytes]:
        return self.fail(_upstream_error(code="upstream_incomplete_stream",
                                        message="upstream stream ended without a terminal response"))

    @staticmethod
    def _identities(event, item=None) -> dict:
        pairs = [(k, event[k]) for k in ("item_id", "output_index", "call_id") if k in event]
        if item is not None:
            pairs += [("item_id", item["id"])] if "id" in item else []
            pairs += [("call_id", item["call_id"])] if "call_id" in item else []
        ids = {}
        for key, value in pairs:
            valid = (isinstance(value, int) and not isinstance(value, bool) and value >= 0
                     if key == "output_index" else isinstance(value, str) and bool(value.strip()))
            if not valid or (key in ids and ids[key] != value):
                raise _SSEProtocolError("invalid or conflicting function-call identity")
            ids[key] = value
        if not ids:
            raise _SSEProtocolError("function-call identity is missing")
        return ids

    def _tool(self, event, item=None):
        ids = self._identities(event, item)
        known = {self._tool_ids[(k, v)] for k, v in ids.items() if (k, v) in self._tool_ids}
        if len(known) > 1 or (item is None and (not known or any(
                (k, v) not in self._tool_ids for k, v in ids.items()))):
            raise _SSEProtocolError("unknown or conflicting function-call identity")
        new = not known
        if new:
            if len(self._tools) >= 4096:
                raise _SSEProtocolError("too many function calls in one response")
            index = len(self._tools)
            slot = {"ids": {}, "payload": "", "name": "", "kind": ""}
            self._tools.append(slot)
            self.tool_index = index
        else:
            index = next(iter(known))
            slot = self._tools[index]
        if any(k in slot["ids"] and slot["ids"][k] != v for k, v in ids.items()):
            raise _SSEProtocolError("conflicting function-call identity")
        slot["ids"].update(ids)
        for key, value in ids.items():
            self._tool_ids[(key, value)] = index
        return index, slot, new

    def _remember_output(self, event, item, *, final=False):
        if not isinstance(item.get("type"), str):
            raise _SSEProtocolError("upstream output item type must be a string")
        fields = {
            "message": {"role", "content"},
            "reasoning": {"summary", "content"},
            "function_call": {"call_id", "name", "arguments"},
            "custom_tool_call": {"call_id", "name", "input"},
        }.get(item["type"])
        metadata = set()
        if item["type"] == "reasoning":
            metadata.add("encrypted_content")
            if item.get("encrypted_content") not in (None, ""):
                raise _SSEProtocolError("encrypted reasoning cannot be represented as Chat text")
        if item["type"] in {"function_call", "custom_tool_call"}:
            metadata.update({"caller", "async", "namespace"})
            if (item.get("caller") not in (None, {"type": "direct"})
                    or item.get("async") is not None and item.get("async") is not False
                    or item.get("namespace") not in (None, "")):
                raise _SSEProtocolError("unsupported upstream tool execution metadata for Chat")
        if fields is None or set(item) - fields - metadata - {"type", "id", "status"}:
            raise _SSEProtocolError("unsupported upstream output item fields for Chat")
        ids = self._identities(event, item)
        known = {self._output_ids[(key, value)] for key, value in ids.items() if (key, value) in self._output_ids}
        if len(known) > 1:
            raise _SSEProtocolError("conflicting output item identity")
        if known:
            index = next(iter(known))
            slot = self._output_items[index]
            if slot["kind"] != item.get("type") or any(
                    key in slot["ids"] and slot["ids"][key] != value for key, value in ids.items()):
                raise _SSEProtocolError("conflicting output item kind or identity")
        else:
            if len(self._output_items) >= 4096:
                raise _SSEProtocolError("too many output items in one response")
            index = len(self._output_items)
            slot = {"ids": {}, "kind": item.get("type"), "status": None}
            self._output_items.append(slot)
        if "status" in item:
            status = item["status"]
            if not isinstance(status, str) or status not in {"in_progress", "completed", "incomplete", "failed", "cancelled"}:
                raise _SSEProtocolError("invalid output item status")
            slot["status"] = status
        elif final and slot["status"] == "in_progress":
            slot["status"] = None
        slot["ids"].update(ids)
        for key, value in ids.items():
            self._output_ids[(key, value)] = index

    @staticmethod
    def _validate_arguments(arguments):
        # Only Responses function_call -> Chat function arguments are JSON
        # objects. Native custom_tool_call input remains opaque and untouched.
        try:
            def invalid_constant(_value):
                raise ValueError("non-JSON number")
            value = json.loads(arguments, parse_constant=invalid_constant)
        except (ValueError, TypeError) as exc:
            raise _SSEProtocolError("completed function-call arguments are not valid JSON") from exc
        if not isinstance(value, dict):
            raise _SSEProtocolError("completed function-call arguments must be a JSON object")

    def _tool_payload(self, index, slot, value, out, *, final=False):
        if not isinstance(value, str):
            raise _SSEProtocolError("tool-call payload must be a string")
        if final:
            if not value.startswith(slot["payload"]):
                raise _SSEProtocolError("tool-call final payload conflicts with emitted payload")
            value = value[len(slot["payload"]):]
        if value:
            slot["payload"] += value
            field = "arguments" if slot["kind"] == "function" else "input"
            out.append(_sse(self._chunk({"tool_calls": [{
                "index": index, slot["kind"]: {field: value},
            }]})))

    def _tool_item(self, event, item, out, *, final=False):
        index, slot, new = self._tool(event, item)
        kind = {"function_call": "function", "custom_tool_call": "custom"}.get(item.get("type"))
        if kind is None or (slot["kind"] and slot["kind"] != kind):
            raise _SSEProtocolError("unsupported or conflicting tool-call kind")
        slot["kind"] = kind
        call_id = item.get("call_id")
        if not isinstance(call_id, str) or not call_id.strip():
            raise _SSEProtocolError("tool-call call_id is missing")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise _SSEProtocolError("tool-call name is missing")
        if slot["name"] and slot["name"] != name:
            raise _SSEProtocolError("tool-call name conflicts with emitted name")
        slot["name"] = name
        field = "arguments" if kind == "function" else "input"
        value = item.get(field)
        if not isinstance(value, str):
            raise _SSEProtocolError("tool-call payload must be a string")
        if new:
            out.append(_sse(self._chunk({"tool_calls": [{
                "index": index, "id": call_id,
                "type": kind, kind: {"name": name, field: ""},
            }]})))
        if final:
            self._tool_payload(index, slot, value, out, final=True)
        elif new:
            self._tool_payload(index, slot, value, out)
        elif value and value != slot["payload"]:
            raise _SSEProtocolError("duplicate tool-call item has conflicting payload")

    @staticmethod
    def _part_text(part, *, summary=False, reasoning=False):
        if not isinstance(part, dict):
            raise _SSEProtocolError("upstream content part must be an object")
        typ = part.get("type")
        if not isinstance(typ, str):
            raise _SSEProtocolError("upstream content part type must be a string")
        fields = ({"summary_text": "text"} if summary else {"reasoning_text": "text"}
                  if reasoning else {"output_text": "text", "refusal": "refusal"})
        field = fields.get(typ)
        if field is None:
            raise _SSEProtocolError("unsupported upstream content part for Chat")
        if set(part) - {"type", field, "annotations", "logprobs"}:
            raise _SSEProtocolError("unsupported upstream content part fields for Chat")
        _ChatStreamShim._text_metadata(part)
        if typ != "output_text" and any(part.get(k) for k in ("annotations", "logprobs")):
            raise _SSEProtocolError("unsupported metadata on upstream non-content text")
        value = part.get(field)
        if not isinstance(value, str):
            raise _SSEProtocolError("upstream text content must be a string")
        return value

    @staticmethod
    def _text_metadata(value):
        for key in ("annotations", "logprobs"):
            if key in value and value[key] is not None and not isinstance(value[key], list):
                raise _SSEProtocolError("upstream text metadata must be an array")

    @staticmethod
    def _annotation(value):
        fields = {"type", "start_index", "end_index", "title", "url"}
        if not isinstance(value, dict) or set(value) != fields or value["type"] != "url_citation":
            raise _SSEProtocolError("unsupported upstream annotation for Chat")
        start, end = value["start_index"], value["end_index"]
        if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in (start, end)) or end < start:
            raise _SSEProtocolError("invalid upstream citation offsets")
        if not all(isinstance(value[k], str) for k in ("title", "url")):
            raise _SSEProtocolError("invalid upstream citation text")
        return {"type": "url_citation", "url_citation": {k: value[k] for k in ("start_index", "end_index", "title", "url")}}

    @staticmethod
    def _logprob(value, *, top=False):
        fields = {"token", "logprob", "bytes"} | (set() if top else {"top_logprobs"})
        if not isinstance(value, dict) or set(value) - fields or not isinstance(value.get("token"), str):
            raise _SSEProtocolError("unsupported upstream token logprob for Chat")
        number = value.get("logprob")
        if not isinstance(number, (int, float)) or isinstance(number, bool) or not (-float("inf") < number < float("inf")):
            raise _SSEProtocolError("invalid upstream token logprob")
        raw = value.get("bytes")
        if raw is not None and (not isinstance(raw, list) or any(
                not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 255 for v in raw)):
            raise _SSEProtocolError("invalid upstream token bytes")
        result = dict(value)
        if not top:
            alternatives = value.get("top_logprobs", [])
            if not isinstance(alternatives, list):
                raise _SSEProtocolError("invalid upstream top logprobs")
            result["top_logprobs"] = [_ChatStreamShim._logprob(v, top=True) for v in alternatives]
        return result

    def _metadata(self, event, slot, out, *, final=False, annotation_index=None):
        self._text_metadata(event)
        for key, convert in (("annotations", self._annotation), ("logprobs", self._logprob)):
            if key not in event or event[key] is None:
                continue
            values = [convert(v) for v in event[key]]
            emitted = slot.setdefault(key, [])
            if key == "annotations" and annotation_index is not None:
                if not isinstance(annotation_index, int) or isinstance(annotation_index, bool) or annotation_index < 0:
                    raise _SSEProtocolError("invalid upstream annotation index")
                if annotation_index > len(emitted) or len(values) != 1:
                    raise _SSEProtocolError("unknown upstream annotation index")
                if annotation_index < len(emitted):
                    if emitted[annotation_index] != values[0]:
                        raise _SSEProtocolError("conflicting upstream annotation")
                    continue
            elif final or key == "annotations":
                if values[:len(emitted)] != emitted:
                    raise _SSEProtocolError("completed text metadata conflicts with emitted metadata")
                values = values[len(emitted):]
            if values:
                emitted.extend(values)
            if values and key == "logprobs":
                obj = self._chunk({})
                obj["choices"][0]["logprobs"] = {"content": values}
                out.append(_sse(obj))
        self._flush_annotations(slot, out, final=final)

    def _flush_annotations(self, slot, out, *, final=False):
        annotations = slot.get("annotations", [])
        if not annotations:
            return
        if slot.get("multiple_text_parts"):
            raise _SSEProtocolError("citation offsets across multiple text parts are ambiguous")
        if slot.get("content_contiguous") is False:
            raise _SSEProtocolError("upstream citation text is not contiguous in Chat content")
        # The official schemas say index "in the message" but do not fix
        # code-point versus UTF-16 units. Never guess a non-BMP prefix shift.
        if slot.get("base_units_ambiguous"):
            raise _SSEProtocolError("citation offset units after a non-BMP prefix are ambiguous")
        length = slot.get("final_text_limit", sum(2 if ord(c) > 0xffff else 1 for c in slot["payload"]))
        if final and any(a["url_citation"]["end_index"] > length for a in annotations):
            raise _SSEProtocolError("upstream citation exceeds its text part")
        if "content_base" not in slot:
            if final:
                raise _SSEProtocolError("upstream citation has no verified text position")
            return
        count = slot.get("annotation_count", 0)
        values = []
        for annotation in annotations[count:]:
            citation = annotation["url_citation"]
            if citation["end_index"] > length:
                break
            values.append({"type": "url_citation", "url_citation": {**citation,
                "start_index": citation["start_index"] + slot["content_base"],
                "end_index": citation["end_index"] + slot["content_base"]}})
        if values:
            slot["annotation_count"] = count + len(values)
            out.append(_sse(self._chunk({"annotations": values})))

    def _text_slot(self, event, channel):
        content_index = event.get("content_index", event.get("summary_index", 0))
        if not isinstance(content_index, int) or isinstance(content_index, bool) or content_index < 0:
            raise _SSEProtocolError("invalid text content identity")
        ids = {key: event[key] for key in ("item_id", "output_index") if key in event}
        for key, ident in ids.items():
            valid = (isinstance(ident, int) and not isinstance(ident, bool) and ident >= 0
                     if key == "output_index" else isinstance(ident, str) and bool(ident.strip()))
            if not valid:
                raise _SSEProtocolError("invalid text output identity")
        if ids:
            self._remember_output(ids, {"type": "reasoning" if channel.startswith("reasoning_") else "message"})
        aliases = [(channel, content_index, key, ident) for key, ident in ids.items()]
        fallback = (channel, content_index, "unidentified", 0)
        known = {self._text_ids[key] for key in aliases if key in self._text_ids}
        if not known and fallback in self._text_ids:
            candidate = self._text_ids[fallback]
            if not ids or not self._text_slots[candidate]["ids"]:
                known = {candidate}
        if len(known) > 1:
            raise _SSEProtocolError("conflicting text output identity")
        if known:
            index = next(iter(known))
            slot = self._text_slots[index]
        else:
            if len(self._text_slots) >= 4096:
                raise _SSEProtocolError("too many text parts in one response")
            index = len(self._text_slots)
            slot = {"ids": {}, "payload": ""}
            self._text_slots.append(slot)
        if any(key in slot["ids"] and slot["ids"][key] != ident for key, ident in ids.items()):
            raise _SSEProtocolError("conflicting text output identity")
        slot["ids"].update(ids)
        for key in aliases or [fallback]:
            self._text_ids[key] = index
        return slot

    def _text_value(self, event, value, out, field, *, final=False, summary=False):
        if not isinstance(value, str):
            raise _SSEProtocolError("upstream text must be a string")
        if field == "reasoning_content" and not self.want_reasoning:
            return
        channel = ("reasoning_summary" if summary else "reasoning_text") if field == "reasoning_content" else field
        slot = self._text_slot(event, channel)
        if event.get("_multiple_text_parts"):
            slot["multiple_text_parts"] = True
        if field != "content" and any(event.get(k) for k in ("annotations", "logprobs")):
            raise _SSEProtocolError("unsupported metadata on upstream non-content text")
        if final:
            if not value.startswith(slot["payload"]):
                raise _SSEProtocolError("completed text conflicts with emitted text")
            value = value[len(slot["payload"]):]
        if value:
            if field == "content":
                slot.setdefault("content_base", self._content_length)
                slot.setdefault("base_units_ambiguous", self._content_has_astral)
                if slot["content_base"] + len(slot["payload"]) != self._content_length:
                    slot["content_contiguous"] = False
                self._content_length += len(value)
                self._content_has_astral |= any(ord(c) > 0xffff for c in value)
            slot["payload"] += value
            parts = (self._text_parts if field == "content" else self._refusal_parts if field == "refusal"
                     else self._reasoning_summary_parts if summary else self._reasoning_text_parts)
            parts.append(value)
            out.append(_sse(self._chunk({field: value})))
        if field == "content":
            if event.get("content_index", 0) != 0 and (event.get("annotations") or slot.get("annotations")):
                raise _SSEProtocolError("citation offsets across multiple text parts are ambiguous")
            if final:
                slot.setdefault("content_base", self._content_length - len(slot["payload"]))
                slot.setdefault("base_units_ambiguous", self._content_has_astral and not slot["payload"])
            self._metadata(event, slot, out, final=final)

    def _message_item(self, event, item, out):
        if item.get("role") != "assistant" or not isinstance(item.get("content"), list):
            raise _SSEProtocolError("upstream message must contain assistant content parts")
        for index, part in enumerate(item["content"]):
            value = self._part_text(part)
            identity = {**event, "content_index": index, "_multiple_text_parts": len(item["content"]) > 1}
            if "id" in item:
                identity["item_id"] = item["id"]
            self._text_value({**identity, **{k: part[k] for k in ("annotations", "logprobs") if k in part}},
                             value, out, "refusal" if part["type"] == "refusal" else "content", final=True)

    def _reasoning_item(self, event, item, out):
        for key in ("summary", "content"):
            parts = item.get(key, [])
            if not isinstance(parts, list):
                raise _SSEProtocolError("unsupported upstream reasoning content for Chat")
            for index, part in enumerate(parts):
                summary = key == "summary"
                identity = {**event, "summary_index" if summary else "content_index": index}
                if "id" in item:
                    identity["item_id"] = item["id"]
                self._text_value(identity, self._part_text(part, summary=summary, reasoning=not summary),
                                 out, "reasoning_content", final=True, summary=summary)

    def _reconcile_text(self, values, emitted, out, field):
        text, prefix = "".join(values), "".join(emitted)
        if not text.startswith(prefix):
            raise _SSEProtocolError("terminal output text conflicts with emitted text")
        suffix = text[len(prefix):]
        if suffix:
            emitted.append(suffix)
            if field == "content":
                self._content_length += len(suffix)
                self._content_has_astral |= any(ord(c) > 0xffff for c in suffix)
            out.append(_sse(self._chunk({field: suffix})))

    def _terminal_output(self, response, out):
        output = response.get("output")
        if output is None:
            return
        if not isinstance(output, list):
            raise _SSEProtocolError("terminal output must be an array")
        def checked_slot(item, output_index, part_index, value, channel):
            identity = {"output_index": output_index,
                        "summary_index" if channel == "reasoning_summary" else "content_index": part_index}
            if "id" in item:
                identity["item_id"] = item["id"]
            slot = self._text_slot(identity, channel)
            if not value.startswith(slot["payload"]):
                raise _SSEProtocolError("terminal text conflicts with emitted text in the same part")
            return slot

        final_text, refusal, summary, reasoning = [], [], [], []
        has_text = has_refusal = has_summary = has_reasoning = False
        content_offset = 0
        prefix_has_astral = False
        for output_index, item in enumerate(output):
            if not isinstance(item, dict):
                raise _SSEProtocolError("upstream output item must be an object")
            self._remember_output({"output_index": output_index}, item, final=True)
            typ = item.get("type")
            if typ in {"function_call", "custom_tool_call"}:
                self._tool_item({"output_index": output_index}, item, out, final=True)
            elif typ == "message":
                if item.get("role") != "assistant" or not isinstance(item.get("content"), list):
                    raise _SSEProtocolError("upstream message must contain assistant content parts")
                for content_index, part in enumerate(item["content"]):
                    value = self._part_text(part)
                    slot = checked_slot(item, output_index, content_index, value,
                                        "refusal" if part["type"] == "refusal" else "content")
                    if part["type"] == "refusal":
                        has_refusal = True
                        refusal.append(value)
                    else:
                        has_text = True
                        final_text.append(value)
                        slot["multiple_text_parts"] = len(item["content"]) > 1
                        if slot["multiple_text_parts"] and (part.get("annotations") or slot.get("annotations")):
                            raise _SSEProtocolError("citation offsets across multiple text parts are ambiguous")
                        if "content_base" in slot and slot["content_base"] != content_offset:
                            raise _SSEProtocolError("terminal text position conflicts with emitted text")
                        slot.update(content_base=content_offset, base_units_ambiguous=prefix_has_astral,
                                    final_text_limit=sum(2 if ord(c) > 0xffff else 1 for c in value))
                        self._metadata(part, slot, out, final=True)
                        content_offset += len(value)
                        prefix_has_astral |= any(ord(c) > 0xffff for c in value)
            elif typ == "reasoning":
                parts = item.get("summary", [])
                content = item.get("content", [])
                if not isinstance(parts, list) or not isinstance(content, list):
                    raise _SSEProtocolError("unsupported upstream reasoning content for Chat")
                for index, part in enumerate(parts):
                    has_summary = True
                    value = self._part_text(part, summary=True)
                    checked_slot(item, output_index, index, value, "reasoning_summary")
                    summary.append(value)
                for index, part in enumerate(content):
                    has_reasoning = True
                    value = self._part_text(part, reasoning=True)
                    checked_slot(item, output_index, index, value, "reasoning_text")
                    reasoning.append(value)
            else:
                raise _SSEProtocolError("unsupported upstream output item for Chat")
        if has_text:
            self._reconcile_text(final_text, self._text_parts, out, "content")
        if has_refusal:
            self._reconcile_text(refusal, self._refusal_parts, out, "refusal")
        if has_summary and self.want_reasoning:
            self._reconcile_text(summary, self._reasoning_summary_parts, out, "reasoning_content")
        if has_reasoning and self.want_reasoning:
            self._reconcile_text(reasoning, self._reasoning_text_parts, out, "reasoning_content")

    def feed(self, event: dict) -> list[bytes]:
        if self.done:
            return []
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            return self.fail(_upstream_error(code="upstream_protocol_error",
                message="upstream event must have a string type"))
        out: list[bytes] = []
        etype = event.get("type") or ""
        if not self.started:
            self.started = True
            out.append(_sse(self._chunk({"role": "assistant"})))
        if not self.state.get("terminal_received"):
            _capture_response_event(event, None, self.state)
        if etype in _RESPONSE_TERMINALS | {"error"} and self.state.get("terminal_received"):
            # drain may already have certified this same terminal and sink.
            # Derive local wire usage without recertifying or accounting again.
            self.usage.update(_extract_usage(event.get("response")))
        if self.state.get("error_kind"):
            return out + self.fail(self.state["error"])
        try:
            self._text_metadata(event)
            if etype in ("response.output_text.delta", "response.refusal.delta"):
                self._text_value(event, event.get("delta"), out,
                                 "refusal" if etype == "response.refusal.delta" else "content")
            elif etype in {"response.reasoning_summary_text.delta", "response.reasoning_text.delta"}:
                self._text_value(event, event.get("delta"), out, "reasoning_content",
                                 summary=etype.startswith("response.reasoning_summary"))
            elif etype in {"response.output_item.added", "response.output_item.done"}:
                item = event.get("item")
                if not isinstance(item, dict):
                    raise _SSEProtocolError("upstream output item must be an object")
                self._remember_output(event, item, final=etype.endswith(".done"))
                if item.get("type") in {"function_call", "custom_tool_call"}:
                    self._tool_item(event, item, out, final=etype.endswith(".done"))
                elif item.get("type") == "message":
                    self._message_item(event, item, out)
                elif item.get("type") == "reasoning":
                    self._reasoning_item(event, item, out)
                elif item.get("type") not in {"message", "reasoning"}:
                    raise _SSEProtocolError("unsupported upstream output item for Chat")
            elif etype in {"response.function_call_arguments.delta", "response.function_call_arguments.done",
                           "response.custom_tool_call_input.delta", "response.custom_tool_call_input.done"}:
                index, slot, _ = self._tool(event)
                kind = "custom" if etype.startswith("response.custom_tool_call_input.") else "function"
                if slot["kind"] != kind:
                    raise _SSEProtocolError("tool-call payload event conflicts with tool kind")
                field = "input" if kind == "custom" else "arguments"
                value = event.get("delta" if etype.endswith(".delta") else field)
                self._tool_payload(index, slot, value, out, final=etype.endswith(".done"))
            elif etype in _RESPONSE_TERMINALS | {"error"}:
                if self.state.get("error"):
                    return out + self.fail(self.state["error"])
                self._terminal_output(event.get("response") or {}, out)
                for slot in self._text_slots:
                    self._flush_annotations(slot, out, final=True)
                if self.state["status"] == "incomplete":
                    reason = self.state["incomplete_reason"]
                    if not isinstance(reason, str):
                        raise _SSEProtocolError("upstream incomplete reason must be a string")
                    self.finish = {"max_output_tokens": "length", "max_messages": "length",
                                   "content_filter": "content_filter"}.get(reason)
                    if self.finish is None:
                        return out + self.fail(_upstream_error(code="upstream_incomplete_response",
                            message="upstream incomplete reason cannot be represented as a Chat finish reason"))
                else:
                    if any(item["status"] not in {None, "completed"} for item in self._output_items):
                        raise _SSEProtocolError("completed response contains an unfinished output item")
                    for slot in self._tools:
                        if slot["kind"] == "function":
                            self._validate_arguments(slot["payload"])
                    self.finish = "tool_calls" if self.tool_index >= 0 else "stop"
                self.done = True
                out.append(_sse(self._chunk({}, self.finish)))
                out.extend(self._ending())
            elif etype in {"response.content_part.added", "response.content_part.done"}:
                part = event.get("part")
                value = self._part_text(part)
                self._text_value({**event, **{k: part[k] for k in ("annotations", "logprobs") if k in part}},
                                 value, out, "refusal" if part["type"] == "refusal" else "content", final=True)
            elif etype == "response.output_text.annotation.added":
                if "annotation_index" not in event:
                    raise _SSEProtocolError("upstream annotation index is missing")
                if event.get("content_index", 0) != 0:
                    raise _SSEProtocolError("citation offsets across multiple text parts are ambiguous")
                self._metadata({"annotations": [event.get("annotation")]},
                               self._text_slot(event, "content"), out, annotation_index=event["annotation_index"])
            elif etype in {"response.reasoning_summary_part.added", "response.reasoning_summary_part.done"}:
                self._text_value(event, self._part_text(event.get("part"), summary=True), out,
                                 "reasoning_content", final=True, summary=True)
            elif etype in {"response.output_text.done", "response.refusal.done",
                           "response.reasoning_summary_text.done", "response.reasoning_text.done"}:
                field = "refusal" if etype == "response.refusal.done" else "text"
                target = ("refusal" if etype == "response.refusal.done" else "reasoning_content"
                          if etype.startswith("response.reasoning") else "content")
                self._text_value(event, event.get(field), out, target, final=True,
                                 summary=etype.startswith("response.reasoning_summary"))
            elif etype not in {"response.created", "response.in_progress", "response.queued"}:
                raise _SSEProtocolError("unsupported upstream event for Chat")
        except _SSEProtocolError as exc:
            out.extend(self.fail(_upstream_error(code="upstream_protocol_error", message=str(exc))))
        return out


def _read_upstream_chunk(resp) -> bytes:
    # read1 returns available bytes without waiting for LF or a full buffer.
    read1 = getattr(resp, "read1", None)
    if callable(read1):
        return read1(64 * 1024)
    readline = getattr(resp, "readline", None)
    return readline() if callable(readline) else resp.read(64 * 1024)


def _drain(resp, *, response_state=None, usage_sink=None, observation=None, close_source=True) -> bytes:
    """Read JSON/SSE off-loop, retaining partial bytes and stopping at a terminal."""
    state = response_state if response_state is not None else {}
    raw, decoder, is_sse = bytearray(), _SSEDecoder(max_event_bytes=_SSE_MAX_EVENT_BYTES), None
    try:
        while True:
            fault = None
            try:
                chunk = _read_upstream_chunk(resp)
            except (OSError, TimeoutError, urllib.error.URLError, http.client.HTTPException) as exc:
                fault = exc
                observe.safe(observation, "transport_error", exc, stage="drain")
                partial = getattr(exc, "partial", b"")
                chunk = bytes(partial) if isinstance(partial, (bytes, bytearray)) else b""
            raw.extend(chunk)
            final = fault is not None or not chunk
            if is_sse is None:
                start = raw.lstrip()
                if not start and not final:
                    continue
                is_sse = not start.startswith(b"{")
                chunk = bytes(raw)
            try:
                if is_sse:
                    for event, end_offset in decoder.feed_with_offsets(chunk, final=final):
                        _capture_response_event(event, usage_sink, state)
                        if state.get("error_kind") == "upstream_protocol_error":
                            del raw[end_offset:]
                            return bytes(raw)
                        if state.get("terminal_received"):
                            del raw[end_offset:]
                            return bytes(raw)
                elif final:
                    obj = json.loads(bytes(raw).decode("utf-8"))
                    if not isinstance(obj, dict):
                        raise _SSEProtocolError("upstream response must be an object")
                    status = obj.get("status")
                    if isinstance(status, str) and status in {"completed", "incomplete", "failed", "cancelled"}:
                        _capture_response_event({"type": "response." + obj["status"], "response": obj}, usage_sink, state)
                    elif isinstance(obj.get("error"), dict):
                        _capture_response_event({"type": "error", "error": obj["error"]}, usage_sink, state)
                    if state.get("terminal_received"):
                        return bytes(raw)
            except (ValueError, UnicodeError) as exc:
                message = str(exc) if isinstance(exc, _SSEProtocolError) else "upstream contains invalid JSON/UTF-8"
                _mark_response_error(state, _upstream_error(code="upstream_protocol_error", message=message))
                if is_sse:
                    del raw[decoder.consumed_bytes:]
                return bytes(raw)
            if final:
                if not state.get("terminal_received") and not state.get("error_kind"):
                    code = "upstream_transport_error" if fault is not None else "upstream_incomplete_stream"
                    _mark_response_error(state, _upstream_error(code=code,
                        message="upstream transport failed while reading the response" if fault is not None
                        else "upstream stream ended without a terminal response"))
                return bytes(raw)
    finally:
        if close_source:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass


def _aggregate(raw: bytes, body: dict, mode: str, model: str,
               usage_sink: dict | None = None, response_state: dict | None = None) -> JSONResponse:
    """Aggregate only a certified response; HTTP200 and EOF cannot invent success."""
    state = response_state if response_state is not None else {}

    def failed(error):
        _mark_response_error(state, error)
        return JSONResponse(status_code=502, content={"error": error})

    if state.get("error_kind") and not state.get("terminal_received"):
        return failed(state["error"])
    if raw.lstrip().startswith(b"{"):
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            return failed(_upstream_error(code="upstream_protocol_error", message="upstream contains invalid JSON/UTF-8"))
        if mode == "responses" and isinstance(obj, dict):
            status = obj.get("status")
            if isinstance(status, str) and status in {"completed", "incomplete", "failed", "cancelled"}:
                _capture_response_event({"type": "response." + status, "response": obj}, usage_sink, state)
                if state.get("error_kind") != "upstream_protocol_error":
                    return JSONResponse(content=obj)
                return failed(state["error"])
        if isinstance(obj, dict) and isinstance(obj.get("error"), dict):
            _capture_response_event({"type": "error", "error": obj["error"]}, usage_sink, state)
            return failed(state["error"])
        return failed(_upstream_error(code="upstream_incomplete_stream",
            message="upstream stream ended without a terminal response"))
    if mode == "responses":
        try:
            for event in _SSEDecoder(max_event_bytes=_SSE_MAX_EVENT_BYTES).feed(raw, final=True):
                _capture_response_event(event, usage_sink, state)
                if state.get("error_kind") == "upstream_protocol_error":
                    return failed(state["error"])
                if event.get("type") in _RESPONSE_TERMINALS:
                    # Keep original native fields and explicit semantic status,
                    # including a native failed or incomplete response object.
                    return JSONResponse(content=event["response"])
                if event.get("type") == "error":
                    return failed(state["error"])
        except _SSEProtocolError as exc:
            return failed(_upstream_error(code="upstream_protocol_error", message=str(exc)))
        return failed(_upstream_error(code="upstream_incomplete_stream",
            message="upstream stream ended without a terminal response"))

    # Chat aggregates the same lossless supported deltas as the streaming path.

    shim = _ChatStreamShim(model, response_state=state)
    content_parts: list[str] = []
    refusal_parts: list[str] = []
    reasoning_parts: list[str] = []
    annotations: list[dict] = []
    logprobs: list[dict] = []
    tool_by_index: dict[int, dict] = {}

    def translated():
        try:
            for event in _SSEDecoder(max_event_bytes=_SSE_MAX_EVENT_BYTES).feed(raw, final=True):
                yield from shim.feed(event)
                if shim.done:
                    break
        except _SSEProtocolError as exc:
            yield from shim.fail(_upstream_error(code="upstream_protocol_error", message=str(exc)))
        yield from shim.end()

    for chunk in translated():
        try:
            obj = json.loads(chunk.decode("utf-8")[5:].strip())
        except (ValueError, UnicodeError):
            continue
        for ch in obj.get("choices") or []:
            d = ch.get("delta") or {}
            annotations.extend(d.get("annotations") or [])
            logprobs.extend((ch.get("logprobs") or {}).get("content") or [])
            if d.get("content"):
                content_parts.append(d["content"])
            if d.get("refusal"):
                refusal_parts.append(d["refusal"])
            if d.get("reasoning_content"):
                reasoning_parts.append(d["reasoning_content"])
            for tc in d.get("tool_calls") or []:
                idx = tc.get("index", 0)
                slot = tool_by_index.get(idx)
                if slot is None:
                    kind = tc["type"]
                    field = "arguments" if kind == "function" else "input"
                    slot = {"id": tc["id"], "type": kind, kind: {"name": "", field: ""}}
                    tool_by_index[idx] = slot
                kind = slot["type"]
                field = "arguments" if kind == "function" else "input"
                details = tc.get(kind) or {}
                if details.get("name"):
                    slot[kind]["name"] = details["name"]
                if details.get(field):
                    slot[kind][field] += details[field]
    if usage_sink is not None and shim.usage and usage_sink != shim.usage:
        usage_sink.update(shim.usage)
    if shim.error is not None:
        return JSONResponse(status_code=502, content={"error": shim.error})
    msg = {"role": "assistant", "content": "".join(content_parts)}
    if refusal_parts:
        msg["refusal"] = "".join(refusal_parts)
    if reasoning_parts:
        msg["reasoning_content"] = "".join(reasoning_parts)
    if annotations:
        msg["annotations"] = annotations
    if tool_by_index:
        msg["tool_calls"] = [tool_by_index[k] for k in sorted(tool_by_index)]
    return JSONResponse(content={
        "id": "chatcmpl-xingchi",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": msg, "finish_reason": shim.finish,
                     **({"logprobs": {"content": logprobs}} if logprobs else {})}],
        **({"usage": _chat_usage(shim.usage)} if shim.usage else {}),
    })


async def _relay(resp, *, mode: str, model: str, on_close=None, usage_sink=None, observation=None, response_state=None, close_source=None, chat_include_usage=False):
    """Relay native bytes; parse/observe off-loop and release before slow cleanup."""
    from http.client import HTTPException
    state = response_state if response_state is not None else {}
    shim = _ChatStreamShim(model, response_state=state, include_usage=chat_include_usage) if mode == 'chat' else None
    decoder = _SSEDecoder(max_event_bytes=_SSE_MAX_EVENT_BYTES)
    accepted_wire_end = 0
    observation_buffer = bytearray()
    reason = 'eof'

    def accept(event):
        if shim is not None:
            return shim.feed(event)
        _capture_response_event(event, usage_sink, state)
        if state.get('error_kind') == 'upstream_protocol_error':
            raise _SSEProtocolError(state['error']['message'])
        return ()

    def decode(raw=b'', *, final=False):
        nonlocal decoder, accepted_wire_end
        chunks = []
        terminal_offset = None
        if decoder is not None:
            offset_base = decoder.received_bytes
            rejected_event_start = None
            try:
                for event, end_offset in decoder.feed_with_offsets(raw, final=final):
                    rejected_event_start = accepted_wire_end
                    chunks.extend(accept(event))
                    if state.get('error_kind') == 'upstream_protocol_error' and (not state.get('terminal_received')):
                        terminal_offset = max(0, rejected_event_start - offset_base)
                        break
                    accepted_wire_end = end_offset
                    rejected_event_start = None
                    if state.get('terminal_received') or (shim is not None and shim.done):
                        terminal_offset = end_offset - offset_base
                        break
            except _SSEProtocolError as exc:
                error = _upstream_error(code='upstream_protocol_error', message=str(exc))
                if shim is not None:
                    chunks.extend(shim.fail(error))
                elif not state.get('terminal_received'):
                    _mark_response_error(state, error)
                terminal_offset = max(0, (rejected_event_start if rejected_event_start is not None else decoder.consumed_bytes) - offset_base)
                decoder = None
        return (chunks, terminal_offset)

    def observe_bytes(raw, *, final=False):
        """Feed complete SSE lines while accepting LF, CRLF, and bare CR."""
        if observation is None:
            return
        observation_buffer.extend(raw)
        while observation_buffer:
            lf = observation_buffer.find(b'\n')
            cr = observation_buffer.find(b'\r')
            ends = [i for i in (lf, cr) if i >= 0]
            if not ends:
                break
            end = min(ends)
            if observation_buffer[end] == 13 and end + 1 == len(observation_buffer) and (not final):
                break
            width = 2 if observation_buffer[end:end + 2] == b'\r\n' else 1
            line = bytes(observation_buffer[:end + width])
            del observation_buffer[:end + width]
            observe.safe(observation, 'feed_line', line)
        if final and observation_buffer:
            observe.safe(observation, 'feed_line', bytes(observation_buffer))
            observation_buffer.clear()

    def read_decode():
        read1 = getattr(resp, 'read1', None)
        if callable(read1):
            raw = read1(64 * 1024)
        else:
            readline = getattr(resp, 'readline', None)
            raw = readline() if callable(readline) else resp.read(64 * 1024)
        if not raw:
            return (b'', [], False)
        chunks, terminal_offset = decode(raw)
        terminal_seen = terminal_offset is not None
        if terminal_seen:
            raw = raw[:max(0, min(len(raw), terminal_offset))]
        observe_bytes(raw, final=bool(terminal_seen))
        return (raw, chunks, bool(terminal_seen))
    def finish_abandoned_read(_result):
        if on_close is not None:
            return _await_cleanup(on_close())
    try:
        terminal_seen = False
        while True:
            line, chunks, terminal_seen = await _thread_result(read_decode, on_abandoned=finish_abandoned_read)
            if not line and (not chunks) and (not terminal_seen):
                break
            for chunk in chunks:
                yield chunk
            if shim is None and line:
                yield line
            if terminal_seen:
                if shim is not None and shim.error is not None:
                    reason = 'error'
                break
        if not terminal_seen:
            final_chunks, _ = await _thread_result(decode, final=True)
            observe_bytes(b'', final=True)
            for chunk in final_chunks:
                yield chunk
            if shim is None and state.get('terminal_received'):
                # The final data object may be complete without a blank line.
                yield b'\n\n'
        if shim is not None:
            if not state.get('terminal_received'):
                for chunk in await _thread_result(shim.end):
                    yield chunk
        elif not state.get('terminal_received'):
            error = state.get('error')
            if not isinstance(error, dict):
                error = _upstream_error(code='upstream_incomplete_stream', message='upstream stream ended without a terminal response')
            _mark_response_error(state, error, status='eof')
            yield (b'\n\n' + _sse({'type': 'response.failed', 'response': {'status': 'failed', 'error': error}}))
    except (asyncio.CancelledError, GeneratorExit):
        reason = 'cancelled'
        raise
    except (OSError, TimeoutError, urllib.error.URLError, HTTPException) as exc:
        reason = 'error'
        observe.safe(observation, 'transport_error', exc, stage='read')
        partial = getattr(exc, 'partial', b'')
        partial = bytes(partial) if isinstance(partial, (bytes, bytearray)) else b''
        final_chunks, terminal_offset = await _thread_result(decode, partial, final=True)
        if terminal_offset is not None:
            partial = partial[:max(0, min(len(partial), terminal_offset))]
        observe_bytes(partial, final=True)
        for chunk in final_chunks:
            yield chunk
        if shim is None and partial:
            yield partial
        if state.get('terminal_received'):
            reason = 'eof'
            if shim is None:
                yield b'\n\n'
        else:
            error = state.get('error')
            if not isinstance(error, dict):
                error = _upstream_error(code='upstream_transport_error', message='upstream transport failed while reading the response')
            _mark_response_error(state, error)
            if shim is not None:
                for chunk in shim.fail(error):
                    yield chunk
            else:
                yield (b'\n\n' + _sse({'type': 'response.failed', 'response': {'status': 'failed', 'error': error}}))
    except BaseException:
        reason = 'error'
        if not state.get('terminal_received'):
            _mark_response_error(state, _upstream_error(code='gateway_internal_error', message='gateway stream processing failed'))
        raise
    finally:
        if shim is not None and usage_sink is not None and getattr(shim, 'usage', None):
            usage_sink.update(shim.usage)
        if not state.get('status'):
            if reason == 'cancelled':
                state.update(status='client_closed', error_kind='', client_closed=True)
            else:
                code = {'error': 'upstream_transport_error'}.get(reason, 'upstream_incomplete_stream')
                _mark_response_error(state, _upstream_error(code=code, message='upstream stream ended without a terminal response'), status=reason)
        cleanup = None
        if on_close is not None:
            try:
                cleanup = on_close()
            except BaseException:
                pass
        observe.safe(observation, 'finish', 'client_closed' if state.get('client_closed') else reason, http_status=200, error_kind=state.get('error_kind', ''))
        try:
            await _await_cleanup(cleanup)
        finally:
            if close_source is not None:
                await close_source()
            else:
                await _close_source(resp)


# ---------------------------------------------------------------------------
# Lossless history defaults to fold; all modes have final-send guards.
# ---------------------------------------------------------------------------
COMPACT_TURNS_ENV = "XINGCHI_COMPACT_TURNS"
COMPACTION_HEADER = "X-Xingchi-Compaction"


class CompactionBlocked(RuntimeError):
    """Cannot safely send this history; nothing is truncated or sent upstream."""


def compact_turns_limit() -> int:
    """Legacy positive target; explicit nonpositive/invalid values disable by default."""
    raw = (os.environ.get(COMPACT_TURNS_ENV) or "").strip()
    try:
        value = int(raw) if raw else 0
    except (TypeError, ValueError):
        logger.warning("%s is not an integer; optional folding remains off", COMPACT_TURNS_ENV)
        value = 0
    return min(value, compaction.GATEWAY_CALL_LIMIT) if value > 0 else 0


def _compaction_policy() -> tuple[str, int]:
    """Explicit MODE/file wins; absent/blank legacy TURNS defaults to fold.

    Explicit nonpositive/invalid legacy TURNS retains the disabled fallback.
    Disabled means no budget folding, never legacy history.pack. Structural
    normalization and the native/reference/hard-budget send guard remain active.
    """
    raw = (os.environ.get(COMPACT_TURNS_ENV) or "").strip()
    default = "fold" if not raw or compact_turns_limit() > 0 else "off"
    mode = compaction.env_mode(default=default)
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
    """Retain the turn-count receipt for default or explicitly enabled folding."""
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
            resp = await _thread_result(client.open_stream, "/v1/responses", packed, key,
                                        on_abandoned=_close_source)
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
    """Single guarded history boundary; default fold preserves complete history.

    Explicit MODE/MODE_FILE and legacy TURNS retain precedence. Off/shadow keep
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


_ACCOUNT_PICK_LOCK = threading.Lock()
_CLEANUP_TASKS: set = set()


def _retain_cleanup(task):
    _CLEANUP_TASKS.add(task)
    def done(future):
        _CLEANUP_TASKS.discard(future)
        try:
            future.result()
        except BaseException:
            pass
    task.add_done_callback(done)
    return task

async def _thread_result(fn, *args, on_abandoned=None, **kwargs):
    """Own late thread results so cancellation cannot orphan a lease or HTTP source."""
    task = _retain_cleanup(asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs)))
    try:
        return await asyncio.shield(task)
    except BaseException:
        if on_abandoned is not None:
            def abandoned(future):
                try:
                    value = future.result()
                    result = on_abandoned(value)
                    if inspect.isawaitable(result):
                        _retain_cleanup(asyncio.create_task(result))
                except BaseException:
                    pass
            task.add_done_callback(abandoned)
        raise

def _shutdown_and_close_source(resp):
    # BufferedReader.close() can otherwise wait for a concurrent readline lock.
    # Interrupt the owned socket first, then close the response in this thread.
    transport = None
    try:
        raw = getattr(getattr(resp, "fp", None), "raw", None)
        transport = getattr(raw, "_sock", None)
    except Exception:
        pass
    if transport is not None:
        try:
            transport.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            transport.close()
        except Exception:
            pass
        # On Windows a timeout-socket read can remain in select after shutdown.
        # urllib's makefile also defers socket.close while its buffered reader
        # owns an IO reference. This connection belongs solely to this response
        # (the client has no shared pool), so abort the descriptor as well.
        try:
            real_close = getattr(transport, "_real_close", None)
            if callable(real_close):
                real_close()
        except Exception:
            pass
    resp.close()

async def _close_source(resp):
    if resp is None:
        return
    try:
        with anyio.move_on_after(3, shield=True):
            await _thread_result(_shutdown_and_close_source, resp)
    except BaseException:
        pass

async def _await_cleanup(value):
    if inspect.isawaitable(value):
        try:
            with anyio.move_on_after(5, shield=True):
                await value
        except BaseException:
            pass

class _AccountLease:
    """One held slot, released synchronously and at most once before slow cleanup."""
    def __init__(self, account_id, observation, *, affinity_key=""):
        self.account_id, self.observation = account_id, observation
        self._lock, self._released = threading.Lock(), False
        self._affinity_key, self._affinity_pinned = affinity_key, False
        before = xaccounts.inflight_of(account_id)
        xaccounts.hold(account_id)
        try:
            self._affinity_pinned = bool(affinity_key and xaccounts.sticky_pin(affinity_key, account_id))
            observe.safe(observation, "lease_started", before, xaccounts.inflight_of(account_id), account_id)
        except BaseException:
            self.release()
            raise

    def release(self):
        with self._lock:
            if self._released:
                return
            self._released = True
        try:
            xaccounts.release(self.account_id)
        finally:
            if self._affinity_pinned:
                xaccounts.sticky_unpin(self._affinity_key, self.account_id)
        observe.safe(self.observation, "lease_finished", xaccounts.inflight_of(self.account_id), self.account_id)

def _session_call(fn, *args, **kwargs):
    db = SessionLocal()
    try:
        return fn(db, *args, **kwargs)
    finally:
        db.close()

def _select_held_account(exclude, session_key, observation, key=None, *, reuse_owner=True):
    # Keep selection and hold atomic relative to other gateway selections.
    with _ACCOUNT_PICK_LOCK:
        held = None
        def select(db):
            nonlocal held
            selection_state = {}
            rejected = set(exclude)
            def report_selection():
                # Keep the trace before lease_started and expose only bounded
                # public fields, never the binding token or scoped identity.
                observe.safe(observation, "selection", {name: selection_state.get(name) for name in (
                    "selection_reason", "owner_account_id", "selected_account_id")})
            while True:
                selection_state.clear()
                acc = xaccounts.pick(db, exclude=rejected, session_key=session_key, key=key,
                                     selection_state=selection_state, reuse_owner=reuse_owner)
                if acc is None:
                    report_selection()
                    return None, {}, None
                # Balance maintenance commits and invalidates under this same
                # short lock. No network call occurs while the lock is held.
                with xaccounts.account_lock(acc.id):
                    fresh = xaccounts.revalidate_selection(db, acc)
                    if fresh is None:
                        rejected.add(acc.id)
                        continue
                    if xaccounts.inflight_of(fresh.id) >= xaccounts.hard_cap(fresh):
                        # The refreshed cap now participates in the next pick,
                        # preserving a busy owner's temporary-borrow semantics.
                        continue
                    acc = fresh
                    info = xaccounts.export_record(acc)
                    info["affinity_selection_identity"] = xaccounts.account_identity_of(acc.id)
                    token = selection_state.get("binding_token")
                    owner_key = (session_key if token is not None and token[0] == acc.id
                                 and not selection_state.get("borrowed") else "")
                    report_selection()
                    held = _AccountLease(acc.id, observation, affinity_key=owner_key) if info.get("key") else None
                break
            info["affinity_borrowed"] = bool(selection_state.get("borrowed"))
            info["affinity_token"] = selection_state.get("binding_token")
            if "selection_generation" in selection_state:
                info["affinity_selection_generation"] = selection_state["selection_generation"]
            return acc, info, held
        try:
            return _session_call(select)
        except BaseException:
            # A session-close failure must not discard an already-owned slot.
            if held is not None:
                held.release()
            raise

def _account_action(fn, acc, *args):
    def action(db):
        if hasattr(db, "add"):
            db.add(acc)
        return fn(db, acc, *args)
    return _session_call(action)

def _affinity_key_of(session_key: str, api_key=None) -> str:
    """Scope only the local account binding to its authenticated API Key.

    The original session key still correlates observations/turn counts, and
    prompt_cache_key is forwarded unchanged. Candidate ownership is checked
    independently by pick(); this namespace prevents shared-pool Keys with
    the same client session ID from overwriting each other's account binding.
    """
    if not session_key:
        return ""
    original = getattr(api_key, "_key", api_key)
    key_id = int(getattr(original, "id", 0) or 0)
    return "key:%d|%s" % (key_id, session_key)

def _commit_affinity(affinity_key: str, account_id: int, state: dict, *, borrowed=False, expected=None,
                     observation=None, selection_generation=None) -> None:
    """Only a successful response may replace/renew a conversation binding.

    HTTP 200/open_stream is not success: an error, a truncated stream or a
    client cancellation must leave an existing owner intact. A completed
    response ends one request, so it renews affinity rather than deleting it.
    A temporary borrow from a busy owner never changes or renews that owner.
    """
    if borrowed:
        result = "skipped_borrowed"
    elif (state.get("terminal_received")
            and state.get("status") in {"completed", "incomplete"}
            and not state.get("error_kind") and not state.get("response_has_error")
            and not state.get("client_closed")):
        # Older adapters/mocks have only the original three positional args.
        # A real selection supplies its generation so a later account drop
        # also wins over cold/fallback selections whose expected token is None.
        commit_options = ({"selection_generation": selection_generation}
                          if selection_generation is not None else {})
        result = ("committed" if xaccounts.sticky_commit(affinity_key, account_id, expected, **commit_options)
                  else "rejected")
    else:
        result = "skipped_unsuccessful"
    observe.safe(observation, "affinity_commit", result)


def _invalidate_balance_failure(account_id: int, state: dict, *, expected_identity: int | None) -> bool:
    """Gate one explicit failure immediately; settle its writer off-loop."""
    error = state.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if (not state.get("terminal_received") or state.get("balance_invalidated")
            or not isinstance(code, str) or code.strip().upper() != "INSUFFICIENT_BALANCE"):
        return False
    if type(expected_identity) is not int or expected_identity < 0:
        return False
    token = xaccounts.begin_balance_unavailable(account_id, expected_identity=expected_identity)
    if token is None:
        return False
    state["balance_pending_token"] = token
    state["balance_invalidated"] = True
    return True


def _queue_balance_refresh(account_id: int) -> None:
    # This neutral hook only enqueues work; the worker owns all upstream I/O.
    from admin.platform.xingchi.services.balance import queue_refresh
    queue_refresh(account_id)


def _get_balance_refresh_hint():
    # Resolve imports before entering the identity/metadata-only critical section.
    from admin.platform.xingchi.services.balance import queue_refresh
    return queue_refresh


def _schedule_balance_refresh(account_id: int) -> None:
    try:
        _queue_balance_refresh(account_id)
    except Exception as exc:  # the certified client terminal must remain intact
        logger.warning("星驰余额刷新排队失败：%s", type(exc).__name__)


def _submit_balance_cleanup(account_id: int, pending_token: int, *, expected_identity: int, bill=None):
    """Own the submitted writer through cancellation, after slot release."""
    def settle():
        try:
            with xaccounts.account_lock(account_id):
                accepted = False
                try:
                    accepted = xaccounts.note_balance_unavailable(account_id, pending_token=pending_token,
                        expected_identity=expected_identity)
                except Exception as exc:
                    # Failed settlement keeps this identity closed to admission.
                    logger.warning("星驰余额失效处理失败：%s", type(exc).__name__)
                    accepted = xaccounts.account_identity_of(account_id) == expected_identity
                if accepted:
                    _schedule_balance_refresh(account_id)
        finally:
            if bill is not None:
                bill()
    try:
        future = asyncio.get_running_loop().run_in_executor(None, settle)
    except Exception as exc:
        # There is no submitted Future to own. Keep pending fail-closed,
        # preserve the certified terminal, and do not recreate a held slot.
        logger.warning("星驰余额清理提交失败：%s", type(exc).__name__)
        try:
            queue_hint = _get_balance_refresh_hint()
            xaccounts.queue_balance_hint_if_current(account_id, expected_identity, queue_hint)
        except Exception as queue_exc:
            logger.warning("星驰余额刷新排队失败：%s", type(queue_exc).__name__)
        return None
    _retain_cleanup(future)
    return asyncio.shield(future)

class _OwnedStreamingResponse(StreamingResponse):
    """Also clean up a response cancelled before its async iterator ever starts."""
    def __init__(self, *args, finish_owned, close_owned, observation, **kwargs):
        super().__init__(*args, **kwargs)
        self._finish_owned, self._close_owned = finish_owned, close_owned
        self._observation = observation

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                value = self._finish_owned()  # synchronous release before the first await
                observe.safe(self._observation, "finish", "client_closed", http_status=200,
                             error_kind="client_closed")
                await _await_cleanup(value)
                try:
                    with anyio.move_on_after(3, shield=True):
                        await self.body_iterator.aclose()
                except BaseException:
                    pass
            finally:
                await self._close_owned()

async def _models_response(api_key=None):
    acc, info, model_lease = await _thread_result(
        _select_held_account, set(), "", None, api_key,
        on_abandoned=lambda result: result[2].release() if result[2] is not None else None)
    if acc is None or not info.get("key"):
        return _err(503, "no_account", "星驰号池为空或全部在冷却中")

    def list_models_owned():
        try:
            return client.list_models(info["key"])
        finally:
            if model_lease is not None:
                model_lease.release()

    try:
        models = await _thread_result(list_models_owned)
    except client.UpstreamError as exc:
        return JSONResponse(status_code=exc.status if exc.status >= 400 else 502,
                            content={"error": _http_upstream_error(exc.body)})
    return JSONResponse(content={"object": "list", "data": models})


async def _forward(request, path: str, body: dict, *, mode: str, api_key=None) -> object:
    tried, last_error = set(), None
    started = time.perf_counter()
    if mode == "chat":
        try:
            prepared_chat = chat_to_responses(body)
        except _ChatConversionError as exc:
            return _err(422, "chat_conversion_unsupported", str(exc),
                        typ="invalid_request_error", param=exc.param)
    session_key = _session_key_of(request, body)
    affinity_key = _affinity_key_of(session_key, api_key)
    reuse_owner = _has_context(body, mode=mode)
    observation = observe.start(session_key, mode=mode, stream=bool(body.get("stream")))
    observation_deferred = False
    lease, resp, source_closed = None, None, False
    observe.safe(observation, "request", {
        "model": body.get("model"), "stream": bool(body.get("stream")),
        "tools": len(body.get("tools") or []),
        "body": observe.body_stats(body.get("input") if isinstance(body.get("input"), list)
                                   else body.get("messages") or []),
    })

    def release():
        if lease is not None:
            lease.release()

    async def close_owned():
        nonlocal source_closed
        if resp is not None and not source_closed:
            source_closed = True
            await _close_source(resp)

    def failed(status, code, message, *, typ="api_error", param=None, error=None):
        release()
        observe.safe(observation, "finish", "http_error", http_status=status, error_kind=code)
        if error is not None:
            return JSONResponse(status_code=status, content={"error": error})
        return _err(status, code, message, typ=typ, param=param)

    try:
        for attempt in range(MAX_ATTEMPTS):
            resp, source_closed = None, False
            acc, info, lease = await _thread_result(
                _select_held_account, tried, affinity_key, observation, api_key,
                reuse_owner=reuse_owner,
                on_abandoned=lambda result: result[2].release() if result[2] is not None else None)
            if acc is None:
                if last_error:
                    return failed(503, "no_account", f"星驰号池无可用账号：{last_error}")
                return failed(503, "no_account", "星驰号池为空、全部在冷却、或并发槽已满（每号同时只接 "
                              + str(xaccounts.account_inflight_limit()) + " 个请求）")
            tried.add(acc.id)
            key = info.get("key")
            if not key:
                release()
                continue
            model = body.get("model") or "gpt-6.1-sol"
            upstream_body = dict(body)
            if mode == "chat":
                upstream_body = copy.deepcopy(prepared_chat)
                upstream_body["model"] = model
                upstream_body["stream"] = True
            request_body = upstream_body
            try:
                generation = info.get("affinity_selection_generation")
                identity = info.get("affinity_selection_identity")
                if (type(identity) is not int or identity < 0
                        or xaccounts.account_identity_of(acc.id) != identity
                        or generation is not None and (xaccounts.balance_unavailable(acc.id)
                            or xaccounts.account_generation_of(acc.id) > generation)):
                    # A confirmed invalidation between hold and upstream handoff
                    # wins while no response has started. The old slot is owned.
                    release()
                    continue
                observe.safe(observation, "attempt")
                resp, upstream_body = await _open_upstream(key, upstream_body)
            except client.UpstreamError as exc:
                observe.safe(observation, "upstream_error", exc.status)
                last_error = f"{exc.status} {exc.body[:120]}"
                if exc.status in _SWITCH_STATUS:
                    await _thread_result(_account_action, xaccounts.cooldown, acc, 10, last_error)
                    release()
                    continue
                release()
                if _retryable_preopen_503(exc) and attempt < MAX_ATTEMPTS - 1:
                    # A temporary 503 does not invalidate the account. Release
                    # before waiting, then recheck the same trusted candidate
                    # pool and hard caps through normal atomic selection.
                    tried.discard(acc.id)
                    await asyncio.sleep(_PREOPEN_503_DELAYS[attempt])
                    continue
                if exc.status == 400 and "client_not_allowed" in exc.body:
                    return failed(403, "client_not_allowed", "上游要求 Codex 客户端指纹")
                return failed(exc.status if exc.status >= 400 else 502,
                              "upstream_error", "upstream error", error=_http_upstream_error(exc.body))
            except CompactionBlocked as exc:
                return failed(422, "compaction_unsupported", "无法安全折叠此请求（" + str(exc)
                              + "）；原始历史未发送、未裁剪，请先生成可核验的检查点。")
            except Exception as exc:
                observe.safe(observation, "transport_error", exc, stage="connect")
                last_error = str(exc)[:160]
                await _thread_result(_account_action, xaccounts.cooldown, acc, 3, last_error)
                release()
                continue

            await _thread_result(_account_action, xaccounts.mark_used, acc)
            fold_headers = _compaction_response_header(request_body, upstream_body)
            usage_sink, response_state = {}, {}
            if not body.get("stream"):
                def finish_balance_owned():
                    if response_state.get("balance_cleanup_submitted"):
                        return None
                    if (not response_state.get("balance_invalidated")
                            and not _invalidate_balance_failure(acc.id, response_state, expected_identity=identity)):
                        return None
                    response_state["balance_cleanup_submitted"] = True
                    release()
                    return _submit_balance_cleanup(acc.id, response_state["balance_pending_token"],
                        expected_identity=identity)
                try:
                    raw = await _thread_result(_drain, resp, response_state=response_state,
                                               usage_sink=usage_sink, observation=observation, close_source=False,
                                               on_abandoned=lambda _raw: _await_cleanup(finish_balance_owned()))
                    observe.safe(observation, "feed_response", raw)
                    out = await _thread_result(_aggregate, raw, body, mode, model, usage_sink, response_state)
                    balance_invalidated = _invalidate_balance_failure(acc.id, response_state, expected_identity=identity)
                    _commit_affinity(affinity_key, acc.id, response_state,
                        borrowed=info.get("affinity_borrowed", False), expected=info.get("affinity_token"),
                        observation=observation, selection_generation=info.get("affinity_selection_generation"))
                    out.headers["X-Xingchi-Account"] = str(acc.id)
                    out.headers["X-Xingchi-Round"] = str(xaccounts.export_record(acc).get("round_used") or 0)
                    out.headers["X-Xingchi-Inflight"] = str(xaccounts.inflight_of(acc.id))
                    out.headers.update(fold_headers)
                    release()
                    if balance_invalidated:
                        await _await_cleanup(finish_balance_owned())
                    await _await_cleanup(_thread_result(_bill, request, acc, model, usage_sink,
                        started=started, error=response_state.get("error_kind", "")))
                    observe.safe(observation, "finish", "http_error" if out.status_code >= 400 else "eof",
                                 http_status=out.status_code, error_kind=response_state.get("error_kind", ""))
                    return out
                except (OSError, TimeoutError, http.client.HTTPException) as exc:
                    observe.safe(observation, "transport_error", exc, stage="drain")
                    raise
                finally:
                    release()
                    await _await_cleanup(finish_balance_owned())

            finished = False
            def finish_owned(_lease=lease, _acc=acc, _usage=usage_sink,
                             _borrowed=info.get("affinity_borrowed", False),
                             _expected=info.get("affinity_token"),
                             _generation=info.get("affinity_selection_generation"),
                             _identity=identity):
                nonlocal finished
                if finished:
                    if _invalidate_balance_failure(_acc.id, response_state, expected_identity=_identity):
                        return _submit_balance_cleanup(_acc.id, response_state["balance_pending_token"],
                            expected_identity=_identity)
                    return None
                finished = True
                balance_invalidated = False
                try:
                    if not response_state.get("status") and not response_state.get("terminal_received"):
                        response_state.update(status="client_closed", error_kind="", client_closed=True)
                    balance_invalidated = _invalidate_balance_failure(_acc.id, response_state, expected_identity=_identity)
                    _commit_affinity(affinity_key, _acc.id, response_state, borrowed=_borrowed,
                        expected=_expected, observation=observation, selection_generation=_generation)
                finally:
                    _lease.release()
                if balance_invalidated:
                    return _submit_balance_cleanup(_acc.id, response_state["balance_pending_token"],
                        expected_identity=_identity,
                        bill=lambda: _bill(request, _acc, model, _usage, started=started,
                            error=response_state.get("error_kind", ""),
                            latency_ms=int((time.perf_counter() - started) * 1000)))
                return _thread_result(_bill, request, _acc, model, _usage, started=started,
                    error=response_state.get("error_kind", ""),
                    latency_ms=int((time.perf_counter() - started) * 1000))

            out = _OwnedStreamingResponse(
                _relay(resp, mode=mode, model=model, usage_sink=usage_sink, on_close=finish_owned,
                       observation=observation, response_state=response_state, close_source=close_owned,
                       chat_include_usage=mode == "chat" and (body.get("stream_options") or {}).get("include_usage") is True),
                media_type="text/event-stream", headers={"Cache-Control": "no-store",
                    "X-Xingchi-Account": str(acc.id),
                    "X-Xingchi-Inflight": str(xaccounts.inflight_of(acc.id)), **fold_headers},
                finish_owned=finish_owned, close_owned=close_owned, observation=observation)
            observation_deferred = True
            return out
        return failed(503, "no_account", "星驰号池无可用账号：" + (last_error or "重试次数已达上限"))
    except asyncio.CancelledError:
        observe.safe(observation, "finish", "cancelled")
        raise
    except BaseException:
        observe.safe(observation, "finish", "error")
        raise
    finally:
        if not observation_deferred:
            release()
            await close_owned()
            observe.safe(observation, "finish", "eof")


async def dispatch(request, path: str):
    """Use the existing authentication interface before entering account selection."""
    try:
        key = await _thread_result(_session_call, shared.authenticate, request, platform=PLATFORM)
    except shared.PlatformRejected as exc:
        return exc.openai()
    if path == "/v1/models":
        return await _models_response(key)

    if path == "/v1/balance":
        def balance_rows(db):
            rows = []
            for acc in xaccounts.list_accounts(db, key=key):
                rec = xaccounts.export_record(acc)
                rows.append({"account": rec["email"], "balance": rec.get("balance"),
                             "round_used": rec.get("round_used"), "status": rec.get("status")})
            return rows
        rows = await _thread_result(_session_call, balance_rows)
        return JSONResponse(content={"object": "balance", "accounts": rows})

    body = await _body_of(request)
    if not body.get("input") and not body.get("messages"):
        return _err(400, "invalid_request", "empty input", typ="invalid_request_error")

    if path == "/v1/responses":
        return await _forward(request, path, body, mode="responses", api_key=key)
    if path == "/v1/chat/completions":
        return await _forward(request, path, body, mode="chat", api_key=key)
    return _err(404, "not_found", f"unsupported path {path}")


validate_compaction_api()
