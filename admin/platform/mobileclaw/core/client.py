"""移动云 MobileClaw HTTP 客户端。

## 三套错误信封（混着解析会把「凭证过期」当「参数错」）

    /desktop/v1/*       {"error":{"code","message","type","param"}}
    /desktop/manager/*  {"errorCode":"C400999","errorMessage":"…","state":"ERROR"}
    HTTP 500 兜底       {"timestamp","path","status","error","requestId"}

第三种最坑：**Spring 的默认错误页**，既没有业务码也没有原因。它出现的
唯一已知触发条件是「对话面少了 `pkg-types` 头」（实测 6 种组合，只有带
`pkg-types` 的返回 200，其余全 500）。所以 500 一律按「上游内部故障」
处理并**把 requestId 带进 detail** —— 没有 requestId，排障时连追都没有线索。

## 上游形态（实测 2026-11-30）

    对话    POST {base}/desktop/v1/chat/completions
            stream=false → {"id","object":"chat.completion","model",
                            "choices":[{"message":{"role","content",
                            "reasoning_content"}}],"usage":{…}}
            stream=true  → text/event-stream，帧与 OpenAI 完全一致

所以**不做字段翻译**：请求体直传、响应直回。工作量在
「选哪个 `pkg-types`」和错误分类上。

## `pkg-types` 为什么必须按模型挑

`/gate/model/modelList` 里每个模型带 `pkgTypes`（FREE / TOKEN_PLAN_PERSONAL /
FINANCE_BENEFIT / CODING_PLAN）。用错档位不是 403 也不是 429，而是
`400 model_not_found`：

    deepseek-v4.1-flash + TOKEN_PLAN_PERSONAL → 400 model_not_found
    deepseek-v4.1-flash + FREE                → 200

`pkg_candidates()` 就是按这份目录给出「先试哪个、失败了再试哪个」。
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request

from . import crypto, endpoints

logger = logging.getLogger("admin.platform.mobileclaw.client")

#: 管理面（登录 / 额度 / 活动）超时
DEFAULT_TIMEOUT = endpoints.API_TIMEOUT
#: 对话超时（推理模型会长时间静默，按帧间隔算）
CHAT_TIMEOUT = endpoints.CHAT_TIMEOUT

#: 要上报风控哨兵的 kind（「账号问题」才上报，实现问题别报）
SENTINEL_KINDS = frozenset({"auth", "quota_exceeded", "network", "rate_limit"})

#: 模型不存在（换档位 / 换模型名才有意义，**换号没用**）
_KIND_MODEL_MISSING = "model_not_found"
#: 参数错（换号、换档位都一样错）
_KIND_BAD_REQUEST = "bad_request"


class UpstreamError(Exception):
    """上游失败（带 kind，供网关决定「换号 / 冷却 / 直接返回」）。"""

    def __init__(self, message: str, *, status: int = 0, code: str = "",
                 kind: str = "http_error", detail: str = ""):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.kind = kind
        self.detail = detail

    def retryable(self) -> bool:
        """值不值得**换号**重试。

        * `auth` / `quota_exceeded` —— 换（这个号的凭证或额度不行了）
        * `rate_limit` / `upstream_error` / `network` —— 换号有意义
        * `model_not_found` —— **不换号**：同一个平台里换谁都是这个模型
          （要换的是 `pkg-types` 或模型名，由调用方处理）
        * `bad_request` —— **不换**（请求体本身错）
        """
        return self.kind in ("auth", "quota_exceeded", "rate_limit",
                             "upstream_error", "network")

    def to_dict(self) -> dict:
        return {"status": self.status, "code": self.code, "kind": self.kind,
                "message": self.message, "detail": str(self.detail or "")[:400]}


def note_sentinel(account_id: int, kind: str, *, code: str = "", status: int = 0,
                  detail: str = "") -> None:
    """上报风控哨兵。**绝不抛异常**（哨兵坏了不能阻断转发）。"""
    if kind not in SENTINEL_KINDS:
        return
    try:
        from admin import sentinel

        sentinel.note_failure(endpoints.PLATFORM, int(account_id or 0), kind,
                              code=str(code or ""), status=int(status or 0),
                              detail=str(detail or "")[:200])
    except Exception:  # noqa: BLE001
        logger.debug("哨兵上报失败 kind=%s", kind, exc_info=True)


# ---------------------------------------------------------------------------
# 错误解析
# ---------------------------------------------------------------------------
def _error_of(payload: str) -> tuple[str, str, str]:
    """从三种信封里挖出 `(code, message, type)`。

    返回值里 `message` 一定非空（挖不到就把原文塞进去）：
    上游偶尔回纯文本（nginx 502），那种情况下「原文」就是全部线索。
    """
    text = str(payload or "").strip()
    if not text:
        return "", "", ""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return "", text[:300], ""
    if not isinstance(data, dict):
        return "", text[:300], ""
    error = data.get("error")
    if isinstance(error, dict):
        return (str(error.get("code") or ""),
                str(error.get("message") or error.get("detail") or ""),
                str(error.get("type") or ""))
    if isinstance(error, str):
        return "", error[:300], ""
    if data.get("errorCode") or data.get("errorMessage"):
        return (str(data.get("errorCode") or ""),
                str(data.get("errorMessage") or ""),
                str(data.get("state") or ""))
    if data.get("message"):
        return str(data.get("code") or ""), str(data.get("message") or ""), ""
    if data.get("requestId") and not data.get("choices"):
        return "", "%s %s（requestId=%s）" % (
            data.get("status") or "", data.get("error") or "上游内部错误",
            data.get("requestId")), ""
    return "", "", ""


def classify(status: int, code: str, message: str, *, chat: bool) -> str:
    """HTTP 状态 + 业务码 -> 处置类别。"""
    text = "%s %s" % (code or "", message or "")
    lowered = text.lower()
    if status in (401, 403):
        return "auth"
    if "model_not_found" in lowered or "model" in lowered and "not available" in lowered:
        return _KIND_MODEL_MISSING
    if status == 404:
        # 对话面 404 = 模型没订购；管理面 404 = 路径变了
        return _KIND_MODEL_MISSING if chat else "http_error"
    if status == 429:
        if "quota_exhausted" in lowered or "no_available_beans" in lowered \
                or "订购" in text or "算力豆" in text:
            return "quota_exceeded"
        return "rate_limit"
    if status == 400:
        if "quota" in lowered or "balance" in lowered:
            return "quota_exceeded"
        return _KIND_BAD_REQUEST
    if status >= 500:
        return "upstream_error"
    return "http_error"


def _to_error(status: int, payload: str, *, chat: bool) -> UpstreamError:
    code, message, _type = _error_of(payload)
    kind = classify(status, code, message, chat=chat)
    label = {
        "auth": "凭证失效",
        "quota_exceeded": "额度不足",
        "rate_limit": "上游限流",
        _KIND_MODEL_MISSING: "模型不可用",
        _KIND_BAD_REQUEST: "请求参数不合法",
        "upstream_error": "上游内部错误",
    }.get(kind, "上游请求失败")
    detail = "%s | %s" % (message or "", str(payload or "")[:600])
    return UpstreamError("%s（HTTP %d %s）" % (label, status, message[:160]),
                         status=status, code=code or str(status), kind=kind,
                         detail=detail)


# ---------------------------------------------------------------------------
# 底层请求
# ---------------------------------------------------------------------------
def request_json(path_or_url: str, *, method: str = "GET", body: dict | None = None,
                 headers: dict | None = None, timeout: float = DEFAULT_TIMEOUT,
                 account_id: int = 0, chat: bool = False, realm: str = "") -> dict:
    """发一个 JSON 请求并解析响应。

    空响应体返回 `{}`（有些管理接口 200 但无 body），绝不返回 `None` ——
    调用方 `data.get(...)` 时不会炸。
    """
    url = path_or_url if path_or_url.startswith("http") else endpoints.url_of(
        path_or_url, realm)
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method.upper())
    merged = dict(headers or {})
    for key, value in merged.items():
        request.add_header(str(key), str(value))
    if data is not None and not any(str(k).lower() == "content-type" for k in merged):
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        payload = ""
        try:
            payload = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            payload = ""
        error = _to_error(exc.code, payload, chat=chat)
        note_sentinel(account_id, error.kind, code=error.code,
                      status=exc.code, detail=error.detail)
        raise error from exc
    except Exception as exc:  # noqa: BLE001 - 超时 / DNS / TLS 都归这里
        note_sentinel(account_id, "network", detail=str(exc)[:200])
        raise UpstreamError("网络失败：%s" % str(exc)[:160], status=0,
                            kind="network", detail=str(exc)[:300]) from exc
    text = text.strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        # 200 但不是 JSON：多半是被网关插了 HTML。如实报，别当空结果。
        raise UpstreamError("上游返回了非 JSON 响应（%d 字节）" % len(text),
                            status=200, kind="upstream_error",
                            detail=text[:400])
    return parsed if isinstance(parsed, dict) else {"data": parsed}


def request_list(path_or_url: str, *, headers: dict | None = None,
                 timeout: float = DEFAULT_TIMEOUT, account_id: int = 0,
                 realm: str = "") -> list:
    """同上，但上游直接回数组（模型目录 / ai-providers / user-subjects）。"""
    url = path_or_url if path_or_url.startswith("http") else endpoints.url_of(
        path_or_url, realm)
    request = urllib.request.Request(url, method="GET")
    for key, value in (headers or {}).items():
        request.add_header(str(key), str(value))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        payload = ""
        try:
            payload = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            payload = ""
        error = _to_error(exc.code, payload, chat=False)
        note_sentinel(account_id, error.kind, code=error.code,
                      status=exc.code, detail=error.detail)
        raise error from exc
    except Exception as exc:  # noqa: BLE001
        note_sentinel(account_id, "network", detail=str(exc)[:200])
        raise UpstreamError("网络失败：%s" % str(exc)[:160], status=0,
                            kind="network", detail=str(exc)[:300]) from exc
    text = text.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except ValueError:
        raise UpstreamError("上游返回了非 JSON 响应（%d 字节）" % len(text),
                            status=200, kind="upstream_error", detail=text[:400])
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        for key in ("data", "result", "items", "list"):
            value = parsed.get(key)
            if isinstance(value, list):
                return value
    return []


# ---------------------------------------------------------------------------
# 管理面
# ---------------------------------------------------------------------------
def refresh_token(refresh: str, *, device_id: str, realm: str = "",
                  hostname: str = "", mac: str = "", os_version: str = "",
                  client_version: str = "", user_id: str = "",
                  ai_provider: str = "", res_id: str = "", mem_id: str = "",
                  org_id: str = "", res_user_id: str = "",
                  account_id: int = 0) -> dict:
    """用 refreshToken 换一份新 accessToken。

    ## `aiProvider` 的自愈

    账号换过节点后，本地还留着旧的 `aiProvider`，上游会回
    `C4xxxxx 提供方无效`。客户端的处理是「去掉它再试一次」（`pl()`），
    这里同语义 —— 但只在**确实是提供方类错误**时重试，别把网络失败
    也重试成两次请求。
    """
    body = endpoints.refresh_body(
        device_id, hostname=hostname or crypto.hostname(),
        mac=mac or crypto.mac_address(), os_version=os_version or crypto.os_version(),
        client_version=client_version or endpoints.CLIENT_VERSION,
        user_id=user_id, ai_provider=ai_provider,
        res_id=res_id, mem_id=mem_id, org_id=org_id, res_user_id=res_user_id)
    headers = endpoints.auth_headers(refresh)
    headers["Content-Type"] = "application/json"
    try:
        data = request_json(endpoints.AUTH_REFRESH_PATH, method="POST", body=body,
                            headers=headers, account_id=account_id, realm=realm)
    except UpstreamError as exc:
        if not ai_provider or not _provider_invalid(exc):
            raise
        logger.info("MobileClaw 续期提示提供方无效，去掉 aiProvider 重试")
        body.pop("aiProvider", None)
        data = request_json(endpoints.AUTH_REFRESH_PATH, method="POST", body=body,
                            headers=headers, account_id=account_id, realm=realm)
    if not isinstance(data, dict) or not data.get("accessToken"):
        raise UpstreamError("续期响应缺少 accessToken", status=200,
                            kind="auth", code="no_access_token",
                            detail=json.dumps(data, ensure_ascii=False)[:400])
    return data


def _provider_invalid(exc: UpstreamError) -> bool:
    text = ("%s %s" % (exc.code or "", exc.detail or "")).lower()
    return ("aiprovider" in text or "ai_provider" in text or "提供方" in text
            or "provider" in text and ("invalid" in text or "无效" in text))


def fetch_credits(token: str, *, realm: str = "", account_id: int = 0) -> dict:
    """额度：`{remainTokens,totalTokens,expireTime}`。

    ⚠️ 这个接口的字段名与常规相反（`totalTokens` 是**已用**、`remainTokens`
    是**剩余**）—— 实测同一账号 `remainTokens=35,946,966`、
    `totalTokens=53,034`，而活动领取的明细加起来正好 36,000,000。
    所以「总额」= remain + used，别直接拿 `totalTokens` 当总额展示。
    """
    data = request_json(endpoints.CREDITS_PATH,
                        headers=endpoints.auth_headers(token),
                        account_id=account_id, realm=realm)
    remain = _as_int(data.get("remainTokens"))
    used = _as_int(data.get("totalTokens"))
    return {"remain": remain, "used": used, "total": remain + used,
            "expire_time": data.get("expireTime") or "",
            "raw": data}


def fetch_ai_providers(token: str, *, realm: str = "") -> list[dict]:
    """已订购的算力提供方（决定 `aiProvider` 与默认 `pkg-types`）。"""
    return request_list(endpoints.AI_PROVIDERS_PATH,
                        headers=endpoints.auth_headers(token), realm=realm)


def fetch_user_subjects(token: str, *, realm: str = "") -> list[dict]:
    return request_list(endpoints.USER_SUBJECTS_PATH,
                        headers=endpoints.auth_headers(token), realm=realm)


def fetch_model_list(token: str, *, realm: str = "", account_id: int = 0) -> list[dict]:
    """目录面：上游模型清单（未订购的也在里面，调用方必须自己过滤）。"""
    return request_list(endpoints.MODEL_LIST_PATH,
                        headers=endpoints.auth_headers(token),
                        account_id=account_id, realm=realm)


# ---------------------------------------------------------------------------
# 活动（token-welfare）
# ---------------------------------------------------------------------------
def welfare_status(token: str, codes=None, *, realm: str = "",
                   account_id: int = 0) -> list[dict]:
    """三档活动的领取状态。

    响应形状：`{"code":200,"success":true,"data":[{activityCode,activityName,
    claimStatus,consecutiveDays,mcId}]}`，`claimStatus == "CLAIMED"` 表示已领。
    """
    payload = {"activityCodes": list(codes or endpoints.ACTIVITY_CODES)}
    data = request_json(endpoints.WELFARE_STATUS_PATH, method="POST", body=payload,
                        headers=endpoints.auth_headers(token),
                        account_id=account_id, realm=realm)
    body = data.get("data")
    if isinstance(body, list):
        return [row for row in body if isinstance(row, dict)]
    if not data.get("success", True):
        raise UpstreamError(str(data.get("message") or "活动状态查询失败"),
                            status=200, kind="upstream_error",
                            code=str(data.get("code") or ""),
                            detail=json.dumps(data, ensure_ascii=False)[:400])
    return []


def welfare_balance(token: str, *, query_status: str = "VALID", codes=None,
                    realm: str = "", account_id: int = 0) -> list[dict]:
    """活动发放明细（每个活动一条：发放量 / 剩余量 / 到期时间）。"""
    payload = {"queryStatus": str(query_status or "VALID")}
    if codes:
        payload["activityCodes"] = list(codes)
    data = request_json(endpoints.WELFARE_BALANCE_PATH, method="POST", body=payload,
                        headers=endpoints.auth_headers(token),
                        account_id=account_id, realm=realm)
    body = data.get("data")
    if isinstance(body, list):
        return [row for row in body if isinstance(row, dict)]
    return []


def welfare_claim(token: str, activity_code: str, *, realm: str = "",
                  account_id: int = 0) -> dict:
    """领取一档活动。

    **不把 `400002 已领取` 当失败**：它是幂等的正常态，定时任务每天都会
    撞到它。返回 `{"ok": True, "code": 400002, "already": True}`。
    """
    data = request_json(endpoints.WELFARE_CLAIM_PATH, method="POST",
                        body={"activityCode": str(activity_code)},
                        headers=endpoints.auth_headers(token),
                        account_id=account_id, realm=realm)
    success = bool(data.get("success"))
    code = data.get("code")
    if success:
        return {"ok": True, "code": code, "already": False,
                "activity_code": str(activity_code),
                "data": data.get("data") or {}, "message": str(data.get("message") or "")}
    hint = endpoints.WELFARE_CODE_HINTS.get(str(code or ""), {})
    if hint.get("ok"):
        return {"ok": True, "code": code, "already": True,
                "activity_code": str(activity_code), "data": {},
                "message": hint.get("reason") or str(data.get("message") or "")}
    # 业务失败但 HTTP 是 200：不要抛（否则整批任务被一条「已领完」打断）
    return {"ok": False, "code": code, "already": False,
            "activity_code": str(activity_code), "data": {},
            "message": hint.get("reason") or str(data.get("message") or "领取失败")}


# ---------------------------------------------------------------------------
# 对话面
# ---------------------------------------------------------------------------
def chat_completions(token: str, body: dict, *, pkg: str = "", realm: str = "",
                     account_id: int = 0, timeout: float = CHAT_TIMEOUT) -> dict:
    """非流式对话。上游就是 OpenAI 协议，**请求体直传**。"""
    payload = dict(body)
    payload["stream"] = False
    headers = endpoints.chat_headers(token, pkg=pkg)
    return request_json(endpoints.CHAT_PATH, method="POST", body=payload,
                        headers=headers, timeout=timeout, account_id=account_id,
                        chat=True, realm=realm)


def chat_stream(token: str, body: dict, *, pkg: str = "", realm: str = "",
                account_id: int = 0, stats: dict | None = None,
                timeout: float = CHAT_TIMEOUT):
    """流式对话：逐个 yield 上游 chunk（dict），末尾不 yield `[DONE]`。

    `stats` 会被填 `ttfb_ms` / `total_ms` / `chunks`（记账与面板用）。
    调用方负责在 finally 里 `close()` —— 这里返回的是生成器，但底层
    `http_response` 由生成器自己持有，`gen.close()` 会触发 finally 收尾。
    """
    payload = dict(body)
    payload["stream"] = True
    options = payload.get("stream_options")
    if not isinstance(options, dict) or not options.get("include_usage"):
        # 不带 `include_usage` 上游不发 usage 尾帧 → 账本只能记 0 token
        payload["stream_options"] = {"include_usage": True}
    headers = endpoints.chat_headers(token, pkg=pkg)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(endpoints.url_of(endpoints.CHAT_PATH, realm),
                                    data=data, method="POST")
    for key, value in headers.items():
        request.add_header(str(key), str(value))
    started = time.perf_counter()
    state = stats if stats is not None else {}

    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        payload_text = ""
        try:
            payload_text = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            payload_text = ""
        error = _to_error(exc.code, payload_text, chat=True)
        note_sentinel(account_id, error.kind, code=error.code,
                      status=exc.code, detail=error.detail)
        raise error from exc
    except Exception as exc:  # noqa: BLE001
        note_sentinel(account_id, "network", detail=str(exc)[:200])
        raise UpstreamError("网络失败：%s" % str(exc)[:160], status=0,
                            kind="network", detail=str(exc)[:300]) from exc

    def _iterate():
        chunks = 0
        try:
            while True:
                line = response.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text or text.startswith(":"):
                    continue
                if text.startswith("data:"):
                    text = text[5:].strip()
                if not text or text == "[DONE]":
                    continue
                try:
                    chunk = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                chunks += 1
                if chunks == 1:
                    state["ttfb_ms"] = int((time.perf_counter() - started) * 1000)
                error = _inband_error(chunk)
                if error is not None:
                    raise error
                yield chunk
        except UpstreamError:
            raise
        except Exception as exc:  # noqa: BLE001 - 读流中途断开
            raise UpstreamError("流读取中断：%s" % str(exc)[:160], status=0,
                                kind="network", detail=str(exc)[:300]) from exc
        finally:
            state["chunks"] = chunks
            state["total_ms"] = int((time.perf_counter() - started) * 1000)
            try:
                response.close()
            except Exception:  # noqa: BLE001
                pass

    return _iterate()


def _inband_error(chunk: dict) -> UpstreamError | None:
    """识别「HTTP 200 里包着的错误帧」。

    正常 chunk 一定带非空 `choices`；没有 `choices` 又有 `error` 的，
    就是上游把错误塞进流里了。原样透传给客户端只会得到
    「Stream ended without finish_reason」+ 无限重试。
    """
    if not isinstance(chunk, dict) or chunk.get("choices"):
        return None
    error = chunk.get("error")
    if isinstance(error, dict):
        code = str(error.get("code") or "")
        message = str(error.get("message") or "")
        return UpstreamError(message or "上游在流内返回错误", status=200,
                             code=code, kind=classify(200, code, message, chat=True),
                             detail=json.dumps(chunk, ensure_ascii=False)[:400])
    if isinstance(error, str) and error:
        return UpstreamError(error[:200], status=200, kind="upstream_error",
                             detail=json.dumps(chunk, ensure_ascii=False)[:400])
    return None


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _as_int(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def pkg_candidates(model: str, catalog: dict | None, *, default: str = "") -> list[str]:
    """该模型该按什么顺序试 `pkg-types`。

    `catalog` 是 `{模型名: pkgTypes}`（来自 `fetch_model_list`）。顺序规则：

      1. 环境变量覆盖（`ADMIN_MOBILECLAW_PKG`）—— 只有这一个
      2. 目录里这个模型的 `pkgTypes` 中与账号档位相同的那一个
      3. 目录里这个模型的第一个 `pkgTypes`
      4. 账号档位 / `FREE` 兜底

    去重保序，至少返回一项。
    """
    ordered: list[str] = []
    override = (os.getenv(endpoints.PKG_ENV) or "").strip()
    if override:
        # 运维填了就用他填的，不再猜（排障时最怕「我明明指定了却还按目录选」）
        return [override]
    account_pkg = (default or "").strip()
    listed = []
    if isinstance(catalog, dict):
        value = catalog.get(model) or catalog.get(model.split("/")[-1])
        if isinstance(value, (list, tuple)):
            listed = [str(item) for item in value if item]
    if account_pkg and account_pkg in listed:
        ordered.append(account_pkg)
    for pkg in listed:
        if pkg not in ordered:
            ordered.append(pkg)
    for pkg in (account_pkg, endpoints.DEFAULT_PKG):
        if pkg and pkg not in ordered:
            ordered.append(pkg)
    return ordered or [endpoints.DEFAULT_PKG]
