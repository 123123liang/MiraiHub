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
import urllib.error
import urllib.request

BASE = "https://api.xingchiapi.com"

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


def list_models(key: str, *, timeout: float = 30.0) -> list[dict]:
    req = urllib.request.Request(BASE + "/v1/models", method="GET")
    req.add_header("Authorization", "Bearer " + key)
    for k, v in CODEX_HEADERS.items():
        req.add_header(k, v)
    try:
        with _opener().open(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        return payload.get("data") or []
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        raise UpstreamError(exc.code, raw, url=BASE + "/v1/models") from None
