"""WPS 灵犀的设备身份：`x-kso-device-id`（网卡 MAC）。

权威来源是 `core/device_pool.json` 台账，key 由 Cookie 派生（`endpoints.account_seed`）。
**只查不建**：列表页翻一页不应该给账号凭空造一台设备。
"""
from __future__ import annotations

import json
import logging

from admin.device_identity import EMPTY, row

logger = logging.getLogger("admin.platform.wps_lingxi.device")


def _seed(account) -> str:
    from admin.platform.wps_lingxi.core import endpoints

    cookie = ""
    try:
        data = json.loads(account.auth_json or "{}")
        cookie = str(data.get("cookie") or "")
    except Exception:  # noqa: BLE001 - 凭证不是 JSON 就等于没设备
        cookie = ""
    try:
        return endpoints.account_seed(cookie)
    except Exception:  # noqa: BLE001
        logger.debug("灵犀设备种子计算失败", exc_info=True)
        return ""


def describe_one(acc) -> dict:
    from admin.platform.wps_lingxi.core import device_pool

    key = _seed(acc)
    if not key:
        return row("")
    try:
        identity = device_pool.lookup(key)
    except Exception:  # noqa: BLE001
        logger.warning("灵犀设备台账不可读", exc_info=True)
        return row("")
    if identity is None:
        return row("", "unassigned")
    return row(identity["device_id"], identity.get("source") or "",
               identity.get("created_at"), identity.get("rotated_at"))


def describe(accounts) -> dict:
    out: dict = {}
    for acc in accounts or []:
        if getattr(acc, "id", None) is None:
            continue
        out[acc.id] = describe_one(acc)
    return out


__all__ = ["describe", "describe_one", "EMPTY"]
