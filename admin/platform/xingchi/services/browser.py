"""星驰批量建号的浏览器侧。

## 为什么非得用浏览器

站点的注册/登录都要过 Cloudflare Turnstile。实测：任何由 Playwright
`launch()` 出来的实例都带 `navigator.webdriver = true`，点完复选框会一直
转圈再重置，永远拿不到 token。**只有「正常启动」的浏览器 + CDP 附加**才过。

所以这里的工作流是：

    找可执行文件 → 起 Xvfb（仅 Linux 无 DISPLAY）→ 起 Chromium（带调试端口）
    → Playwright `connect_over_cdp` 附加 → 点 Turnstile → 填表 → 提交

## 跨平台

可执行文件按以下顺序探测，任何一步命中就用：

    XINGCHI_BROWSER 环境变量
    chromium / chromium-browser / google-chrome / google-chrome-stable
    Windows: msedge.exe / chrome.exe（Program Files 两个位宽都查）

Linux 上如果没有 `DISPLAY`，会自己起一个 Xvfb 虚拟显示 —— headless 模式
过不了 Turnstile，必须有「真实窗口」。
"""
from __future__ import annotations

import json
import logging
import os
import platform
import random
import shutil
import socket
import subprocess
import time
import urllib.request

logger = logging.getLogger("admin.platform.xingchi.browser")

#: 建号时等的上限（秒）。Turnstile 正常 1-3 秒出 token；拿不到就重新点，
#: 不要一次死等 25 秒 —— 实测「3 次 × 25 秒」最坏要 75 秒，而真正成功多半在第 1 次。
TURNSTILE_WAIT_S = 8.0
#: 单次点击后最多重试几次（5 × 8 秒 = 最坏 40 秒，正常 1-3 秒就出）
TURNSTILE_CLICKS = 5
#: 轮询 token 的间隔（秒）。1 秒粒度会让「1 秒就出」的情况白等半秒以上。
TURNSTILE_POLL_S = 0.35
#: 单个账号从打开页面到提交完成的硬上限
REGISTER_TIMEOUT_S = 120.0

_UA_LINUX = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _which(*names: str) -> str:
    for name in names:
        hit = shutil.which(name)
        if hit:
            return hit
    return ""


def find_browser() -> str:
    """按优先级找一个 Chromium 系可执行文件。找不到返回空串。"""
    env = (os.environ.get("XINGCHI_BROWSER") or "").strip()
    if env and os.path.exists(env):
        return env
    if env:
        hit = shutil.which(env)
        if hit:
            return hit

    names = ["chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome"]
    hit = _which(*names)
    if hit:
        return hit

    if platform.system() == "Windows":
        for base in (os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                     os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                     os.environ.get("LOCALAPPDATA", "")):
            if not base:
                continue
            for rel in (r"Microsoft\Edge\Application\msedge.exe",
                        r"Google\Chrome\Application\chrome.exe"):
                path = os.path.join(base, rel)
                if os.path.exists(path):
                    return path
    return ""


def _port_open(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.6):
            return True
    except OSError:
        return False


