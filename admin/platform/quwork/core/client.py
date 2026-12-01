"""QuWork HTTP 客户端：模型网关（llm.quwork.cn）+ 账号后端（llm.rrzu.com）。

## 为什么一个文件里放两条链路

它们对网关而言是**同一个平台的两种凭证**：`sk-…` 负责转发，`access_token`
负责签到 / 积分 / 身份。放在一起，`services/accounts.py` 只需要 import 一次，
也不会出现「模型能调、签到报 404 是因为打错了主机」这种排查两小时的错。

## 三协议都**原样透传**（不做字段翻译）

实测（2026-11-30）：

    POST /v1/chat/completions   → OpenAI 格式，SSE 真流，尾帧带 usage
    POST /v1/messages           → 原生 Anthropic 格式（含 thinking 块）
    POST /v1/responses          → 原生 Responses 格式（含 reasoning 摘要）

所以 `gateway.py` 不需要 `protocol_bridge`：翻译一次就丢一次信息，
而这块上游已经帮我们翻译好了。本文件只负责「发出去 + 原样带回来 +
把 usage 抄一份给记账」。

## 流式为什么按行转发而不重新拼帧

上游 SSE 的帧形态各协议不同（chat 是 `data:`，Anthropic 还有 `event:` 行，
Responses 有 `event:` + `data:` 且事件名在 JSON 里）。**逐行透传**能保证
一个字节都不改；只对 `data:` 行做两件安全的事：

1. 抄 `usage` 给记账（不改内容）；
2. 把 `model` 换回用户请求的名字（客户端按它显示落点）。

`event:` 行、注释行、空行一律原样放过 —— 重排会打断 SDK 的事件解析。
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request

from . import endpoints

logger = logging.getLogger("admin.platform.quwork.client")

#: 非流式对话的上限（长思考模型一次能跑几分钟）
CHAT_TIMEOUT = 600.0
#: 管理类接口（列模型 / 查额度 / 签到）
ADMIN_TIMEOUT = 30.0

#: 哪些 kind 要上报风控哨兵（账号问题才上报，实现问题不上报）
SENTINEL_KINDS = frozenset({"auth", "quota_exceeded", "network", "rate_limit"})


class UpstreamError(Exception):
    """上游失败。`kind` 决定上层是冷却、换号还是直接回错。"""

    def __init__(self, message: str, *, status: int = 0, code: str = "",
                 kind: str = "http_error", detail: str = ""):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.kind = kind
        self.detail = detail

    def retryable(self) -> bool:
        """换号重试有意义吗？

        `auth` / `quota_exceeded` 是**这个号**的问题 → 换号有意义；
        `bad_request` 是请求体的问题 → 换号只会把同一个 400 复现 N 次。
        """
        if self.kind in ("auth", "quota_exceeded", "rate_limit"):
            return True
        return self.status in (408, 429) or self.status >= 500

    def to_dict(self) -> dict:
        return {"message": self.message, "status": self.status,
                "code": self.code, "kind": self.kind,
                "detail": str(self.detail)[:300]}


# ---------------------------------------------------------------------------
# 基础传输
# ---------------------------------------------------------------------------
_OPENER = None


def _opener():
    """进程内复用 opener：禁系统代理（与其它平台一致），共享 TLS 上下文。"""
    global _OPENER
    if _OPENER is None:
        try:
            from admin.upstream_http import build_opener

            _OPENER = build_opener(False)
        except Exception:  # noqa: BLE001 - 独立脚本里没有 admin 包
            _OPENER = urllib.request.build_opener(
                urllib.request.ProxyHandler({}))
    return _OPENER


def note_sentinel(account_id: int, kind: str, *, code: str = "",
                  status: int = 0, detail: str = "") -> None:
    """上报哨兵。**绝不抛异常**（哨兵坏了不能挡住转发）。"""
    if kind not in SENTINEL_KINDS:
        return
    try:
        from admin import sentinel

        sentinel.note_failure("quwork", int(account_id or 0), kind,
                              code=str(code or ""), status=int(status or 0),
                              detail=str(detail or "")[:200])
    except Exception:  # noqa: BLE001
        logger.debug("哨兵上报失败 kind=%s", kind, exc_info=True)


def _classify(status: int, payload: str) -> UpstreamError:
    """HTTP 状态 + 上游错误体 → `UpstreamError`。

    QuWork（new-api）的错体是 `{"error": {"message", "type", "code"}}`，
    账号后端是 `{"success": false, "message": "..."}` —— 两种都解。
    """
    text = (payload or "").strip()
    message, code = "", ""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "")
            code = str(error.get("code") or error.get("type") or "")
        elif isinstance(error, str):
            message = error
        message = message or str(data.get("message") or data.get("msg") or "")
        code = code or str(data.get("code") or data.get("error_code") or "")
    if not message:
        message = "请求被上游拒绝（HTTP %d）" % status

    if status in (401, 403):
        kind = "auth"
    elif status == 402:
        kind = "quota_exceeded"
    elif status == 429:
        kind = "rate_limit"
    elif status >= 500:
        kind = "upstream_error"
    else:
        kind = "bad_request"
    # 有的代理把额度耗尽包成 403 + 文案
    if kind == "auth" and ("额度" in message or "quota" in message.lower()
                          or "余额" in message):
        kind = "quota_exceeded"
    return UpstreamError(message, status=status, code=code or str(status),
                         kind=kind, detail=text[:800])


def _read(url: str, *, method: str = "GET", body: dict | None = None,
          headers: dict | None = None, timeout: float = ADMIN_TIMEOUT,
          account_id: int = 0) -> dict:
    """发一次请求并解析 JSON（管理类接口）。"""
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method.upper())
    for key, value in (headers or {}).items():
        request.add_header(str(key), str(value))
    try:
        with _opener().open(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        error = _classify(exc.code, detail)
        note_sentinel(account_id, error.kind, code=error.code,
                      status=error.status, detail=error.detail)
        raise error from exc
    except Exception as exc:  # noqa: BLE001 - 网络层
        note_sentinel(account_id, "network", detail=str(exc)[:200])
        raise UpstreamError("网络失败：%s" % str(exc)[:160], kind="network",
                            detail=str(exc)[:200]) from exc
    if not text.strip():
        return {}
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise UpstreamError("返回非 JSON", kind="bad_response",
                            detail=text[:300]) from exc
    return value if isinstance(value, dict) else {"data": value}


# ---------------------------------------------------------------------------
# 模型网关
# ---------------------------------------------------------------------------
def fetch_models(token: str, *, account_id: int = 0,
                 capability: dict | None = None) -> list[dict]:
    """`GET /v1/models` → OpenAI `/v1/models` 条目。

    `capability` 是客户端 settings 里的模型能力表（`{id: {contextWindow,
    maxTokens, input}}`）。上游 `/v1/models` **不带上下文长度**，而 DSH 客户端
    缺了这个字段就按最小值显示 —— 所以能用客户端自己声明的那份就补上。
    """
    data = _read(endpoints.llm_url(endpoints.MODELS_PATH),
                 headers=endpoints.llm_headers(token),
                 timeout=ADMIN_TIMEOUT, account_id=account_id)
    items = data.get("data") or data.get("models") or []
    caps = capability or {}
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or item.get("model") or "")
        if not model_id:
            continue
        tags = [str(t) for t in (item.get("ability_tags") or []) if t]
        extra = caps.get(model_id) or {}
        vision = "视觉" in tags or "image" in tags or bool(
            extra.get("input") and "image" in (extra.get("input") or []))
        entry = {
            "id": model_id,
            "object": "model",
            "created": int(item.get("created") or 0),
            "owned_by": str(item.get("owned_by") or "quwork"),
            "name": str(extra.get("name") or model_id),
            "contextWindow": int(extra.get("contextWindow") or 0) or None,
            "maxTokens": int(extra.get("maxTokens") or 0) or None,
            "input": (list(extra.get("input") or [])
                      or (["text", "image"] if vision else ["text"])),
            "reasoning": bool(extra.get("reasoningEfforts")),
            "ability_tags": tags,
            "endpoint_types": [str(t) for t in
                               (item.get("supported_endpoint_types") or [])],
        }
        # 0 会被前端当成「未知」的更差状态，干脆不写这两个键
        for key in ("contextWindow", "maxTokens"):
            if entry.get(key) is None:
                entry.pop(key, None)
        out.append(entry)
    return out


def fetch_billing(token: str, *, account_id: int = 0) -> dict:
    """额度：订阅上限 + 已用。

    两个字段单位不同，这是最容易记错账的地方：

        subscription.hard_limit_usd   美元（浮点）
        usage.total_usage             **0.01 美元**（整数分）

    实测同一个号：`hard_limit_usd=1067.58`、`total_usage=3242` → 已用 $32.42。
    照抄 3242 当美元会得到「剩了负一千多」的账单。
    """
    sub = _read(endpoints.llm_url(endpoints.BILLING_SUBSCRIPTION_PATH),
                headers=endpoints.llm_headers(token),
                timeout=ADMIN_TIMEOUT, account_id=account_id)
    try:
        usage = _read(endpoints.llm_url(endpoints.BILLING_USAGE_PATH),
                      headers=endpoints.llm_headers(token),
                      timeout=ADMIN_TIMEOUT, account_id=account_id)
    except UpstreamError as exc:
        # 用量接口偶尔 404（部分渠道没有账单模块）：**不能因此把余额清零**，
        # 拿不到就是「未知」，让上层保留上次快照。
        logger.info("QuWork 用量接口不可用：%s", exc.message[:120])
        usage = {}
    limit = _float(sub.get("hard_limit_usd") or sub.get("soft_limit_usd"))
    if limit <= 0:
        limit = _float(sub.get("system_hard_limit_usd"))
    used_cents = usage.get("total_usage")
    if used_cents is None:
        raise UpstreamError("额度结构为空（既没有 hard_limit 也没有 usage）",
                            kind="bad_response",
                            detail=json.dumps(sub, ensure_ascii=False)[:300])
    used = round(_float(used_cents) / 100.0, 2)
    remain = round(max(0.0, limit - used), 2)
    return {
        "total_usd": limit,
        "used_usd": used,
        "remain_usd": remain,
        "has_payment_method": bool(sub.get("has_payment_method")),
        "access_until": int(sub.get("access_until") or 0),
    }


def _float(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------------------
# 对话（三协议）
# ---------------------------------------------------------------------------
def _call(key: str, token: str, body: dict, *, account_id: int = 0,
          anthropic: bool = False) -> dict:
    path = {"chat": endpoints.CHAT_PATH,
            "messages": endpoints.MESSAGES_PATH,
            "responses": endpoints.RESPONSES_PATH}[key]
    payload = dict(body)
    payload["stream"] = False
    return _read(endpoints.llm_url(path), method="POST", body=payload,
                 headers=endpoints.llm_headers(token, anthropic=anthropic),
                 timeout=CHAT_TIMEOUT, account_id=account_id)


def chat_completions(token: str, body: dict, *, account_id: int = 0) -> dict:
    return _call("chat", token, body, account_id=account_id)


def messages(token: str, body: dict, *, account_id: int = 0) -> dict:
    return _call("messages", token, body, account_id=account_id, anthropic=True)


def responses(token: str, body: dict, *, account_id: int = 0) -> dict:
    return _call("responses", token, body, account_id=account_id)


_TERMINAL_KEYS = ("finish_reason", "stop_reason", "status")


class _ChunkStream:
    """流式响应：可迭代，且**没开始迭代也能 close**。

    裸生成器在从未启动时 `close()` 不会执行 finally，已经打开的上游连接
    只能等 GC —— `protocol_bridge.guard_unstarted` 需要能立即关掉它。
    """

    __slots__ = ("_gen", "_response")

    def __init__(self, gen, response):
        self._gen = gen
        self._response = response

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._gen)

    def close(self) -> None:
        try:
            self._gen.close()
        finally:
            try:
                self._response.close()
            except Exception:  # noqa: BLE001
                pass


def open_stream(key: str, token: str, body: dict, *, account_id: int = 0,
                requested_model: str = "", stats: dict | None = None,
                usage_out: dict | None = None):
    """发起真流式请求，返回**逐行字节**的迭代器。

    产出的是已经带 `\\n` 的行（`data:` 行会被重新序列化以换 model 名），
    调用方直接拼成 `StreamingResponse` 即可。
    """
    path = {"chat": endpoints.CHAT_PATH,
            "messages": endpoints.MESSAGES_PATH,
            "responses": endpoints.RESPONSES_PATH}[key]
    payload = dict(body)
    payload["stream"] = True
    text = json.dumps(payload, ensure_ascii=False)
    request = urllib.request.Request(
        endpoints.llm_url(path), data=text.encode("utf-8"),
        headers=endpoints.llm_headers(token, anthropic=(key == "messages")),
        method="POST")
    started = time.perf_counter()
    try:
        response = _opener().open(request, timeout=CHAT_TIMEOUT)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        error = _classify(exc.code, detail)
        note_sentinel(account_id, error.kind, code=error.code,
                      status=error.status, detail=error.detail)
        raise error from exc
    except Exception as exc:  # noqa: BLE001
        note_sentinel(account_id, "network", detail=str(exc)[:200])
        raise UpstreamError("网络失败：%s" % str(exc)[:160], kind="network",
                            detail=str(exc)[:200]) from exc

    def generator():
        first_at = None
        last_at = None
        try:
            for raw in response:
                line = raw.decode("utf-8", "replace")
                stripped = line.strip()
                if not stripped:
                    yield b"\n"
                    continue
                if not stripped.startswith("data:"):
                    # `event:` / `id:` / 注释行：原样转发，重排会打断 SDK 解析
                    yield line.encode("utf-8")
                    continue
                payload_text = stripped[5:].strip()
                if not payload_text:
                    yield line.encode("utf-8")
                    continue
                if payload_text == "[DONE]":
                    yield b"data: [DONE]\n"
                    continue
                try:
                    chunk = json.loads(payload_text)
                except ValueError:
                    yield line.encode("utf-8")
                    continue
                if isinstance(chunk, dict):
                    _merge_usage(usage_out, chunk)
                    if requested_model:
                        _rewrite_model(chunk, requested_model)
                    if _has_content(chunk):
                        now = time.perf_counter()
                        if first_at is None:
                            first_at = now
                            if stats is not None:
                                stats["ttfb_ms"] = int((now - started) * 1000)
                        last_at = now
                yield ("data: %s\n" % json.dumps(chunk, ensure_ascii=False)
                       ).encode("utf-8")
        finally:
            if stats is not None:
                stats.setdefault("ttfb_ms", 0)
                stats["total_ms"] = int(
                    ((last_at or time.perf_counter()) - started) * 1000)
            try:
                response.close()
            except Exception:  # noqa: BLE001
                pass

    return _ChunkStream(generator(), response)


def _has_content(chunk: dict) -> bool:
    """这一帧有没有「真的在出字」——TTFB 只认正文，思考链不算。"""
    if chunk.get("choices"):
        for choice in chunk.get("choices") or []:
            delta = (choice or {}).get("delta") or {}
            if delta.get("content") or delta.get("reasoning_content"):
                return True
        return False
    kind = str(chunk.get("type") or "")
    if kind.endswith("delta"):
        return True
    return bool(chunk.get("delta") or chunk.get("content_block"))


def _merge_usage(holder: dict | None, chunk: dict) -> None:
    """从任意协议的帧里抄 usage（不改帧内容）。

    三种位置都要认：
      · chat        `chunk.usage`
      · anthropic   `message_start` 里的 `message.usage`、`message_delta` 里的 `usage`
      · responses   `response.usage`（`response.completed` 事件）
    """
    if holder is None or not isinstance(chunk, dict):
        return
    candidates = []
    if isinstance(chunk.get("usage"), dict):
        candidates.append(chunk["usage"])
    message = chunk.get("message")
    if isinstance(message, dict) and isinstance(message.get("usage"), dict):
        candidates.append(message["usage"])
    payload = chunk.get("response")
    if isinstance(payload, dict) and isinstance(payload.get("usage"), dict):
        candidates.append(payload["usage"])
    for usage in candidates:
        for key, value in usage.items():
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            # 0 不覆盖已知值（anthropic 的 message_delta 只带 output_tokens，
            # 其余字段是 0，直接 update 会把 input_tokens 抹掉）
            if value == 0 and holder.get(key):
                continue
            holder[key] = value


def _rewrite_model(chunk: dict, model: str) -> None:
    """把 `model` 换回用户请求的名字（客户端按它显示落点）。

    只改「顶层 model」与「response.model」两处，不碰 provider 原始 id 字段
    （`model_slug` 之类，客户端拿它做路由判断）。
    """
    try:
        if isinstance(chunk.get("model"), str) and chunk["model"]:
            chunk["model"] = model
        payload = chunk.get("response")
        if isinstance(payload, dict) and isinstance(payload.get("model"), str):
            payload["model"] = model
        message = chunk.get("message")
        if isinstance(message, dict) and isinstance(message.get("model"), str):
            message["model"] = model
    except Exception:  # noqa: BLE001 - 改写失败不能打断流
        logger.debug("model 回显改写失败", exc_info=True)


# ---------------------------------------------------------------------------
# 账号后端（签到 / 积分 / 登录）
# ---------------------------------------------------------------------------
def _unwrap(payload: dict) -> dict:
    """拆 `{success, data, message}` 信封。

    ⚠️ 这个后端**业务失败也回 HTTP 200**（`success: false` + message），
    只看状态码会把「今天已签到」当成成功记录下去。
    """
    if not isinstance(payload, dict):
        raise UpstreamError("账号接口返回异常", kind="bad_response",
                            detail=str(payload)[:200])
    if payload.get("success") is False:
        raise UpstreamError(str(payload.get("message") or "账号操作失败"),
                            kind="upstream_business",
                            code=str(payload.get("code") or ""),
                            detail=json.dumps(payload, ensure_ascii=False)[:300])
    data = payload.get("data")
    if isinstance(data, dict):
        # 业务级错误码有时塞在 data 里（例如 wechat_bind_required）
        error_code = data.get("error_code")
        if error_code:
            raise UpstreamError(str(data.get("error_message") or error_code),
                                kind="upstream_business", code=str(error_code),
                                detail=json.dumps(data, ensure_ascii=False)[:300])
        return data
    return {}


def fetch_self(access_token: str, *, account_id: int = 0) -> dict:
    """账号信息（积分 / 手机号 / 微信绑定状态）。"""
    payload = _read(endpoints.account_url(endpoints.USER_SELF_PATH),
                    headers=endpoints.account_headers(access_token),
                    timeout=ADMIN_TIMEOUT, account_id=account_id)
    return _unwrap(payload)


def refresh_user_token(access_token: str, *, account_id: int = 0) -> dict:
    """续期账号令牌，返回 `{token, expire}`。"""
    payload = _read(endpoints.account_url(endpoints.USER_REFRESH_PATH),
                    headers=endpoints.account_headers(access_token),
                    timeout=ADMIN_TIMEOUT, account_id=account_id)
    return _unwrap(payload)


def daily_reward_status(access_token: str, *, account_id: int = 0) -> dict:
    """签到状态：`{can_claim, claimed, points, consecutive_days, next_refresh_at, wechat_required?}`。"""
    payload = _read(endpoints.account_url(endpoints.DAILY_REWARD_STATUS_PATH),
                    headers=endpoints.account_headers(access_token),
                    timeout=ADMIN_TIMEOUT, account_id=account_id)
    return _unwrap(payload)


def daily_reward_claim(access_token: str, *, account_id: int = 0) -> dict:
    """签到：`{granted, points, consecutive_days}`。"""
    payload = _read(endpoints.account_url(endpoints.DAILY_REWARD_CLAIM_PATH),
                    method="POST", body={},
                    headers=endpoints.account_headers(access_token),
                    timeout=ADMIN_TIMEOUT, account_id=account_id)
    return _unwrap(payload)


def send_login_code(phone: str, *, captcha: str = "") -> dict:
    """发登录验证码（表单提交，不是 JSON —— 客户端源码里就是 form）。"""
    import urllib.parse

    form = urllib.parse.urlencode({"phone": str(phone), "type": "login"}).encode()
    url = endpoints.account_url(endpoints.LOGIN_CODE_PATH)
    if captcha:
        url += "?" + urllib.parse.urlencode({"aliyun_captcha": captcha})
    request = urllib.request.Request(
        url, data=form, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json",
                 "User-Agent": endpoints.user_agent()})
    try:
        with _opener().open(request, timeout=ADMIN_TIMEOUT) as response:
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        raise _classify(exc.code, detail) from exc
    except Exception as exc:  # noqa: BLE001
        raise UpstreamError("发送验证码失败：%s" % str(exc)[:120],
                            kind="network", detail=str(exc)[:200]) from exc
    try:
        payload = json.loads(text) if text.strip() else {}
    except ValueError as exc:
        raise UpstreamError("发送验证码返回非 JSON", kind="bad_response",
                            detail=text[:200]) from exc
    _unwrap(payload)
    return {}


def login(phone: str, code: str, *, device_identifier: str = "",
          device_uuid: str = "") -> dict:
    """手机号 + 验证码登录 → `{token, llm_token?, expire?, user?}`。"""
    body = {
        "phone": str(phone),
        "verification_code": str(code),
        "platform": "qurvis",
        "device_identifier": str(device_identifier or ""),
        "device_uuid": str(device_uuid or ""),
    }
    payload = _read(endpoints.account_url(endpoints.LOGIN_PATH),
                    method="POST", body=body,
                    headers=endpoints.account_headers(""),
                    timeout=ADMIN_TIMEOUT)
    return _unwrap(payload)


def benefit_monthly_gifts(access_token: str, *, account_id: int = 0) -> dict:
    payload = _read(endpoints.account_url(endpoints.BENEFIT_MONTHLY_GIFTS_PATH),
                    headers=endpoints.account_headers(access_token),
                    timeout=ADMIN_TIMEOUT, account_id=account_id)
    return _unwrap(payload)


def invite_summary(access_token: str, *, account_id: int = 0) -> dict:
    payload = _read(endpoints.account_url(endpoints.INVITE_SUMMARY_PATH),
                    headers=endpoints.account_headers(access_token),
                    timeout=ADMIN_TIMEOUT, account_id=account_id)
    return _unwrap(payload)
