"""移动云 MobileClaw 端点表、请求头与活动码。

## 上游事实（拆包 `D:\\MobileClaw\\resources\\app.asar` 实得，非猜测）

客户端是 Electron 外壳 + OpenCode 内核（`resources/binaries/engine-node.js`），
全部业务都打同一个域：

    基域        https://zhenze-huhehaote.cmecloud.cn        ← 移动云呼和浩特节点
    管理面      {基域}/desktop/manager/*     登录 / 续期 / 额度 / 活动领取
    目录面      {基域}/desktop/gate/model/modelList
    对话面      {基域}/desktop/v1/chat/completions        ← OpenAI 兼容

渲染层里这三段是这样拼出来的（`dist/assets/index-*.js`）：

    bc = "https://zhenze-huhehaote.cmecloud.cn"
    La = `${bc}/desktop/manager`     ← 管理面 base
    UY = `${bc}/desktop`             ← 目录面 base
    Om = `${bc}/desktop/v1`          ← 对话面 base（engine 侧同值）

内核侧（`engine-node.js`）对 `ecloud-desktop` 这个 provider 的结论完全一致：

    "baseURL" = "https://zhenze-huhehaote.cmecloud.cn/desktop/v1"
    npm       = "@ai-sdk/openai-compatible"

所以**不是私有协议**：请求体与响应体都是 OpenAI，`stream: true` 是真 SSE。

## 鉴权

    Authorization: Bearer <accessToken>      ← RS256 JWT，1 小时有效
    pkg-types: FREE                          ← ★ 必需，见下

`pkg-types` 是**移动云自己的权益口径**（FREE / TOKEN_PLAN_PERSONAL /
FINANCE_BENEFIT / CODING_PLAN）。少了它上游不是 401 也不是 400，而是
**HTTP 500 Internal Server Error**（Spring 默认错误页，只有 requestId）——
实测六种组合里只有带 `pkg-types` 的返回 200，其余全 500。这条踩坑记录
写在 `client.py` 的注释里，别改。

`service-version` / `x-aitc-request` / `x-aitc-session` 是客户端伪装头
（实测**非必需**，带上无害）。`service-version` 默认取客户端 1.9.9 的值
`2.6.0`；`x-aitc-*` 每次请求唯一（上游拿去串日志）。

## 第三套错误信封

本平台有三种**完全不同**的错误体，解析要分开（混在一起会把「凭证过期」
误判成「参数错」）：

    /desktop/v1/*        {"error":{"code","message","type","param"}}       OpenAI 形
    /desktop/manager/*   {"errorCode":"C400999","errorMessage","state"}    移动云管理形
    HTTP 500 兜底        {"timestamp","path","status","error","requestId"} Spring 默认页

## 活动（token-welfare）

三档活动用固定码，客户端把它映射成「注册礼 / 每月登录礼 / 每日打卡礼」：

    1001  注册礼        25,000,000 token   一次性
    1002  每月登录礼    10,000,000 token   每月一次
    1003  每日打卡礼     1,000,000 token   每天一次   ← 就是「每日签到」

领取走同一个接口、只换 `activityCode`；状态查询一次可以传三个码。
错误码语义（客户端 `rI` 表原文）：

    400002  已领取（幂等的正常态，不要当失败）
    C404003 当前用户未注册
    C401003 实名认证审核中
    C403001 未完成实名认证
"""
from __future__ import annotations

import os
import uuid

#: 落库平台标识 = 对外平台 id = 管理接口前缀。
#:
#: 三者必须相同：控制台按 `Account.platform` 拼 `/api/<storage>/...`，
#: 落库写一个、路由挂另一个，会出现「刷新余额 404」还看不出是配置错。
PLATFORM = "mobileclaw"

#: 基域。`ADMIN_MOBILECLAW_BASE` 可覆盖（联调 / 换节点 / 回归自测）。
BASE = "https://zhenze-huhehaote.cmecloud.cn"

