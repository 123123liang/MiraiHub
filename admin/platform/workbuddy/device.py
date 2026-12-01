"""默认平台（WorkBuddy）的设备身份：`qimei36`。

来源优先级：凭证里的显式值（真机导出）> 按 uid 派生。
导出型凭证带的是上游真值，必须优先；派生只用于补充。
"""
from __future__ import annotations

import logging

from admin.device_identity import EMPTY, row

logger = logging.getLogger("admin.platform.workbuddy.device")


def describe_one(acc) -> dict:
    from admin.platform.workbuddy.core import qimei

    explicit = ""
    try:
        explicit = qimei.from_credential(acc.auth_json or "")
    except Exception:  # noqa: BLE001
        explicit = ""
    if explicit:
        return row(explicit, "credential")
    value = ""
    try:
        value = qimei.resolve(uid=str(acc.uid or ""))
    except Exception:  # noqa: BLE001
        value = ""
    return row(value, "derived" if value else "")


def describe(accounts) -> dict:
    out: dict = {}
    for acc in accounts or []:
        if getattr(acc, "id", None) is None:
            continue
        out[acc.id] = describe_one(acc)
    return out


__all__ = ["describe", "describe_one", "EMPTY"]
