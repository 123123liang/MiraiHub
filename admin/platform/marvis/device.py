"""Marvis 的设备身份：`qimei36`。

来源优先级（只读，绝不新建）：

1. `core/qimei_table.json` 真值表（真机登记过的号）；
2. `core/qimei_pool.json` 台账里 `owners` 反查；
3. `uskey.qimei_for(uid)` 派生（没有台账时兜底）。

一次 `describe()` 只读一遍台账 —— 账号列表一页 50 个号，按行读文件会很慢。
"""
from __future__ import annotations

import logging

from admin.device_identity import EMPTY, row

logger = logging.getLogger("admin.platform.marvis.device")


def _ledger() -> tuple[dict[str, str], dict]:
    """读一遍真值表与池台账；读不到就当空（列表照常出）。"""
    from admin.platform.marvis.core import qimei_assign

    try:
        state = qimei_assign.load_state()
    except Exception:  # noqa: BLE001 - 台账坏了就全走派生，不影响列表
        logger.warning("marvis 设备台账不可读，回退到派生值", exc_info=True)
        return {}, {}
    table = {str(k): str(v) for k, v in (state.table or {}).items()
             if isinstance(v, str)}
    return table, (state.pool or {})


def describe(accounts) -> dict:
    from admin.platform.marvis.core import qimei_assign, uskey

    table, pool = _ledger()
    out: dict = {}
    for acc in accounts or []:
        if getattr(acc, "id", None) is None:
            continue
        uid = str(acc.uid or "").strip()
        key = qimei_assign.normalize_uid(uid)
        value = table.get(key) or ""
        source = "assigned" if value else ""
        if not value and pool:
            # 池台账里 owners 反向查一遍（真值表只登记真机，池里可能有更多）
            for qimei, entry in pool.items():
                owners = {str(o).strip().upper() for o in (entry.get("owners") or [])}
                if key and key in owners:
                    value, source = qimei, "pool"
                    break
        if not value and uid:
            try:
                value, source = uskey.qimei_for(uid), "derived"
            except Exception:  # noqa: BLE001
                value, source = "", ""
        out[acc.id] = row(value, source)
    return out


def describe_one(acc) -> dict:
    return describe([acc]).get(getattr(acc, "id", None), dict(EMPTY))