#: 客户端版本（`app.asar/package.json` 的 `version`）。续期请求要带，
#: 上游按它做灰度；网关上报的 clientVersion 也用它。
CLIENT_VERSION = "1.9.9"

#: 客户端 `service-version` 头（渲染层常量 `vm`）。缺省不影响可用性。
SERVICE_VERSION = os.getenv("ADMIN_MOBILECLAW_SERVICE_VERSION", "2.6.0").strip() or "2.6.0"

#: Electron 应用名（`app.getPath("appData")` 下的目录名）。
APP_DIR_NAME = "com.cmss.mobileclaw-desktop"

# ---- 管理面路径 ----
AUTH_REFRESH_PATH = "/desktop/manager/auth/refresh"
AUTH_LOGIN_PATH = "/desktop/manager/auth/login"
AUTH_PASSWORD_LOGIN_PATH = "/desktop/manager/auth/password/login"
AUTH_PASSWORD_SET_PATH = "/desktop/manager/auth/password/set"
AUTH_SIM_LOGIN_PATH = "/desktop/manager/auth/sim/login"
AUTH_LOGOUT_PATH = "/desktop/manager/auth/logout"
AUTH_QRCODE_PATH = "/desktop/manager/auth/qrcode"
AUTH_QRSTATE_PATH = "/desktop/manager/auth/qrstate"
AUTH_QRLOGIN_PATH = "/desktop/manager/auth/qrlogin"
CREDITS_PATH = "/desktop/manager/credits/v2/exp-credit"
USER_SUBJECTS_PATH = "/desktop/manager/user-subjects"
MEMBER_SUBJECTS_PATH = "/desktop/manager/member-subjects"
AI_PROVIDERS_PATH = "/desktop/manager/subscriptions/getAiProviders"

# ---- 活动（token-welfare）----
WELFARE_STATUS_PATH = "/desktop/manager/token-welfare/status"
WELFARE_CLAIM_PATH = "/desktop/manager/token-welfare/claim"
WELFARE_BALANCE_PATH = "/desktop/manager/token-welfare/balance"

# ---- 目录面 ----
MODEL_LIST_PATH = "/desktop/gate/model/modelList"
MODEL_NAMES_PATH = "/desktop/gate/model/getModelNames"

# ---- 对话面 ----
CHAT_PATH = "/desktop/v1/chat/completions"

#: 上游对外超时：对话按 600s（推理模型会长时间静默），管理面 30s。
CHAT_TIMEOUT = float(os.getenv("ADMIN_MOBILECLAW_CHAT_TIMEOUT", "600") or 600)
API_TIMEOUT = float(os.getenv("ADMIN_MOBILECLAW_API_TIMEOUT", "30") or 30)

# ---------------------------------------------------------------------------
# 活动码
# ---------------------------------------------------------------------------
#: 注册礼（一次性 2500 万 token）
ACTIVITY_REGISTER = "1001"
#: 每月登录礼（每月 1000 万 token）
ACTIVITY_MONTHLY = "1002"
#: 每日打卡礼（每天 100 万 token）—— 即「每日签到」
ACTIVITY_DAILY = "1003"

#: 三档活动，**顺序即界面顺序**（与客户端 `oF` 常量一致）。
ACTIVITY_CODES = (ACTIVITY_REGISTER, ACTIVITY_MONTHLY, ACTIVITY_DAILY)

ACTIVITY_LABELS = {
    ACTIVITY_REGISTER: "注册礼",
    ACTIVITY_MONTHLY: "每月登录礼",
    ACTIVITY_DAILY: "每日打卡礼",
}

#: 默认发放量（上游没给 `tokenAmount` 时的展示兜底，与客户端 `hl` 一致）。
ACTIVITY_DEFAULT_TOKENS = {
    ACTIVITY_REGISTER: 25_000_000,
    ACTIVITY_MONTHLY: 10_000_000,
    ACTIVITY_DAILY: 1_000_000,
}

