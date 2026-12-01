"""MobileClaw 本机扫描：只读客户端登录态，**不把凭证给前端**。

## 为什么不把 token 交给前端

`accessToken` / `refreshToken` 是可直接调用上游的凭据。扫描只回
「谁登录了、什么时候到期、有没有续期能力」；真要导入时后端自己再读一次
同一份文件（`accounts.import_local`），前端不需要中转任何密文。

## 三层判据（扫描要能说清卡在哪一层）

| 现象 | `error_kind` | 用户该做什么 |
|---|---|---|
| 没有 `config.json` | `no_client` | 装客户端 / 检查路径覆盖 |
| 有文件但 token 空 | `no_login` | 在客户端里登录一次 |
| 有密文但解不开 | `decrypt` | 换个 Windows 账户登录，或手工粘贴凭证 |
| 解开了、token 过期 | 正常项（`expires_in` < 0） | 点「导入」会自动续期 |

区分这四种，比给一个空列表有用得多 —— 空列表会被理解成「功能没做」。
"""
from __future__ import annotations

import logging
import time

from admin.platform.mobileclaw.core import crypto, endpoints, paths

logger = logging.getLogger("admin.platform.mobileclaw.scan")

PLATFORM = endpoints.PLATFORM


def mask(value: str, keep: int = 4) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= keep * 2:
        return text[:keep] + "***"
    return text[:keep] + "*" * 8 + text[-keep:]


def installed_dirs() -> list[str]:
    """客户端数据目录（存在的才返回）。"""
    found: list[str] = []
    for path in paths.data_dir_candidates(all_matches=True):
        if path not in found:
            found.append(path)
    for path in paths.install_dirs():
        if path not in found:
            found.append(path)
    return found


def _expires_in(expires_at: int) -> int:
    if not expires_at:
        return 0
    try:
        return int(expires_at - time.time())
    except (TypeError, ValueError):
        return 0


def discover() -> dict:
    """扫描本机登录态（**不含 token**）。"""
    files = paths.config_files()
    items: list[dict] = []
    hint = ""
    error = ""
    kind = ""

    if not files:
        kind = "no_client"
        error = "没有找到 MobileClaw 客户端配置"
        hint = ("预期位置：%APPDATA%\\%s\\config.json。"
                "请先安装并登录 MobileClaw 客户端；"
                "装在非默认位置时可用环境变量 MOBILECLAW_USER_DATA_DIR 指定。"
                % endpoints.APP_DIR_NAME)
    for path in files:
        try:
            data = crypto.load(path)
        except crypto.CredentialError as exc:
            # 一份坏了不影响另一份；保留第一条错误原因给用户看
            if not kind:
                kind = exc.kind
                error = exc.message
                hint = exc.message
            continue
        except Exception as exc:  # noqa: BLE001 - 单个文件异常不该炸整次扫描
            logger.debug("扫描 %s 异常", path, exc_info=True)
            if not kind:
                kind = "error"
                error = str(exc)[:160]
            continue
        token = str(data.get("token") or "")
        refresh = str(data.get("refreshToken") or "")
        from admin.platform.mobileclaw.services import accounts as acc

        expires_at = acc.expires_at_of({"token": token} or {"token": refresh})
        items.append({
            "source": path,
            "config_path": path,
            "uid": str(data.get("userId") or ""),
            "mc_id": str(data.get("mcId") or ""),
            "user_name": str(data.get("userName") or ""),
            "phone_mask": str(data.get("phoneMask") or mask(data.get("phone"))),
            "pkg": endpoints.DEFAULT_PKG,
            "ai_provider": str(data.get("aiProvider") or ""),
            "client_version": str(data.get("version") or endpoints.CLIENT_VERSION),
            "device_id": str(data.get("deviceId") or ""),
            "has_token": bool(token),
            "has_refresh": bool(refresh),
            "expires_at": expires_at or None,
            "expires_in": _expires_in(expires_at),
            "can_refresh": bool(refresh and data.get("deviceId")),
            "inner_staff": bool(data.get("innerStaff")),
        })
        if not token and not refresh:
            hint = hint or "客户端已安装但没有登录态，请在 MobileClaw 里登录一次"
            if not kind:
                kind = "no_login"
        elif not refresh:
            hint = hint or "登录态缺少 refreshToken，导入后 1 小时就会失效"

    return {
        "platform": PLATFORM,
        "config_root": files[0] if files else "",
        "data_dirs": installed_dirs(),
        "items": items,
        "can_import": any(item["has_token"] or item["has_refresh"] for item in items),
        "models": [],
        "hint": hint,
        "error": error,
        "error_kind": kind,
    }
