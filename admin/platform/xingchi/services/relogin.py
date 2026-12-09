"""凭证失效后的自动重登（每号持久 profile、两次、10~30 秒、并发 1）。

* 只在服务启动时拉起一个 worker；`request()` 只排队，不创建线程；
* 每号一个持久 profile（保留 cf_clearance/历史），登录前只清 localStorage，不删 profile；
* 明确密码错误/封禁/USER_INACTIVE 才算"凭证失效"；CF/网络/超时算"暂未成功"，稍后重试；
* 重登期间 `accounts.auth_pending` 让该号不接单，请求走别的号。
"""
from __future__ import annotations

import json
import logging
import os
import random
import threading
import time
from pathlib import Path

from admin.db import SessionLocal
from admin.models import Account

from admin.platform.xingchi.core import client as xclient
from admin.platform.xingchi.core.cdp import CDPPage
from admin.platform.xingchi.services import accounts as xaccounts
from admin.platform.xingchi.services import browser as xbrowser
from admin.platform.xingchi.services import login_capture as xlogin

logger = logging.getLogger("admin.platform.xingchi.relogin")

LOGIN_URL = "https://xingchiapi.com/login"
ATTEMPTS_MAX = 2
RETRY_MIN_SECONDS = 10.0
RETRY_MAX_SECONDS = 30.0
TRANSIENT_RETRY_SECONDS = 300.0
TOKEN_WAIT_SECONDS = 60.0

_LOCK = threading.Lock()
_QUEUE: dict[int, float] = {}       # account_id -> 下次尝试的 monotonic
_ATTEMPTS: dict[int, int] = {}
_STOP: threading.Event | None = None
_THREAD: threading.Thread | None = None


def _profile_dir(account_id: int) -> Path:
    root = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or ".")
    return root / "WorkBuddy2API" / "xingchi-relogin" / str(int(account_id))


def request(account_id: int, *, reason: str = "auth_invalid") -> bool:
    """登记一个待重登的号；重复登记不会排队多次。"""
    aid = int(account_id)
    xaccounts.mark_auth_pending(aid)
    with _LOCK:
        first = aid not in _QUEUE
        _QUEUE.setdefault(aid, time.monotonic())
    if first:
        logger.info("星驰凭证失效待重登：account=%s reason=%s", aid, reason)
    return True


def pending_ids() -> list[int]:
    with _LOCK:
        return sorted(_QUEUE)


def clear(account_id: int) -> None:
    with _LOCK:
        _QUEUE.pop(int(account_id), None)
        _ATTEMPTS.pop(int(account_id), None)
    xaccounts.clear_auth_pending(int(account_id))


def start() -> bool:
    global _STOP, _THREAD
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return False
        stop = threading.Event()
        thread = threading.Thread(target=_loop, args=(stop,),
                                  name="xingchi-relogin", daemon=True)
        _STOP, _THREAD = stop, thread
        thread.start()
        return True


def stop(timeout: float = 1.0) -> None:
    global _STOP, _THREAD
    with _LOCK:
        stop, thread = _STOP, _THREAD
        _STOP, _THREAD = None, None
    if stop is not None:
        stop.set()
    if thread is not None and thread.is_alive():
        thread.join(max(0.0, float(timeout)))


def _loop(stop: threading.Event) -> None:
    while not stop.is_set():
        due = None
        with _LOCK:
            now = time.monotonic()
            candidates = [(at, aid) for aid, at in _QUEUE.items() if at <= now]
            if candidates:
                candidates.sort()
                due = candidates[0][1]
        if due is None:
            stop.wait(1.0)
            continue
        try:
            _attempt(due)
        except Exception:  # noqa: BLE001 - 单号失败不能拖垮 worker
            logger.warning("星驰自动重登异常：account=%s", due, exc_info=True)
            _reschedule(due, TRANSIENT_RETRY_SECONDS)


def _reschedule(account_id: int, seconds: float) -> None:
    with _LOCK:
        _QUEUE[int(account_id)] = time.monotonic() + max(1.0, float(seconds))


def _attempt(account_id: int) -> None:
    aid = int(account_id)
    db = SessionLocal()
    try:
        acc = db.get(Account, aid)
        if acc is None or str(acc.platform) != xaccounts.PLATFORM:
            clear(aid)
            return
        info = xaccounts._load(acc)
        email = str(info.get("email") or acc.uid or "").strip()
        password = str(info.get("password") or "")
        key = str(info.get("key") or "").strip()
        if not email or not password:
            _finish_definitive(db, acc, "need_login", "缺少邮箱或密码，无法自动重登")
            return
        try:
            parsed = _browser_login(aid, email, password)
        except _Definitive as exc:
            _finish_definitive(db, acc, exc.kind, exc.message)
            return
        except Exception as exc:  # noqa: BLE001 - 网络/CF/超时都算暂未成功
            logger.info("星驰自动重登暂未成功：account=%s error=%s", aid, type(exc).__name__)
            _after_transient(aid)
            return
        # 身份必须与本地账号一致，避免把 token 挂到别的号上
        if xlogin._normalize_email(parsed.get("email")) != xlogin._normalize_email(email):
            _finish_definitive(db, acc, "need_login", "登录身份与本地账号不一致")
            return
        record = xlogin.build_record(parsed, email=email, password=password)
        try:
            fresh, _created = xaccounts.upsert(db, record)
            xaccounts.reactivate(db, fresh)
        except Exception as exc:  # noqa: BLE001
            logger.warning("星驰重登凭据落库失败：account=%s error=%s", aid, type(exc).__name__)
            _after_transient(aid)
            return
        # 用现有 key 探一次；USER_INACTIVE 说明号被封，而不是 token 问题
        if key:
            try:
                xclient.list_models(key, timeout=10)
            except Exception as exc:  # noqa: BLE001
                if "USER_INACTIVE" in str(exc):
                    _finish_definitive(db, fresh, "banned", "上游返回 USER_INACTIVE")
                    return
        clear(aid)
        logger.info("星驰自动重登成功：account=%s", aid)
        try:
            from admin.platform.xingchi.services import quota_shadow
            quota_shadow.request_refresh(aid)
        except Exception:  # noqa: BLE001
            pass
    finally:
        db.close()


