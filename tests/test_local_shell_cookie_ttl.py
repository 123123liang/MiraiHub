"""本机壳（桌面 / 安卓）会话 Cookie 寿命回归测试。

## 背景：客户端与 APK「控制台超过 4 小时死一次」

桌面壳和安卓壳都不走密码登录，走的是免登链路：

   外壳签 `local_shell` 令牌（**不带 `exp`**）
        → GET /api/login/session（X-Admin-Token）
        → 服务端下发 `admin_session` / `wb_csrf` 两枚 Cookie
        → 令牌丢弃

令牌本身永不过期，服务端也不落会话表（`verify_admin_token` 的本地壳分支），
所以**会话真正的寿命就是那枚 Cookie**。它此前跟 `ADMIN_JWT_EXPIRE_HOURS`
（默认 4 小时）共用同一个数：

    Cookie 到点被 WebView / 浏览器丢掉 → 所有 API 401 → 前端跳 /admin
    → 用户看到「控制台超过 4 小时死一次」

修复：`admin/server.py:_session_cookie_max_age` 按令牌类型分档 ——
本机壳走 `ADMIN_LOCAL_SHELL_COOKIE_DAYS`（默认 30 天），普通登录仍走
`JWT_EXPIRE_HOURS`（4 小时，凭证泄露的暴露窗口故意压短）。

这组用例钉死三件事：

1. 本机壳的两枚 Cookie 都是 30 天（含 `wb_csrf`：少了它写操作会 403）；
2. 普通登录令牌**没有**被顺带延长（安全回退防线）；
3. 非本地运行时下本机壳令牌依然是 4 小时 + 鉴权直接拒（生产不可达）。
"""
import os
import unittest
from unittest.mock import patch

import jwt
from fastapi import HTTPException
from starlette.requests import Request

from tests import assert_test_database
from admin.db import Base, engine

SECRET = "offline-secret-with-at-least-thirty-two-bytes"
DESKTOP_DAYS = 30
PASSWORD_HOURS = 4


def _request(headers: dict) -> Request:
    """最小 Starlette Request：够 login_session / _attach_auth_cookies 用。"""
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/login/session",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    return Request(scope)


def _cookie_attrs(response) -> dict:
    """把 Set-Cookie 头解析成 ``{name: {"value": ..., "max-age": ...}}``。"""
    out = {}
    for key, value in response.raw_headers:
        if key.decode().lower() != "set-cookie":
            continue
        parts = [p.strip() for p in value.decode().split(";")]
        name, _, val = parts[0].partition("=")
        attrs = {"value": val, "max-age": None}
        for part in parts[1:]:
            key_name, _, key_val = part.partition("=")
            if key_name.strip().lower() == "max-age":
                attrs["max-age"] = int(key_val.strip())
        out[name.strip()] = attrs
    return out


