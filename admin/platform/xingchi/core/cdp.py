"""极简 Chrome DevTools Protocol 客户端（标准库实现，零第三方依赖）。

## 用途

只做「驱动浏览器建一个号」需要的那几条命令：

    Target   createBrowserContext / createTarget / disposeBrowserContext
    Runtime  Runtime.evaluate          （跑 JS：查元素、填表、读 storage）
    Page     Page.navigate / enable
    Input    Input.dispatchMouseEvent  （真实鼠标，Turnstile 只认这个）

## 为什么每个号都要独立 browser context

`PUT /json/new` 建出来的标签页和已有标签**共享同一份 cookie / localStorage**。
上一个号注册成功后站点记住了登录态，再访问 `/register` 会直接跳 dashboard，
根本看不到 Turnstile。

所以这里走 `Target.createBrowserContext` 开一个隔离上下文（等价于无痕窗口），
用完 `disposeBrowserContext` 连 cookie 一起扔掉 —— 这正是 Playwright
`browser.new_context()` 在做的事。

## 为什么不用 Playwright

引入 playwright 只为了当个 CDP 客户端，却要给主仓加几十 MB 依赖。
它那套 locator / 等待 / 重试，本质就是在这几条命令上套一层；建号流程只有
固定几步，自己写反而更好控：

  · 等元素   = 轮询 `Runtime.evaluate` 查 `document.querySelector(...)`
  · 填表单   = 赋值 + 派发 `input` 事件（Vue 的 v-model 靠这个同步）
  · 点按钮   = `element.click()`（不需要真实鼠标）
  · 点人机验证 = **必须** `Input.dispatchMouseEvent`（合成 click 骗不过 Turnstile）
"""
from __future__ import annotations

import json
import logging
import time
import urllib.parse
import urllib.request

from admin.platform.xingchi.core.ws import WebSocket, WebSocketError

logger = logging.getLogger("admin.platform.xingchi.cdp")

__all__ = ["CDPPage", "CDPError", "list_targets"]


class CDPError(RuntimeError):
    pass


def _http_json(port: int, path: str, method: str = "GET", timeout: float = 15.0) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    try:
        return json.loads(raw or "{}")
    except Exception as exc:  # noqa: BLE001
        raise CDPError(f"{path} 返回的不是 JSON：{raw[:200]}") from exc


def list_targets(port: int) -> list[dict]:
    try:
        data = _http_json(port, "/json/list")
        return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


class _Session:
    """一条 CDP WebSocket 会话：发命令、按 id 等响应，中间收到的事件直接丢。"""

    def __init__(self, ws_url: str, *, timeout: float = 30.0):
        self._ws = WebSocket(ws_url, timeout=timeout)
        self._next_id = 0
        self._timeout = timeout
        self.closed = False

    def send(self, method: str, params: dict | None = None, *, timeout: float | None = None):
        if self.closed or self._ws is None:
            raise CDPError("会话已关闭")
        self._next_id += 1
        msg_id = self._next_id
        payload = {"id": msg_id, "method": method}
        if params:
            payload["params"] = params
        self._ws.send(json.dumps(payload, ensure_ascii=False))
        deadline = time.time() + (timeout or self._timeout)
        while True:
            if time.time() > deadline:
                raise CDPError(f"{method} 超时")
            try:
                item = json.loads(self._ws.recv())
            except WebSocketError as exc:
                raise CDPError(f"{method} 期间连接断开：{exc}") from exc
            if item.get("id") != msg_id:
                continue  # 事件，忽略
            if "error" in item:
                err = item["error"]
                raise CDPError(f"{method} 失败：{err.get('message') or err}")
            return item.get("result") or {}

    def close(self) -> None:
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:  # noqa: BLE001
                pass
            self._ws = None
        self.closed = True