#: 上游业务码 -> 处置。`400002` 是「已领取」——**属于成功**。
CODE_ALREADY_CLAIMED = 400002
WELFARE_CODE_HINTS = {
    "400002": {"ok": True, "reason": "今日/本期已领取"},
    "C404003": {"ok": False, "reason": "当前用户未注册移动云，请先注册后再领取"},
    "C401003": {"ok": False, "reason": "实名认证审核中，通过后即可领取"},
    "C403001": {"ok": False, "reason": "未完成实名认证，请先实名后再领取"},
}

# ---------------------------------------------------------------------------
# 请求头
# ---------------------------------------------------------------------------
#: 客户端伪装 UA（内核里出现 `opencode/local`，这里给等价的桌面端标识）。
USER_AGENT = "MobileClaw/1.9.9 (Windows NT 10.0; Win64; x64) electron/33"

#: 权益档位兜底。账号实际档位从 `/subscriptions/getAiProviders` 取，
#: 取不到用 FREE —— 实测 FREE 下这 10 个模型全部可用（见 `MODEL_SNAPSHOT`）。
DEFAULT_PKG = "FREE"

#: 上游认的四个档位（`pkg-types` 头与目录里 `pkgTypes` 用同一套词）。
#:
#: ⚠️ 续期响应的 `aiProvider.providerType` 可能是 **`DEFAULT`** —— 它不是档位，
#: 是「这个账号走默认提供方」。把它当档位发进 `pkg-types`，对话面直接回
#: **HTTP 500**（Spring 默认错误页，只有 requestId），看起来像上游挂了。
#: 所以读的时候必须归一，见 `normalize_pkg`。
KNOWN_PKGS = ("FREE", "TOKEN_PLAN_PERSONAL", "FINANCE_BENEFIT", "CODING_PLAN")

PKG_ENV = "ADMIN_MOBILECLAW_PKG"


def normalize_pkg(value: str) -> str:
    """把任意写法归一到上游认识的四档；不认识的一律当 `FREE`。

    `DEFAULT` / 空串 / 其它都归 `FREE`：那是目录里唯一与「活动发放的免费
    额度」对应、且实测 10 个模型全通的一档。
    """
    text = str(value or "").strip().upper()
    if text in KNOWN_PKGS:
        return text
    return DEFAULT_PKG


def base_of(realm: str = "") -> str:
    """基域（允许环境变量覆盖，联调/回归用）。"""
    value = (os.getenv("ADMIN_MOBILECLAW_BASE") or "").strip()
    return (value or BASE).rstrip("/")


def url_of(path: str, realm: str = "") -> str:
    return base_of(realm) + path


def pkg_of(default: str = "") -> str:
    """当前该用哪个权益档位。

    优先级：环境变量 > 账号档位 > `DEFAULT_PKG`，最后统一过 `normalize_pkg`。
    """
    override = (os.getenv(PKG_ENV) or "").strip()
    return normalize_pkg(override or (default or "").strip() or DEFAULT_PKG)


def auth_headers(token: str, *, pkg: str = "", extra: dict | None = None) -> dict:
    """管理面 / 目录面请求头。

    只带 `Authorization` + `service-version`。**不要**在这里加 `pkg-types`：
    管理面不认它，加了也不会更好，但会让「对话面必须带」这条信号变模糊。
    """
    headers = {
        "Authorization": "Bearer " + str(token or ""),
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "service-version": SERVICE_VERSION,
    }
    if extra:
        headers.update({str(k): str(v) for k, v in extra.items()})
    return headers


def chat_headers(token: str, *, pkg: str = "", session_id: str = "",
                 request_id: str = "") -> dict:
    """对话面请求头 —— `pkg-types` 是**必需项**，少了上游直接 500。"""
    return {
        "Authorization": "Bearer " + str(token or ""),
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
        "User-Agent": USER_AGENT,
        "service-version": SERVICE_VERSION,
        "pkg-types": pkg_of(pkg),
        # 客户端每次请求都带，上游用它串日志；不带也能用（实测）。
        "x-aitc-request": request_id or ("msg_%s" % uuid.uuid4().hex[:20]),
        "x-aitc-session": session_id or ("ses_%s" % uuid.uuid4().hex[:20]),
    }