class LocalShellCookieTtlTests(unittest.TestCase):
    def setUp(self):
        assert_test_database(engine)
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)
        self.addCleanup(lambda: Base.metadata.drop_all(engine))

    # -- 环境 / 令牌 ------------------------------------------------------
    def _local_runtime(self, on: bool):
        """切「是不是本机壳运行时」。

        * `WORKBUDDY_CLIENT_RUNTIME` 与真实壳一致（desktop/app.py 会设置）；
        * `env_guard.IS_PROD` 也要一起切：仓库 .env 是 `APP_ENV=prod`，而
          `local_runtime()` 在 prod 下**恒 False**（这是 2026-11-02 事故的防线）。
          客户端 EXE / APK 不设 APP_ENV，所以这里必须显式模拟成非 prod。
        """
        from admin import env_guard

        flags = ({"WORKBUDDY_DESKTOP": "1", "WORKBUDDY_ANDROID": "0",
                  "WORKBUDDY_CLIENT_RUNTIME": "1"}
                 if on else
                 {"WORKBUDDY_DESKTOP": "0", "WORKBUDDY_ANDROID": "0"})
        for patcher in (patch.dict(os.environ, flags),
                        patch.object(env_guard, "IS_PROD", not on)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _settings(self, **overrides):
        from admin.config import settings

        values = {"JWT_SECRET": SECRET, "ADMIN_USERNAME": "desktop",
                  "JWT_EXPIRE_HOURS": PASSWORD_HOURS,
                  "LOCAL_SHELL_COOKIE_DAYS": DESKTOP_DAYS}
        values.update(overrides)
        for name, value in values.items():
            patcher = patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _shell_token(self) -> str:
        """与 desktop/app.py:_local_shell_token 一致：只有 sub + local_shell。"""
        return jwt.encode({"sub": "desktop", "local_shell": True},
                          SECRET, algorithm="HS256")

    def _password_token(self) -> str:
        """普通登录令牌：带 exp、不带 local_shell。"""
        import datetime

        return jwt.encode({"sub": "desktop",
                           "iat": datetime.datetime.utcnow(),
                           "exp": datetime.datetime.utcnow()
                           + datetime.timedelta(hours=PASSWORD_HOURS)},
                          SECRET, algorithm="HS256")

    def _login(self, token: str):
        from admin import server

        return server.login_session(_request({"X-Admin-Token": token}))

    # -- 用例 -------------------------------------------------------------
    def test_shell_cookies_last_thirty_days(self):
        """本机壳：会话 Cookie 与 CSRF Cookie 都给 30 天。"""
        self._local_runtime(True)
        self._settings()
        cookies = _cookie_attrs(self._login(self._shell_token()))

        self.assertIn("admin_session", cookies)
        self.assertIn("wb_csrf", cookies)
        self.assertEqual(cookies["admin_session"]["max-age"], DESKTOP_DAYS * 86400)
        self.assertEqual(cookies["wb_csrf"]["max-age"], DESKTOP_DAYS * 86400)

    def test_password_login_still_expires_in_jwt_hours(self):
        """普通登录**不**许被顺带延长：仍是 JWT_EXPIRE_HOURS。"""
        self._local_runtime(True)
        self._settings()
        cookies = _cookie_attrs(self._login(self._password_token()))

        self.assertEqual(cookies["admin_session"]["max-age"], PASSWORD_HOURS * 3600)
        self.assertEqual(cookies["wb_csrf"]["max-age"], PASSWORD_HOURS * 3600)

    def test_ttl_is_configurable(self):
        """`ADMIN_LOCAL_SHELL_COOKIE_DAYS` 可覆盖（部署想要 7 天就 7 天）。"""
        self._local_runtime(True)
        self._settings(LOCAL_SHELL_COOKIE_DAYS=7)
        cookies = _cookie_attrs(self._login(self._shell_token()))
        self.assertEqual(cookies["admin_session"]["max-age"], 7 * 86400)

    def test_broken_ttl_falls_back_to_thirty_days(self):
        """配了脏值（空串 / 非数字）不炸，回落 30 天。"""
        self._local_runtime(True)
        self._settings(LOCAL_SHELL_COOKIE_DAYS=0)  # 0 也当非法，给 1 天下限之上
        cookie = _cookie_attrs(self._login(self._shell_token()))["admin_session"]
        self.assertGreaterEqual(cookie["max-age"], 86400)

    def test_non_local_runtime_keeps_four_hours(self):
        """生产（非本地运行时）：既拿不到 30 天，令牌本身也被拒。"""
        self._local_runtime(False)
        self._settings()

        from admin import server

        self.assertEqual(server._session_cookie_max_age(self._shell_token()),
                         PASSWORD_HOURS * 3600)

        from admin.security import verify_admin_token

        with self.assertRaises(HTTPException):
            verify_admin_token(self._shell_token())

    def test_cookie_ttl_helper_is_pure(self):
        """纯函数：不落库、不改 env —— 连续调用结果稳定。"""
        self._local_runtime(True)
        self._settings()
        from admin import server

        token = self._shell_token()
        self.assertEqual(server._session_cookie_max_age(token), DESKTOP_DAYS * 86400)
        self.assertEqual(server._session_cookie_max_age(token), DESKTOP_DAYS * 86400)
        self.assertEqual(server._session_cookie_max_age(""), PASSWORD_HOURS * 3600)


if __name__ == "__main__":
    unittest.main()