class CDPPage:
    """一个隔离 browser context 里的标签页。

    `with CDPPage(port) as page:` —— 退出时关标签页 + 销毁 context。
    """

    def __init__(self, port: int, *, timeout: float = 30.0, start_url: str = "about:blank"):
        self.port = port
        self.timeout = timeout
        self.target_id = ""
        self.context_id = ""
        self._browser: _Session | None = None
        self._page: _Session | None = None

        version = _http_json(port, "/json/version")
        browser_ws = str(version.get("webSocketDebuggerUrl") or "")
        if not browser_ws:
            raise CDPError(f"/json/version 没有 webSocketDebuggerUrl：{version}")
        self._browser = _Session(browser_ws, timeout=timeout)

        created = self._browser.send("Target.createBrowserContext", {
            "disposeOnDetach": False,
        })
        self.context_id = str(created.get("browserContextId") or "")
        if not self.context_id:
            raise CDPError(f"创建隔离上下文失败：{created}")

        target = self._browser.send("Target.createTarget", {
            "url": start_url,
            "browserContextId": self.context_id,
        })
        self.target_id = str(target.get("targetId") or "")
        if not self.target_id:
            self.close()
            raise CDPError(f"创建标签页失败：{target}")

        self._page = _Session(f"ws://127.0.0.1:{port}/devtools/page/{self.target_id}",
                              timeout=timeout)
        self.send("Page.enable")
        self.send("Runtime.enable")

    # ---- 页面级 ----
    def send(self, method: str, params: dict | None = None, *, timeout: float | None = None):
        if self._page is None:
            raise CDPError("会话已关闭")
        return self._page.send(method, params, timeout=timeout)

    def evaluate(self, expression: str, *, timeout: float | None = None,
                 execution_context_id: int | None = None):
        """跑一段 JS，返回可 JSON 序列化的结果。"""
        params = {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
        }
        if execution_context_id is not None:
            params["contextId"] = execution_context_id
        result = self.send("Runtime.evaluate", params, timeout=timeout)
        if result.get("exceptionDetails"):
            detail = result["exceptionDetails"]
            text = (detail.get("exception") or {}).get("description") or detail.get("text")
            raise CDPError(f"JS 执行出错：{text}")
        return (result.get("result") or {}).get("value")

    # ---- 页面动作 ----
    def navigate(self, url: str, *, wait: float = 0.0) -> None:
        self.send("Page.navigate", {"url": url})
        if wait:
            time.sleep(wait)

    def wait_for(self, js_condition: str, *, timeout: float = 15.0, interval: float = 0.25) -> bool:
        """轮询一段返回真值的 JS，直到为真或超时。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.evaluate(f"!!({js_condition})"):
                    return True
            except CDPError:
                pass
            time.sleep(interval)
        return False

    def title(self) -> str:
        try:
            return str(self.evaluate("document.title") or "")
        except CDPError:
            return ""

    def box_of(self, selector: str) -> dict | None:
        """元素在视口内的位置（点它需要的坐标）。"""
        return self.evaluate(
            "(() => { const el = document.querySelector(%s);"
            " if (!el) return null; const r = el.getBoundingClientRect();"
            " return {x: r.x, y: r.y, width: r.width, height: r.height}; })()"
            % json.dumps(selector)
        )

    def mouse_click(self, x: float, y: float) -> None:
        """真实鼠标点击。Turnstile 只认这个 —— `element.click()` 骗不过它。"""
        self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        time.sleep(0.05)
        self.send("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1,
        })
        time.sleep(0.05)
        self.send("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1,
        })

    def mouse_glide(self, from_x: float, from_y: float, to_x: float, to_y: float,
                    steps: int = 12) -> None:
        """分几步移动过去，模拟人的轨迹（一步跳到目标在行为分析里太扎眼）。"""
        for i in range(1, steps + 1):
            x = from_x + (to_x - from_x) * i / steps
            y = from_y + (to_y - from_y) * i / steps
            self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
            time.sleep(0.02)

    # ---- 生命周期 ----
    def disconnect(self) -> None:
        """Detach CDP sockets while leaving the visible target/context alive."""
        for session in (self._page, self._browser):
            if session is not None:
                session.close()
        self._page = self._browser = None

    def close(self) -> None:
        if self._page is not None:
            try:
                self._page.send("Page.close", timeout=3.0)
            except Exception:  # noqa: BLE001
                pass
            self._page.close()
            self._page = None
        if self._browser is not None:
            if self.context_id:
                try:
                    self._browser.send("Target.disposeBrowserContext",
                                       {"browserContextId": self.context_id}, timeout=5.0)
                except Exception:  # noqa: BLE001
                    pass
                self.context_id = ""
            elif self.target_id:
                try:
                    self._browser.send("Target.closeTarget", {"targetId": self.target_id},
                                       timeout=5.0)
                except Exception:  # noqa: BLE001
                    pass
            self._browser.close()
            self._browser = None
        self.target_id = ""

    def __enter__(self) -> "CDPPage":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
