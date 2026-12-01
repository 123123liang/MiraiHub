"""WPS 灵犀（Lingxi）端点表与请求头。

## 上游事实（取自 `@kevinfx/magpie-wps-lingxi@0.3.3` 源码，非猜测）

    账号面 base : https://lingxi.wps.cn   （kdocs 账号回落 https://lingxi.kdocs.cn）
    对话 base   : 硬编码 [wps.cn, kdocs.cn] 顺序回落，成功后把实际域缓存进 run

    建会话  POST /api/aioffice/v1/cowork/sessions        → data.session_id
    领 run  POST /api/public/v1/credits/runs             → data.run_id / data.group_id
    对话    POST /api/public/v1/agent-runtime/chat/completions   SSE（自定义帧）
    资料    GET  /api/public/v1/account/profile          → data.id / data.name
    目录    GET  /api/aioffice/v1/sessions/plans         → data.plans / data.models
    额度    GET  /api/public/v1/credits/balance          → data.total_balance …
    任务    GET  /api/public/v1/tasks                    → data.tasks
    领取    POST /api/public/v1/tasks/{key}/claim

## 鉴权

只有 `wps_sid`（可选伴生 `uid` / `copilot_server_branch`）。Cookie 上再追加
三段 `x-kso-*` 伪装桌面客户端（安装包 1.3.31 的取证值）：

    x-kso-app-name=win-lingxi-desktop
    x-kso-app-version=1.3.31
    x-kso-device-id=<sha256("magpie-lingxi-device")>

## 请求头四套（别合并）

账号面 / agent 面 / 对话面（追加 x-cc-session-id / x-cc-run-id）/ 上报面。
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import socket
import uuid

from admin.platform.wps_lingxi.core import device_pool

logger = logging.getLogger("admin.platform.wps_lingxi.endpoints")

#: 落库平台标识 = 对外平台 id。
#:
#: 这里刻意**不用下划线**：控制台是按 `Account.platform` 拼管理接口前缀的
#: （`/api/${storage}/accounts/{id}/refresh`、`/api/${storage}?page_size=…`）。
#: 如果落库写 `wps_lingxi`、路由挂 `/api/wps-lingxi`，点「刷新余额」和
#: 「用量明细」都会 404 —— 而且 404 会伪装成「功能没做」。
#: 让 id 与 storage 相同（和 minimax / codearts 一致），前缀天然对齐。
PLATFORM = "wps-lingxi"
PUBLIC = "wps-lingxi"

BASE = "https://lingxi.wps.cn"
KDOCS_BASE = "https://lingxi.kdocs.cn"

#: 对话通路回落顺序。**账号面不吃这个顺序**，见 `account_bases()`。
CHAT_BASES = (BASE, KDOCS_BASE)
ACCOUNT_BASES = (BASE, KDOCS_BASE)

CLIENT_TYPE = "lingxi_claw"
CLIENT_LANG = "zh-CN"
DEFAULT_MODEL = "deepseek-v4.1-flash"

#: 桌面客户端版本。**必须跟现网安装包一致** —— 客户端的
#: `x-kso-app-version` 是 `app.getVersion()` 现读的，写死旧值等于自曝假客户端。
#: 取证来源：`D:\lingxi-desktop` 的 `WPS 灵犀.exe` 文件版本 + `app.asar`
#: 内 `package.json` 的 `version`（2026-12-01 采集 = 1.3.52）。
APP_VERSION = (os.getenv("ADMIN_WPS_LINGXI_APP_VERSION") or "1.3.52").strip()

#: Electron / Chromium 版本（取自带 UA 模板的二进制常量，同一安装包）。
CHROME_VERSION = "144.0.7559.236"
ELECTRON_VERSION = "40.8.2"

#: 客户端真实 UA。推导自 `app.asar` 主进程：
#:
#:     Y = session.getUserAgent().replace(/(Gecko\) ).+?\//, "$1Lingxi Claw/")
#:     app.userAgentFallback = Y; session.setUserAgent(Y)
#:
#: Electron 原始值 = `Mozilla/5.0 (<plat>) AppleWebKit/537.36 (KHTML, like Gecko)
#: WPS灵犀/1.3.52 Chrome/144.0.7559.236 Electron/40.8.2 Safari/537.36`，
#: 上面那个 replace 把「Gecko) 」之后到第一个 `/` 之间的应用名换成
#: `Lingxi Claw`（顺带把非 ASCII 的产品名洗掉），于是最终是下面这串。
#:
#: 原来的值是一段普通 Chrome/131 浏览器 UA —— 配着 Cookie 里的
#: `x-kso-app-name=win-lingxi-desktop` 一起发出去，等于「自称桌面客户端、
#: 却报着浏览器的 UA」，是上游最容易一次性判死的一类矛盾指纹。
USER_AGENT = (os.getenv("ADMIN_WPS_LINGXI_UA")
              or ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Lingxi Claw/%s Chrome/%s Electron/%s Safari/537.36"
                  % (APP_VERSION, CHROME_VERSION, ELECTRON_VERSION)))

#: WPSUA 里的系统版本（客户端取 `process.getSystemVersion()`，Windows 形如 10.0.22631）。
WINDOWS_BUILD = (os.getenv("ADMIN_WPS_LINGXI_WIN_BUILD") or "10.0.22631").strip()


# ---- 路径 ----
PROFILE_PATH = "/api/public/v1/account/profile"
PLANS_PATH = "/api/aioffice/v1/sessions/plans"
BALANCE_PATH = "/api/public/v1/credits/balance"
TASKS_PATH = "/api/public/v1/tasks"
CLAIM_PATH = "/api/public/v1/tasks/%s/claim"
SESSIONS_PATH = "/api/aioffice/v1/cowork/sessions"
#: 删除会话（客户端「删除任务」用的就是它）。
#:
#: 为什么需要：`create_session` 建出来的会话会立刻出现在账号的「历史任务」里，
#: 标题为空 → 客户端显示成「新任务」。而我们真正的对话走
#: `agent-runtime/chat/completions`，**不写这个会话的历史** ——
#: 于是每建一个会话就在账号上留一个空的「新任务」。
SESSION_DELETE_PATH = "/api/aioffice/v1/sessions/%s"

#: 客户端对「没有标题」的会话显示的占位文案（视为空会话）。
DEFAULT_TITLES = frozenset({"新任务", "未命名任务", "未命名对话",
                            "New task", "Untitled"})
RUNS_PATH = "/api/public/v1/credits/runs"
CHAT_PATH = "/api/public/v1/agent-runtime/chat/completions"
EXEC_STATUS_PATH = "/api/public/v1/sessions/%s/execution_status"
SESSION_LIST_PATH = "/api/public/v1/session_list"
#: 用量明细：智点收支流水（`since` / `before` 是 `YYYY-MM-DD`，双向游标）
TRANSACTIONS_PATH = "/api/public/v1/credits/transaction_summary"
#: 使用日志：该账号的 agent run 记录（上游侧的「调用明细」）
RUN_RECORDS_PATH = "/api/public/v1/agents/run_records"

#: 会话/run 缓存 TTL：上游按 run 计费，一个 run 内多次调用只扣一次智点。
RUN_TTL = 3600

#: 模型目录缓存（上游 plans 变化不频繁）。
CATALOG_TTL = 600

#: 上游对外 timeout：对话按 600s（推理模型可能很久），账号面 30s。
CHAT_TIMEOUT = 600.0
API_TIMEOUT = 30.0

#: 提示词字节预算（上游按 token 限量，超了只回「AI服务异常」不说原因）。
MAX_PROMPT_KB = 320
MAX_MESSAGE_KB = 48


def _kb(name: str, default: int, floor: int) -> int:
    try:
        value = int(os.getenv(name) or default)
    except (TypeError, ValueError):
        return default
    return value if value >= floor else floor


def max_prompt_bytes() -> int:
    return _kb("ADMIN_WPS_LINGXI_MAX_PROMPT_KB", MAX_PROMPT_KB, 32) * 1024


def max_message_bytes() -> int:
    return _kb("ADMIN_WPS_LINGXI_MAX_MESSAGE_KB", MAX_MESSAGE_KB, 4) * 1024


#: 旧版固定设备号，**只在台账不可用时的兜底**保留。正常路径走 device_pool。
DEFAULT_DEVICE_ID = hashlib.sha256(b"magpie-lingxi-device").hexdigest()

#: 兼容别名：还有地方按常量引用。
DEVICE_ID = DEFAULT_DEVICE_ID


def account_seed(cookie: str) -> str:
    """从归一 Cookie 里挖出「这个账号是谁」—— 设备台账的键。

    优先 `uid`（上游下发的账号 id，最稳），其次 `wps_sid` 的尾段。
    两者都没有就返回空串：那时**不能**凭空造一台设备（否则同一进程里
    所有「无键」请求会共用一个临时值，反而制造新的关联）。
    """
    parts = {}
    for part in (cookie or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name.strip() and value.strip():
            parts[name.strip()] = value.strip()
    uid = (parts.get("uid") or "").strip()
    if uid:
        return "uid:" + uid
    sid = (parts.get("wps_sid") or "").strip()
    if sid:
        return "sid:" + sid[-16:]
    return ""


def identity_of(cookie: str) -> dict:
    """这台「设备」的身份：`x-kso-device-id`（MAC）+ WPSUA 用的 machineId。

    来自 [`device_pool`](device_pool.py) 的**按账号绑定台账**，不是现推的：

    * 一次分配、落盘、之后恒定 —— 换号不换设备，换设备必须显式 `--rotate`
    * 生成值随机，算法公开也推不出来（旧实现是 `sha256("wps-lingxi-device:" + uid)`，
      可被任何知道 uid 的人复现，等于把「这批号同属一个操作者」交出去）
    * MAC 形态是 Windows 网卡的样子（小写短横线），首字节单播位清零

    台账见 [`device_pool.py`](device_pool.py)，CLI：
    `python -m admin.platform.wps_lingxi.core.device_pool --status`
    """
    try:
        return device_pool.for_account(account_seed(cookie))
    except Exception:  # noqa: BLE001 - 台账坏了也不能让请求发不出去
        logger.warning("设备台账不可用，回落临时设备号", exc_info=True)
        return {"device_id": device_pool.generate_mac(),
                "machine_id": device_pool.generate_machine_id(),
                "source": "error-fallback"}


def device_id_for(cookie: str) -> str:
    """只要 MAC。保留这个薄封装，调用点多，不值得全改。"""
    return identity_of(cookie)["device_id"]


def wpsua(identity: dict | None = None, cookie: str = "") -> str:
    """`wpsua` Cookie：base64(`WPSUA/1.0 (Lingxi:<ver>; windows:<build>; <mid>:<b64(host)>)`)。

    主进程 `Yde()` 生成，注入方式和 `x-kso-*` 一样 —— **拼进 Cookie**，
    不是独立 header。缺了它，上游看到的是「有 kso 头、没有 wpsua」的半套指纹。

    `machineId` 是**账号绑定的那台设备**的，不是宿主机的：一台设备一个号，
    两者必须同源，否则同一个请求里两个设备标识互相打架。
    """
    if identity is None:
        identity = identity_of(cookie)
    try:
        host = socket.gethostname() or "LINGXI-PC"
    except Exception:  # noqa: BLE001
        host = "LINGXI-PC"
    name = base64.urlsafe_b64encode(host.encode("utf-8")).decode("ascii")
    mid = str(identity.get("machine_id") or "").strip() or device_pool.generate_machine_id()
    raw = "WPSUA/1.0 (Lingxi:%s; windows:%s; %s:%s)" % (
        APP_VERSION, WINDOWS_BUILD, mid, name)
    return base64.b64encode(raw.encode("utf-8")).decode("ascii")



def base_of(realm: str = "") -> str:
    """账号面 base，允许环境变量覆盖（联调/回归用）。"""
    value = (os.getenv("ADMIN_WPS_LINGXI_BASE") or "").strip()
    return (value or BASE).rstrip("/")


def chat_bases(realm: str = "") -> tuple[str, ...]:
    """对话通路的回落顺序。

    `ADMIN_WPS_LINGXI_CHAT_BASES` 可覆盖成逗号分隔列表（联调/回归用）。
    """
    value = (os.getenv("ADMIN_WPS_LINGXI_CHAT_BASES") or "").strip()
    if value:
        items = [item.strip().rstrip("/") for item in value.split(",") if item.strip()]
        if items:
            return tuple(items)
    return CHAT_BASES


def account_bases(realm: str = "") -> tuple[str, ...]:
    value = (os.getenv("ADMIN_WPS_LINGXI_BASE") or "").strip()
    if value:
        return (value.rstrip("/"), )
    return ACCOUNT_BASES


# ---------------------------------------------------------------------------
# Cookie 与请求头
# ---------------------------------------------------------------------------
def desktop_cookie(cookie: str) -> str:
    """在归一 Cookie 后追加客户端指纹（桌面客户端伪装）。

    2026-12-01 对齐 1.3.52 的注入方式 —— 主进程 `aue()` 是把这些**拼进
    Cookie 头**，不是当独立 header 发：

        x-kso-app-name / x-kso-app-version / x-kso-device-id / wpsua

    1.3.52 起客户端还会带 `x-kso-device-code` / `x-kso-device-report-code`
    / `x-kso-device-signature` 三项，那是原生 SDK（`ksoframework.node`）
    拿 `plussvr.wps.cn` 签发的 device_code 现签出来的，纯 Python 侧复现不了，
    见 `docs/wps-lingxi-1.3.52-diff.md`「还差的第 4 项」。

    `ADMIN_WPS_LINGXI_NO_KSO=1` 时整段不追加（排障用：有些账号在
    不带 kso 时反而更稳，带上就走审核）。
    """
    if (os.getenv("ADMIN_WPS_LINGXI_NO_KSO") or "").strip() == "1":
        return cookie
    # 身份只查一次：`x-kso-device-id` 和 `wpsua` 里的 machineId 必须同源，
    # 分两次调用虽然结果一样，但一次请求里多读一次台账没有必要。
    identity = identity_of(cookie)
    stamp = (
        "x-kso-app-name=win-lingxi-desktop; "
        "x-kso-app-version=%s; "
        "x-kso-device-id=%s; "
        "wpsua=%s" % (APP_VERSION, identity["device_id"], wpsua(identity))
    )
    base = (cookie or "").strip().rstrip(";")
    return "%s; %s" % (base, stamp) if base else stamp


def cookie_region(cookie: str) -> str:
    """从归一 Cookie 里挖出 `copilot_server_branch`（灰度标记）。"""
    for part in (cookie or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name.strip() == "copilot_server_branch":
            return value.strip()
    return ""


def account_headers(cookie: str, base: str) -> dict:
    """账号面请求头（profile / balance / tasks / plans / claim）。"""
    return {
        "Cookie": desktop_cookie(cookie),
        "User-Agent": USER_AGENT,
        "Referer": base + "/",
        "Accept": "application/json",
    }


def agent_headers(cookie: str, base: str, extra: dict | None = None) -> dict:
    """agent 面请求头（建会话 / 领 run / 对话）。"""
    headers = {
        "Cookie": desktop_cookie(cookie),
        "Content-Type": "application/json",
        "X-Client-Type": CLIENT_TYPE,
        "X-Client-Lang": CLIENT_LANG,
        "X-Cc-Agent-Type": CLIENT_TYPE,
        "X-Request-Id": str(uuid.uuid4()),
        "Referer": base + "/",
        "User-Agent": USER_AGENT,
    }
    region = cookie_region(cookie)
    if region:
        headers["X-Cc-Region"] = region
    if extra:
        headers.update(extra)
    return headers


def plain_headers(cookie: str, base: str) -> dict:
    """执行状态上报面：只有 Cookie / Content-Type / User-Agent。"""
    return {
        "Cookie": desktop_cookie(cookie),
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }


# ---------------------------------------------------------------------------
# 内置模型快照（未登录 / 目录不可达时兜底，与客户端 1.3.31 一致）
# ---------------------------------------------------------------------------
DEFAULT_MODELS = (
    {"id": "auto", "name": "自动推荐 (Auto)", "context": 1048576,
     "multiplier": "1.0x", "reasoning": True, "vision": False},
    {"id": "deepseek-v4.1-flash", "name": "DeepSeek V4.1 Flash", "context": 1048576,
     "multiplier": "0.12x", "reasoning": True, "vision": True},
    {"id": "deepseek-v4-flash-0731", "name": "DeepSeek V4 Flash", "context": 1048576,
     "multiplier": "0.09x", "reasoning": True, "vision": False},
    {"id": "deepseek-v4-pro-0813", "name": "DeepSeek V4 Pro", "context": 1048576,
     "multiplier": "0.40x", "reasoning": True, "vision": False},
    {"id": "kimi-k3", "name": "Kimi-K3", "context": 1048576,
     "multiplier": "1.60x", "reasoning": True, "vision": True},
    {"id": "GLM-5.3", "name": "GLM-5.3", "context": 1048576,
     "multiplier": "0.75x", "reasoning": True, "vision": False},
    {"id": "GLM-5.3-Flash", "name": "GLM-5.3-Flash", "context": 1048576,
     "multiplier": "0.11x", "reasoning": True, "vision": True},
    {"id": "qwen3.8_max", "name": "Qwen3.8-Max", "context": 1048576,
     "multiplier": "0.80x", "reasoning": True, "vision": True},
    {"id": "qwen3.8_flash", "name": "Qwen3.8-Flash", "context": 1048576,
     "multiplier": "0.08x", "reasoning": True, "vision": True},
    {"id": "minimax_m3", "name": "MiniMax-M3", "context": 1048576,
     "multiplier": "0.20x", "reasoning": False, "vision": True},
    {"id": "doubao_seed_2_1_pro_260628", "name": "Doubao-Seed-2.1 Pro",
     "context": 262144, "multiplier": "0.50x", "reasoning": True, "vision": True},
    {"id": "mimo-v2.6-pro", "name": "Xiaomi MiMo-V2.6 Pro", "context": 1048576,
     "multiplier": "0.10x", "reasoning": False, "vision": True},
    {"id": "plan_pro", "name": "Pro 模式 (深度推理)", "context": 1048576,
     "multiplier": "1.0x", "reasoning": True, "vision": False},
    {"id": "plan_max", "name": "Max 模式 (复杂任务)", "context": 1048576,
     "multiplier": "1.0x", "reasoning": True, "vision": False},
)


def default_catalog() -> list[dict]:
    """内置快照 → 统一的模型列表形状。"""
    out = []
    for item in DEFAULT_MODELS:
        out.append({
            "id": item["id"],
            "name": item["name"],
            "description": "",
            "context_window": item["context"],
            "max_tokens": 65536,
            "multiplier": item["multiplier"],
            "reasoning": bool(item["reasoning"]),
            "vision": bool(item["vision"]),
            "default": item["id"] == DEFAULT_MODEL,
        })
    return out