def _finish_definitive(db, acc: Account, kind: str, message: str) -> None:
    aid = int(acc.id)
    with xaccounts.account_lock(aid):
        fresh = xaccounts._fresh(db, acc)
        fresh.status = "disabled"
        fresh.cool_kind = "need_login" if kind == "need_login" else "banned"
        fresh.last_err_at = xaccounts._now()
        fresh.last_err_msg = (message or kind)[:250]
        db.add(fresh)
        db.commit()
    clear(aid)
    logger.info("星驰凭证判定失效：account=%s kind=%s", aid, kind)


def _after_transient(account_id: int) -> None:
    aid = int(account_id)
    with _LOCK:
        attempts = _ATTEMPTS.get(aid, 0) + 1
        _ATTEMPTS[aid] = attempts
    if attempts >= ATTEMPTS_MAX:
        # 两次都是瞬时失败：不判死，稍后再试；期间继续不接单。
        xaccounts.mark_auth_pending(aid)
        _reschedule(aid, TRANSIENT_RETRY_SECONDS)
        return
    delay = random.uniform(RETRY_MIN_SECONDS, RETRY_MAX_SECONDS)
    xaccounts.mark_auth_pending(aid)
    _reschedule(aid, delay)


class _Definitive(RuntimeError):
    def __init__(self, kind: str, message: str = ""):
        self.kind = kind
        self.message = message or kind
        super().__init__(self.message)


def _browser_login(account_id: int, email: str, password: str) -> dict:
    """打开登录页、填表、点登录、过 Turnstile，返回 parse_storage 结果。"""
    profile = _profile_dir(account_id)
    profile.mkdir(parents=True, exist_ok=True)
    host = xbrowser.BrowserHost(port=xlogin._free_port(), profile_dir=str(profile),
                                private=False)
    page = None
    try:
        host.ensure()
        page = CDPPage(host.port)
        page.navigate(LOGIN_URL)
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                if page.evaluate("!!document.querySelector('input[type=password]')"):
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)
        # 持久 profile 可能残留登录态，/login 会被重定向到 dashboard
        try:
            path = str(page.evaluate("location.pathname") or "")
        except Exception:  # noqa: BLE001
            path = ""
        if not path.startswith("/login"):
            page.evaluate("(() => { localStorage.clear(); sessionStorage.clear(); return true; })()")
            page.navigate(LOGIN_URL)
            time.sleep(1.0)
        page.evaluate(xlogin._AUTOFILL_JS % {
            "email": json.dumps(email),
            "password": json.dumps(password)})
        # 点一下 Turnstile（登录页是 .turnstile-wrapper，不是注册页的 testid）
        box = page.box_of(".turnstile-wrapper")
        if box:
            cx = float(box["x"]) + float(box["width"]) / 2.0
            cy = float(box["y"]) + float(box["height"]) / 2.0
            page.mouse_glide(cx - 30.0, cy - 15.0, cx, cy, steps=8)
            page.mouse_click(cx, cy)
        state: dict = {}
        deadline = time.time() + TOKEN_WAIT_SECONDS
        while time.time() < deadline:
            state = xlogin._storage(page)
            if state.get("auth_token"):
                break
            time.sleep(0.5)
        parsed = xlogin.parse_storage(state)
        if not parsed.get("ok"):
            body = ""
            try:
                body = str(page.evaluate("document.body.innerText.slice(0,600)") or "")
            except Exception:  # noqa: BLE001
                pass
            lowered = body.lower()
            if any(word in body for word in ("封禁", "禁用", "停用", "banned", "disabled")):
                raise _Definitive("banned", body[:120])
            if any(word in body for word in ("密码错误", "账号或密码", "invalid credentials",
                                            "incorrect password")):
                raise _Definitive("bad_credentials", body[:120])
            if "verify you are human" in lowered or "人机验证" in body or "challenge" in lowered:
                raise RuntimeError("cf_challenge")
            raise RuntimeError("login_failed")
        return parsed
    finally:
        try:
            if page is not None:
                page.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            host.shutdown()
        except Exception:  # noqa: BLE001
            pass