def refresh_body(device_id: str, *, hostname: str = "", mac: str = "",
                 os_version: str = "", client_version: str = "",
                 user_id: str = "", ai_provider: str = "",
                 res_id: str = "", mem_id: str = "",
                 org_id: str = "", res_user_id: str = "",
                 include_ai_provider: bool = True) -> dict:
    """续期请求体。

    ⚠️ `mac` **不能为空**：上游回 `C400999 MAC 不能为空`。
    客户端是拿本机网卡 MAC（过滤虚拟网卡）填的，见 `core/crypto.mac_address()`。

    `aiProvider` 是可选项：账号换了节点后旧值会回 `C4xxxxx 提供方无效`，
    客户端遇到这种情况会去掉它重试一次（`pl()` / `AF()` 的实现）。这里
    同语义 —— 调用方拿到「提供方无效」时可置 `include_ai_provider=False`。
    """
    body = {
        "deviceId": str(device_id or ""),
        "hostname": str(hostname or ""),
        "mac": str(mac or ""),
        "clientVersion": str(client_version or CLIENT_VERSION),
        "os": str(os_version or ""),
    }
    if include_ai_provider and ai_provider:
        body["aiProvider"] = str(ai_provider)
    for key, value in (("userId", user_id), ("resId", res_id),
                       ("memId", mem_id), ("orgId", org_id),
                       ("resUserId", res_user_id)):
        if value:
            body[key] = str(value)
    return body


# ---------------------------------------------------------------------------
# 模型目录兜底快照（2026-11-30 实测 `pkg-types: FREE` 全部 200 的那批）
# ---------------------------------------------------------------------------
#: `context` 单位 = token。上游 `contextLength` 是**千 token**（客户端
#: `VU()` 里 `context = contextLength * 1000`，且输出上限封 384000），
#: 这里已经换算过，不要再乘。
MODEL_SNAPSHOT = (
    {"id": "glm-5.3", "name": "GLM-5.3", "context": 1_048_576, "max_output": 128_000,
     "reasoning": True, "vision": False, "pkgs": ("FREE",)},
    {"id": "glm-5.3-flash", "name": "GLM-5.3-Flash", "context": 1_048_576,
     "max_output": 128_000, "reasoning": True, "vision": False, "pkgs": ("FREE",)},
    {"id": "deepseek-v4.1-flash", "name": "DeepSeek V4.1 Flash", "context": 1_048_576,
     "max_output": 384_000, "reasoning": True, "vision": False, "pkgs": ("FREE",)},
    {"id": "deepseek-v4-flash", "name": "DeepSeek V4 Flash", "context": 1_048_576,
     "max_output": 384_000, "reasoning": True, "vision": False,
     "pkgs": ("FINANCE_BENEFIT", "TOKEN_PLAN_PERSONAL")},
    {"id": "minimax-m2.5", "name": "MiniMax M2.5", "context": 196_608,
     "max_output": 94_208, "reasoning": False, "vision": False,
     "pkgs": ("CODING_PLAN", "FINANCE_BENEFIT")},
    {"id": "minimax/minimax-m3", "name": "MiniMax M3", "context": 524_288,
     "max_output": 262_144, "reasoning": False, "vision": True,
     "pkgs": ("TOKEN_PLAN_PERSONAL",)},
    {"id": "qwen/qwen3.7-plus", "name": "Qwen3.7 Plus", "context": 1_048_576,
     "max_output": 65_536, "reasoning": True, "vision": False,
     "pkgs": ("FINANCE_BENEFIT", "TOKEN_PLAN_PERSONAL")},
    {"id": "qwen/qwen3.7-max", "name": "Qwen3.7 Max", "context": 1_048_576,
     "max_output": 65_536, "reasoning": True, "vision": False,
     "pkgs": ("FINANCE_BENEFIT", "TOKEN_PLAN_PERSONAL")},
    {"id": "qwen/qwen3.6-plus", "name": "Qwen3.6 Plus", "context": 1_048_576,
     "max_output": 65_536, "reasoning": True, "vision": False,
     "pkgs": ("FINANCE_BENEFIT", "TOKEN_PLAN_PERSONAL")},
    {"id": "qwen/qwen3.6-flash", "name": "Qwen3.6 Flash", "context": 1_048_576,
     "max_output": 65_536, "reasoning": False, "vision": False,
     "pkgs": ("TOKEN_PLAN_PERSONAL",)},
    {"id": "zhipu/glm-5.2", "name": "GLM-5.2", "context": 1_048_576,
     "max_output": 128_000, "reasoning": True, "vision": False,
     "pkgs": ("FINANCE_BENEFIT", "TOKEN_PLAN_PERSONAL")},
    {"id": "zhipu/glm-5.1", "name": "GLM-5.1", "context": 204_800,
     "max_output": 128_000, "reasoning": True, "vision": False,
     "pkgs": ("TOKEN_PLAN_PERSONAL",)},
    {"id": "kimi/kimi-k3", "name": "Kimi K3", "context": 1_024_000,
     "max_output": 32_768, "reasoning": True, "vision": False,
     "pkgs": ("FINANCE_BENEFIT", "TOKEN_PLAN_PERSONAL")},
    {"id": "kimi/kimi-k2.6", "name": "Kimi K2.6", "context": 262_144,
     "max_output": 32_768, "reasoning": False, "vision": False,
     "pkgs": ("TOKEN_PLAN_PERSONAL",)},
    {"id": "auto", "name": "自动选择", "context": 1_048_576, "max_output": 32_768,
     "reasoning": True, "vision": False, "pkgs": ("TOKEN_PLAN_PERSONAL",)},
)

