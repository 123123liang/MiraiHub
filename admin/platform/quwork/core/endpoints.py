"""QuWork 端点表（拆包 + 抓包实测，2026-11-30）。

## 这个平台是两条完全不同的后端（别搞混）

| 用途 | 主机 | 鉴权 | 说明 |
|---|---|---|---|
| **模型调用** | `https://llm.quwork.cn` | `Authorization: Bearer sk-…` | new-api 聚合网关，OpenAI / Anthropic / Responses 三协议**原生**都支持，SSE 是真流 |
| **账号 / 积分 / 签到** | `https://llm.rrzu.com` | `Authorization: Bearer <access_token>` | QuWork 客户端账号体系（登录、每日签到、月月送、邀请） |

两条主机的令牌**不通用**：`sk-…` 只能打 `/v1/*`，账号接口拿它去会回
`401 无权进行此操作，未登录且未提供有效的认证信息`。

## 来源

- `D:\\QuWork\\resources\\app.asar` 里的 `AuthApiClient`（`/api/user/client/login`、
  `/api/user/daily-reward/status`、`/api/user/daily-reward/claim` …）
- `https://img1.rrzuji.cn/qurvis-package/latest/quwork-desktop-api-endpoint-config.json`
  → `apiBaseUrl.prod = https://llm.rrzu.com`
- `%USERPROFILE%\\.qurwork-desktop-dsh\\.dsh\\settings.yaml.imported`
  → `baseURL: https://llm.quwork.cn/v1` + 两个自定义头 + 模型能力表
"""
from __future__ import annotations

import os

PLATFORM = "quwork"

#: 模型网关（OpenAI 兼容）
LLM_BASE = "https://llm.quwork.cn"
#: 账号后端（签到 / 积分 / 登录）
ACCOUNT_BASE = "https://llm.rrzu.com"

#: 客户端自带的两个头。`X-QurWork-Env` 缺了不影响调用，但上游风控按它分桶，
#: 缺省时会被当成「非客户端流量」，所以一律带上。
DEFAULT_ENV = "prod"
DEFAULT_CLIENT_VERSION = "1.7.5"


def client_version() -> str:
    """客户端版本：优先环境变量，其次客户端目录里的 `version` 文件。"""
    override = os.environ.get("QUWORK_CLIENT_VERSION", "").strip()
    if override:
        return override
    try:
        from admin.platform.quwork.core import paths

        for install in paths.install_dirs():
            marker = os.path.join(install, "version")
            if os.path.isfile(marker):
                with open(marker, "r", encoding="utf-8", errors="replace") as fh:
                    value = fh.read().strip()
                if value:
                    return value
    except Exception:  # noqa: BLE001 - 版本只是展示/风控头，读不到就用默认值
        pass
    return DEFAULT_CLIENT_VERSION


def client_env() -> str:
    return os.environ.get("QUWORK_ENV", "").strip() or DEFAULT_ENV


def user_agent() -> str:
    """⚠️ 必须自定义 UA：上游 WAF 对 `Python-urllib/*` 直接回 **405**。

    实测（2026-11-30）：同一 token、同一 URL，curl 默认 UA 200，
    `-A Python-urllib/3.10` 405，正文为空 —— 看起来像「接口换方法了」，
    实际是被 UA 规则挡在网关层。所以这里伪装成客户端自己的 UA。
    """
    return "QuWork/%s (Windows NT 10.0; Win64; x64) wb2api" % client_version()


# ---------------------------------------------------------------------------
# 模型网关（llm.quwork.cn）
# ---------------------------------------------------------------------------
CHAT_PATH = "/v1/chat/completions"
MESSAGES_PATH = "/v1/messages"
MESSAGES_COUNT_PATH = "/v1/messages/count_tokens"
RESPONSES_PATH = "/v1/responses"
MODELS_PATH = "/v1/models"
BILLING_SUBSCRIPTION_PATH = "/v1/dashboard/billing/subscription"
BILLING_USAGE_PATH = "/v1/dashboard/billing/usage"


def llm_headers(token: str, *, anthropic: bool = False) -> dict:
    """模型网关的鉴权头。

    `x-api-key` 是给 `/v1/messages` 用的（Anthropic 客户端默认只发这个头），
    `Authorization: Bearer` 是 OpenAI 一族的写法。两个都带上 —— 上游两套
    中间件各认一个，多发一个不会互相干扰。
    """
    headers = {
        "Authorization": "Bearer " + str(token or ""),
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": user_agent(),
        "X-QurWork-Env": client_env(),
        "X-QurWork-Version": client_version(),
    }
    if anthropic:
        headers["x-api-key"] = str(token or "")
        headers["anthropic-version"] = "2023-06-01"
    return headers


def llm_url(path: str) -> str:
    return LLM_BASE.rstrip("/") + path


# ---------------------------------------------------------------------------
# 账号后端（llm.rrzu.com）
# ---------------------------------------------------------------------------
LOGIN_CODE_PATH = "/api/sendVerifyCode"
LOGIN_PATH = "/api/user/client/login"
USER_SELF_PATH = "/api/user/self"
USER_REFRESH_PATH = "/api/user/refresh"
DAILY_REWARD_STATUS_PATH = "/api/user/daily-reward/status"
DAILY_REWARD_CLAIM_PATH = "/api/user/daily-reward/claim"
BENEFIT_MONTHLY_GIFTS_PATH = "/api/user/benefit/monthly-gifts"
INVITE_SUMMARY_PATH = "/api/user/invite/summary"
STATUS_PATH = "/api/status"


def account_headers(access_token: str) -> dict:
    """账号后端的鉴权头（客户端源码里就是 `Authorization: Bearer <token>`）。"""
    return {
        "Authorization": "Bearer " + str(access_token or ""),
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": user_agent(),
    }


def account_url(path: str) -> str:
    return ACCOUNT_BASE.rstrip("/") + path


#: 兼容旧签名（scaffold 生成的代码里用到）
REGIONS = {"": {"label": "QuWork", "base_url": LLM_BASE + "/v1",
                "account_base": ACCOUNT_BASE}}
REALM_IDS = {"": "quwork"}


def base_of(realm: str) -> str:
    return (REGIONS.get(realm or "") or REGIONS[""])["base_url"]


def auth_headers(token: str) -> dict:
    return llm_headers(token)