def _cdp_ready(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def _wait(predicate, timeout: float, step: float = 0.5) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


class BrowserHost:
    """托管一个常驻的 Chromium（+ Linux 下的 Xvfb），对外暴露 CDP 端点。"""

    def __init__(self, *, port: int | None = None, profile_dir: str | None = None):
        self.port = int(port or os.environ.get("XINGCHI_CDP_PORT") or 9333)
        self.profile_dir = profile_dir or os.environ.get("XINGCHI_PROFILE_DIR") or "/tmp/xingchi-chromium-profile"
        self.binary = find_browser()
        self._proc: subprocess.Popen | None = None
        self._xvfb: subprocess.Popen | None = None
        self._display: str | None = None

    # ---- 状态 ----
    @property
    def cdp_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def status(self) -> dict:
        return {
            "binary": self.binary or "未找到",
            "platform": platform.system(),
            "cdp_port": self.port,
            "cdp_ready": _cdp_ready(self.port),
            "display": self._display or os.environ.get("DISPLAY") or "",
            "profile_dir": self.profile_dir,
        }

    # ---- 生命周期 ----
    def ensure(self) -> dict:
        """确保 CDP 端点可用；必要时拉起 Xvfb 与 Chromium。"""
        if _cdp_ready(self.port):
            return self.status()
        if not self.binary:
            raise RuntimeError(
                "找不到 Chromium 系浏览器。安装 chromium / google-chrome，"
                "或设置环境变量 XINGCHI_BROWSER 指向可执行文件。")

        self._start_display()
        self._start_browser()
        if not _wait(lambda: _cdp_ready(self.port), 30):
            raise RuntimeError(
                f"Chromium 已启动但 {self.port} 端口的 CDP 未就绪，"
                f"检查 DISPLAY={self._display or os.environ.get('DISPLAY')} 与 --no-sandbox")
        return self.status()

    def _start_display(self) -> None:
        """Linux 无 DISPLAY 时起一个 Xvfb —— headless 过不了 Turnstile。"""
        if os.environ.get("DISPLAY") or platform.system() != "Linux":
            return
        xvfb = shutil.which("Xvfb")
        if not xvfb:
            raise RuntimeError("Linux 上没有 Xvfb：Turnstile 需要真实窗口。"
                               "请安装 xvfb，或设置 DISPLAY 指向已有的 X 服务。")
        for num in range(99, 110):
            if os.path.exists(f"/tmp/.X{num}-lock"):
                continue
            proc = subprocess.Popen(
                [xvfb, f":{num}", "-screen", "0", "1366x900x24", "-nolisten", "tcp"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1.5)
            if proc.poll() is None:
                self._xvfb = proc
                self._display = f":{num}"
                os.environ["DISPLAY"] = self._display
                logger.info("星驰建号：已启动 Xvfb %s", self._display)
                return
        raise RuntimeError("Xvfb 启动失败（:99~:109 都不可用）")

    def _start_browser(self) -> None:
        os.makedirs(self.profile_dir, exist_ok=True)
        # 上次进程被 kill 后 Singleton* 会留在 profile 里，新实例会直接退出、
        # 表现为「Chromium 已启动但 CDP 未就绪」。启动前清掉。
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            stale = os.path.join(self.profile_dir, name)
            try:
                if os.path.islink(stale) or os.path.exists(stale):
                    os.unlink(stale)
            except OSError:
                pass
        args = [
            self.binary,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1366,900",
            "about:blank",
        ]
        if platform.system() == "Linux":
            # 容器里没 CAP_SYS_ADMIN，沙箱起不来；/dev/shm 通常只有 64MB
            args += ["--no-sandbox", "--disable-dev-shm-usage"]
        env = dict(os.environ)
        if self._display:
            env["DISPLAY"] = self._display
        # 输出落到文件：起不来时（profile 锁、缺库、DISPLAY 错）才有据可查，
        # 丢 DEVNULL 的话只能看到「CDP 未就绪」这一句。
        log_path = os.environ.get("XINGCHI_CHROMIUM_LOG") or "/tmp/xingchi-chromium.log"
        try:
            log = open(log_path, "ab", buffering=0)
        except OSError:
            log = subprocess.DEVNULL  # type: ignore[assignment]
        self._proc = subprocess.Popen(args, stdout=log, stderr=log, env=env)
        logger.info("星驰建号：已启动浏览器 %s（CDP %s，日志 %s）", self.binary, self.port, log_path)

    def shutdown(self) -> None:
        for proc in (self._proc, self._xvfb):
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
        self._proc = self._xvfb = None


# ---------------------------------------------------------------------------
# 建号动作
# ---------------------------------------------------------------------------
def _pass_turnstile(page, *, clicks: int = TURNSTILE_CLICKS) -> str:
    box = page.locator('[data-testid="registration-turnstile"]').bounding_box()
    if not box:
        raise RuntimeError("页面上没有 Turnstile 容器（站点改版？）")
    token_of = lambda: page.evaluate(  # noqa: E731
        "() => { const el = document.querySelector('input[name=\"cf-turnstile-response\"]');"
        " return el ? el.value : null; }")
    got = token_of()
    if got:
        return got
    for _ in range(clicks):
        cx, cy = box["x"] + 28, box["y"] + box["height"] / 2
        page.mouse.move(cx - 40, cy - 20, steps=8)
        page.mouse.move(cx, cy, steps=18)
        time.sleep(0.25 + random.random() * 0.25)
        page.mouse.click(cx, cy)
        deadline = time.time() + TURNSTILE_WAIT_S
        while time.time() < deadline:
            got = token_of()
            if got:
                return got
            time.sleep(TURNSTILE_POLL_S)
    raise RuntimeError(f"Turnstile {clicks} 次点击都没拿到 token")


def _random_email(digits: int = 10, suffix: str = "@qq.com") -> str:
    return "".join(random.choice("0123456789") for _ in range(digits)) + suffix


def _random_password() -> str:
    body = "".join(random.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(8))
    return f"Xc{body}!{random.randint(10, 99)}"


def _wait_turnstile(page, timeout_s: float = 25.0) -> bool:
    """等 Turnstile 容器出现。容器不在 = 页面没真正加载（被 CF 拦 / 白屏 / 超时）。"""
    try:
        page.wait_for_selector('[data-testid="registration-turnstile"]', timeout=int(timeout_s * 1000))
        return True
    except Exception:  # noqa: BLE001
        return False


def register_one(page, *, email: str | None = None, password: str | None = None,
                 timeout_s: float = REGISTER_TIMEOUT_S) -> dict:
    """在已附加的 page 上注册一个账号，返回 email / password / token。"""
    email = email or _random_email()
    password = password or _random_password()

    # 打开注册页并等 Turnstile 容器真的渲染出来。容器等不到说明这一跳没成，
    # 大概率是 CF 挑战页 / 白屏 —— 重载一次再试，比直接 30 秒硬等超时要快得多。
    # 不再固定 sleep(2)：容器选择器自己会轮询，省掉每次白等 2 秒。
    loaded = False
    for attempt in range(3):
        page.goto("https://xingchiapi.com/register", wait_until="domcontentloaded",
                  timeout=int(timeout_s * 1000))
        if _wait_turnstile(page, 15.0 if attempt == 0 else 10.0):
            loaded = True
            break
        time.sleep(0.8)
        logger.info("星驰建号：第 %d 次打开注册页没看到 Turnstile 容器，重试", attempt + 1)
    if not loaded:
        title = ""
        try:
            title = page.title()
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"注册页没有渲染出 Turnstile（当前标题：{title or '未知'}）")

    _pass_turnstile(page)

    inputs = page.locator("input")
    inputs.nth(0).fill(email)
    inputs.nth(1).fill(password)
    inputs.nth(2).fill(password)
    # 按钮文案随浏览器语言变（中文「创建账户」/ 英文「Create Account」），
    # 服务器上 Chromium 默认 en-US，所以不能用单一中文串定位。
    import re as _re

    submit = page.locator("button", has_text=_re.compile(
        r"创建账户|创建帐户|Create Account|Create account|Sign up|注册"))
    submit.first.click()

    # 先读一次再等：命中时省掉一整轮 sleep。
    deadline = time.time() + 12
    ls: dict = {}
    while time.time() < deadline:
        ls = page.evaluate("() => { const o={}; for (let i=0;i<localStorage.length;i++)"
                           "{ const k=localStorage.key(i); o[k]=localStorage.getItem(k);} return o; }")
        if ls.get("auth_token"):
            break
        time.sleep(0.25)

    if not ls.get("auth_token"):
        body = page.evaluate("() => document.body.innerText.slice(0,300)")
        raise RuntimeError(f"注册未成功（{page.url}）：{str(body)[:160]}")

    user = {}
    try:
        user = json.loads(ls.get("auth_user") or "{}")
    except Exception:  # noqa: BLE001
        pass
    return {
        "email": email,
        "password": password,
        "auth_token": ls.get("auth_token"),
        "refresh_token": ls.get("refresh_token"),
        "user_id": user.get("id"),
        "balance": user.get("balance"),
    }
