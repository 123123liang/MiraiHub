"""星驰公益站（xingchiapi.com）上游客户端。

## 与其它平台的差别

1. **鉴权就是 Bearer key**（`sk-...`），不是设备码/扫码。
2. **站点已停用 `/v1/chat/completions`**，只放 `/v1/responses`；
   用 chat 会收到 `chat_completions_disabled`（400）。
3. **有客户端指纹校验**：不带 Codex CLI 的 UA / originator，`/v1/responses`
   会走另一条降级链路（甚至 403 `client_not_allowed`）。
4. 每个 key 绑定一个分组（`group_id`），分组决定能看到哪些模型。

## 为什么用 urllib 而不是 httpx

与 marvis 网关保持一致：`admin.server` 是单进程单 worker 的 uvicorn，
同步上游调用必须 `to_thread` 丢进工作线程，否则一条慢响应会把全网关钉住。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from urllib.parse import quote

BASE = "https://api.xingchiapi.com"

#: Codex 的模型目录接口要带 `client_version`；不带时 `/v1/models` 只回
#: `id` / `display_name`，上下文与思考档位不会出现。
#:
#: 目录里的关键字段：`context_window`、`max_context_window`、
#: `effective_context_window_percent`、`supported_reasoning_levels`、
#: `default_reasoning_level`。
#: 其中 `ultra` 是 Codex 客户端自己的档位，上游只认到 `max`，所以不对外公布。
CODEX_CLIENT_VERSION = (os.getenv("XINGCHI_CODEX_CLIENT_VERSION") or "0.171.0").strip()

#: 目录里不公布输出上限的模型，用厂商模型页的公开值补。
MODEL_MAX_OUTPUT = {
    "gpt-6.1-sol": 128_000,
}

#: 上游真正接受的思考档位（`ultra` 只存在于 Codex 客户端，发出去前会映射到 `max`）。
_UPSTREAM_EFFORTS = ("low", "medium", "high", "xhigh", "max")


#: 站点认这个指纹；换成普通 UA 会被 `client_not_allowed` 拦掉。
CODEX_UA = "codex_cli_rs/0.60.0 (Windows 10.0.26200; x86_64) vscode"
CODEX_HEADERS = {
    "User-Agent": CODEX_UA,
    "originator": "codex_cli_rs",
}


class UpstreamError(Exception):
    """上游明确返回的错误（带状态码与响应体）。"""

    def __init__(self, status: int, body: str, *, url: str = ""):
        super().__init__(f"upstream {status}: {body[:200]}")
        self.status = status
        self.body = body
        self.url = url

    def json(self) -> dict:
        try:
            return json.loads(self.body)
        except Exception:  # noqa: BLE001
            return {}


def _opener() -> urllib.request.OpenerDirector:
    # 显式空 ProxyHandler：容器里可能有 http_proxy，走上游会绕丢。
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def open_stream(path: str, body: dict, key: str, *, timeout: float = 600.0):
    """发起流式请求，返回原始 HTTPResponse（调用方负责关闭）。"""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, method="POST")
    req.add_header("Authorization", "Bearer " + key)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "text/event-stream")
    for k, v in CODEX_HEADERS.items():
        req.add_header(k, v)
    try:
        resp = _opener().open(req, timeout=timeout)
        return resp
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        raise UpstreamError(exc.code, raw, url=BASE + path) from None


def post_json(path: str, body: dict, key: str, *, timeout: float = 120.0) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, method="POST")
    req.add_header("Authorization", "Bearer " + key)
    req.add_header("Content-Type", "application/json")
    for k, v in CODEX_HEADERS.items():
        req.add_header(k, v)
    try:
        with _opener().open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        raise UpstreamError(exc.code, raw, url=BASE + path) from None


def _get_json(path: str, key: str, *, timeout: float = 30.0) -> dict:
    """带 Codex 指纹的 GET，返回解析后的 JSON 对象。"""
    req = urllib.request.Request(BASE + path, method="GET")
    req.add_header("Authorization", "Bearer " + key)
    req.add_header("Accept", "application/json")
    for k, v in CODEX_HEADERS.items():
        req.add_header(k, v)
    try:
        with _opener().open(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        return payload if isinstance(payload, dict) else {}
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        raise UpstreamError(exc.code, raw, url=BASE + path) from None


def catalog_models(payload: dict) -> list[dict]:
    """Codex 目录 → 标准 `/v1/models` 行，并把能力字段压成 model_configs 认的键。

    **不直接透传 65 KB 的 `model_messages`**：那是 Codex 的提示词工程，
    对网关客户端没有意义。只保留上下文、模态、工具、思考档位。
    """
    rows: list[dict] = []
    for item in payload.get("models") or []:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or item.get("id") or "").strip()
        if not slug:
            continue
        display = str(item.get("display_name") or slug).strip() or slug
        ctx = item.get("context_window")
        max_ctx = item.get("max_context_window")
        try:
            ctx = int(ctx or 0)
        except (TypeError, ValueError):
            ctx = 0
        try:
            max_ctx = int(max_ctx or 0)
        except (TypeError, ValueError):
            max_ctx = 0
        modalities = [str(x).strip().lower() for x in (item.get("input_modalities") or [])
                      if str(x).strip()]
        efforts: list[str] = []
        for level in item.get("supported_reasoning_levels") or []:
            effort = (str(level.get("effort") or "") if isinstance(level, dict)
                      else str(level or "")).strip().lower()
            if effort in _UPSTREAM_EFFORTS and effort not in efforts:
                efforts.append(effort)
        # 统一按由低到高的顺序输出，前端/客户端的选择器才稳定。
        efforts = [level for level in _UPSTREAM_EFFORTS if level in efforts]

        row: dict = {
            "id": slug,
            "object": "model",
            "created": int(item.get("created") or 0),
            "owned_by": "openai",
            "name": display,
            "display_name": display,
            "description": str(item.get("description") or ""),
            "inputModalities": modalities,
            "supportsImages": "image" in modalities,
            "supportsToolCall": True,
        }
        if ctx:
            row["contextWindow"] = ctx
            row["maxInputTokens"] = ctx
        if max_ctx:
            # 仅作审计/展示：真正对客户端公布的窗口是 context_window。
            row["maxContextWindow"] = max_ctx
        output = int(MODEL_MAX_OUTPUT.get(slug.lower()) or 0)
        if output:
            row["maxTokens"] = output
            row["maxOutputTokens"] = output
        if efforts:
            row["supportsReasoning"] = True
            row["onlyReasoning"] = True
            row["reasoning"] = {
                "supportedEfforts": efforts,
                # 网关默认给最高档；上游目录自己的默认值在 upstreamDefaultEffort 里。
                "defaultEffort": efforts[-1],
                "upstreamDefaultEffort": str(item.get("default_reasoning_level") or ""),
                "canDisableThinking": False,
            }
        rows.append(row)
    return rows


def list_models(key: str, *, timeout: float = 30.0) -> list[dict]:
    """模型清单。优先读 Codex 目录（带上下文/思考档位），失败再退回普通接口。"""
    payload: dict = {}
    if CODEX_CLIENT_VERSION:
        try:
            payload = _get_json(
                "/v1/models?client_version=" + quote(CODEX_CLIENT_VERSION),
                key, timeout=timeout,
            )
        except UpstreamError as exc:
            if exc.status not in (400, 404, 405, 422):
                raise
            payload = {}
    if isinstance(payload.get("models"), list):
        return catalog_models(payload)
    plain = payload if isinstance(payload.get("data"), list) else _get_json(
        "/v1/models", key, timeout=timeout)
    return plain.get("data") or []
