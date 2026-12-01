"""Loomy 的「设备串」：`devid`（2026-11-30）。

## Loomy 没有 qimei / IMEI

它是 Electron 桌面端，走的是信飞（xfyun）那套账号网关，设备位只有
`base.devid` 一个字段：

    POST /login/...  body {"base": {..., "devid": "web-xxxxxxxxxxxxxxxx"}, ...}

- **chat 链路不发 devid** —— 模型请求只看 `Authorization` / `token` 两个头
  （见 `endpoints.chat_headers`，另外带 ChatId/MsgId 归因头）。
- **登录 / 注册 / 短信 / 续期**才带，客户端默认值是 `web`。

客户端还有另一套 `loomy-campus-*` 的 deviceId，那是**校园推广/邀请码**用的
（`campus-device-id-service.js`），和账号风控不是一回事。

## 为什么这件事重要

`xfyun.DEFAULT_DEVID = "web"`。账号的 `auth_json.devid` 为空时，登录/续期
就回落到这个常量 —— **N 个号同时挂在同一个 `web` 上**，这是上游最容易看到的
「同一设备多开」特征。2026-11-30 审计：39 个号里 **38 个 devid 为空**，
唯一有值的那个还是历史随机值。

而 Loomy 一直不给 chat 带设备位，IP 又是同一个出口 —— 于是 11 个 active 号
从上游看就是「同一个 IP + 同一个 UA + 同一个 devid」的一批号，
被批量降级（`/models` 只剩 spark-x2.6）是迟早的事。

## 这里做什么

给每个号派生一个**确定性的** `web-<16hex>`：

    sha256("loomy-devid-v1:<realm>|<uid or id:<id>>|<id>")[:16]

同一账号永远得到同一个值（进程重启、换机器都一样），不同账号一定不同。
已有值的号**不动**（那些值可能是客户端签发 session 时用的，改掉反而像换设备）。
"""
from __future__ import annotations

import hashlib
import json

#: 派生盐。**不能改** —— 改了所有号的 devid 都会漂移。
SALT = "loomy-devid-v1"

#: 上游/客户端默认值：所有没配 devid 的号共用它。
DEFAULT_DEVID = "web"

#: 合法形态（信飞体系里客户端自己发的就是 `web-<hex>`）。
PREFIX = "web-"


def device_id_for(account) -> str:
    """按账号派生**稳定**的 devid。同一号永远同值，不同号必不同。"""
    realm = str(getattr(account, "domain", "") or "cn")
    uid = str(getattr(account, "uid", "") or "").strip()
    account_id = int(getattr(account, "id", 0) or 0)
    seed = "%s|%s|%d" % (realm, uid or ("id:%d" % account_id), account_id)
    digest = hashlib.sha256(("%s:%s" % (SALT, seed)).encode("utf-8")).hexdigest()
    return PREFIX + digest[:16]


def device_id_of(account) -> str:
    """这个号当前生效的 devid：已配置 → 用配置的；否则用派生值（不落库）。"""
    from admin.platform.loomy.services import accounts as loomy_accounts

    data = loomy_accounts.credentials_of(account)
    value = str(data.get("devid") or "").strip()
    if value and value.lower() != DEFAULT_DEVID:
        return value
    return device_id_for(account)


def ensure_device_id(db, account) -> str:
    """缺失 / 等于默认 `web` 时补齐并落库，返回最终值。

    已有自定义值的号**保持不变**：它的 session 可能就是那个 devid 签发的，
    改掉等于让上游看到「同一个账号换设备」。
    """
    from admin.platform.loomy.services import accounts as loomy_accounts

    data = loomy_accounts.credentials_of(account)
    current = str(data.get("devid") or "").strip()
    if current and current.lower() != DEFAULT_DEVID:
        return current
    value = device_id_for(account)
    data["devid"] = value
    account.auth_json = json.dumps(data, ensure_ascii=False)
    try:
        db.commit()
    except Exception:  # noqa: BLE001 - 写失败不影响调用方（内存里已生效）
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
    return value


def backfill(db, *, realm: str = "", commit: bool = True) -> dict:
    """给所有缺 devid 的号补齐（幂等）。返回统计。"""
    from admin.models import Account
    from admin.platform.loomy.services import accounts as loomy_accounts

    query = db.query(Account).filter(Account.platform == loomy_accounts.PLATFORM)
    if realm:
        query = query.filter(Account.domain == realm)
    filled = skipped = 0
    seen: dict[str, list[int]] = {}
    for account in query.all():
        data = loomy_accounts.credentials_of(account)
        current = str(data.get("devid") or "").strip()
        if current and current.lower() != DEFAULT_DEVID:
            skipped += 1
            seen.setdefault(current, []).append(int(account.id or 0))
            continue
        value = device_id_for(account)
        data["devid"] = value
        account.auth_json = json.dumps(data, ensure_ascii=False)
        seen.setdefault(value, []).append(int(account.id or 0))
        filled += 1
    if commit and filled:
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            raise
    shared = {k: v for k, v in seen.items() if len(v) > 1}
    return {"filled": filled, "skipped": skipped,
            "unique": len(seen), "shared": shared}


def summary(db, *, realm: str = "") -> dict:
    """体检：多少号有独立 devid、有没有重复、多少还在用默认 `web`。"""
    from collections import Counter

    from admin.models import Account
    from admin.platform.loomy.services import accounts as loomy_accounts

    query = db.query(Account).filter(Account.platform == loomy_accounts.PLATFORM,
                                     Account.status == "active")
    if realm:
        query = query.filter(Account.domain == realm)
    counts: Counter = Counter()
    missing: list[int] = []
    for account in query.all():
        data = loomy_accounts.credentials_of(account)
        value = str(data.get("devid") or "").strip()
        if not value or value.lower() == DEFAULT_DEVID:
            missing.append(int(account.id or 0))
            value = DEFAULT_DEVID
        counts[value] += 1
    duplicated = {k: v for k, v in counts.items() if v > 1}
    return {
        "active": sum(counts.values()),
        "unique_devids": len(counts),
        "missing": missing,
        "shared": duplicated,
        "default_web": counts.get(DEFAULT_DEVID, 0),
    }