#: 实测 `pkg-types: FREE` 下**确认可调**的模型（2026-11-30 全量矩阵）。
#: 上游目录会把没订购的套餐模型也列出来，直接透传会让客户端选到
#: 必然 404 的模型 —— `/v1/models` 必须按这份白名单过滤。
FREE_MODELS = frozenset({
    "glm-5.3", "glm-5.3-flash", "deepseek-v4.1-flash", "minimax-m2.5",
    "qwen/qwen3.7-plus", "qwen/qwen3.7-max", "qwen/qwen3.6-plus",
    "zhipu/glm-5.2", "kimi/kimi-k3", "deepseek-v4-flash",
})

#: 上游回显名不一致的模型（目录名 -> 上游 `model` 字段）。
#: 只用于**展示脚注**，不要在请求时改写 `model`：上游认目录名。
MODEL_ECHO = {
    "deepseek-v4-flash": "deepseek-v4.1-flash",
    "deepseek-v4.1-flash": "deepseek-v4.1-flash-1017",
    "qwen/qwen3.7-plus": "qwen3.7-plus",
    "zhipu/glm-5.2": "glm-5.2",
    "kimi/kimi-k3": "kimi-k3",
}


def default_models() -> list[dict]:
    """内置快照 -> 统一目录形状（上游不可达时兜底）。

    **只出实测能调的模型**（`FREE_MODELS`）。兜底目录的作用是「客户端还能
    选到一个打得通的模型」；把 `auto` / 只订了别的套餐的模型放进来，
    等于让客户端选到一个必然 404 的模型 —— 比返回空列表更糟。
    """
    out = []
    for item in MODEL_SNAPSHOT:
        if item["id"] not in FREE_MODELS:
            continue
        out.append({
            "id": item["id"],
            "object": "model",
            "created": 0,
            "owned_by": PLATFORM,
            "name": item["name"],
            "context_window": item["context"],
            "max_tokens": item["max_output"],
            "reasoning": bool(item["reasoning"]),
            "vision": bool(item["vision"]),
            "packages": list(item["pkgs"]),
            "free": True,
        })
    return out
