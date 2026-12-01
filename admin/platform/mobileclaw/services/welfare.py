"""活动奖励领取与每日签到（`token-welfare`）。

## 三档活动（客户端写死的码，别改）

| 码 | 名称 | 发放量 | 频率 |
|---|---|---|---|
| `1001` | 注册礼 | 25,000,000 token | 一次性 |
| `1002` | 每月登录礼 | 10,000,000 token | 每月 |
| `1003` | 每日打卡礼 | 1,000,000 token | 每天 ← **就是「每日签到」** |

客户端把这三条做成同一个 `qC` 服务，只换 `activityCode`：

    POST /desktop/manager/token-welfare/status   {"activityCodes":["1001","1002","1003"]}
    POST /desktop/manager/token-welfare/claim    {"activityCode":"1003"}
    POST /desktop/manager/token-welfare/balance  {"queryStatus":"VALID"}

## 三个坑

1. **`400002 已领取` 是成功**。定时任务每天都会撞到它（今天已经点过签到、
   或者昨晚的定时任务在零点前跑过）。把它当失败，会得到一条「每天签到
   都失败」的假告警。
2. **状态查询返回的是数组，不是对象**：`{"code":200,"success":true,"data":[...]}`。
   按对象取 `data.claimed` 永远拿不到。
3. **额度由活动发放**：这个平台没有「月付套餐额度」，只有 `credits/v2/exp-credit`
   里那一坨 token。所以「签到成功」之后**必须顺手刷一次额度**，否则面板上
   余额要等到下一次后台刷新才动 —— 用户会以为没领到。

## 任务返回形状

与其他平台一致：`{"ok", "summary", "items", "probed", "refreshed", "failed"}`。
`items` 每项含 `account_id` / `activity_code` / `tokens` / `reason` / `ok`。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime

from sqlalchemy.orm import Session

from admin.models import Account
from admin.platform.mobileclaw.core import client, endpoints
from admin.platform.mobileclaw.services import accounts as acc

logger = logging.getLogger("admin.platform.mobileclaw.welfare")

PLATFORM = endpoints.PLATFORM

#: 每日签到只管这一档（另外两档是「一次性 / 每月」，不该每天去撞）
DAILY_CODES = (endpoints.ACTIVITY_DAILY,)
#: 「领取全部活动奖励」管这三档
ALL_CODES = endpoints.ACTIVITY_CODES


def label_of(code: str) -> str:
    return endpoints.ACTIVITY_LABELS.get(str(code), str(code))


def _as_int(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _persist_state(db: Session, account: Account, *, claimable=None,
                   daily_claimed=None) -> None:
    """把活动状态写进 `credits_snapshot`（概览卡片读它，**不现查上游**）。

    为什么不在概览里现查：卡片是面板每次刷新都渲染的，N 个号就是 N 次
    上游请求。这里「领的时候顺手记一笔」，概览只读快照。
    """
    try:
        snapshot = acc.snapshot_of(account)
        if claimable is not None:
            snapshot["pending_activities"] = int(claimable)
        if daily_claimed is not None:
            snapshot["daily_claimed"] = bool(daily_claimed)
        snapshot["activities_synced_at"] = datetime.utcnow().isoformat() + "Z"
        account.credits_snapshot = json.dumps(snapshot, ensure_ascii=False)[:20000]
        db.commit()
    except Exception:  # noqa: BLE001 - 记账式操作，失败不影响领取结论
        logger.debug("活动状态落库失败 acc=%s", getattr(account, "id", 0),
                     exc_info=True)


# ---------------------------------------------------------------------------
# 单账号
# ---------------------------------------------------------------------------
def activity_report(db: Session, account: Account) -> dict:
    """查三档活动的领取状态与明细（合并两个接口）。"""
    data = acc.ensure_token(db, account)
    token = acc.token_of(data)
    realm = acc.realm_of(account)
    account_id = int(account.id or 0)
    status_rows = client.welfare_status(token, ALL_CODES, realm=realm,
                                        account_id=account_id)
    try:
        balance_rows = client.welfare_balance(token, query_status="VALID",
                                              realm=realm, account_id=account_id)
    except client.UpstreamError as exc:
        logger.debug("活动明细查询失败 acc=%s: %s", account_id, exc.message)
        balance_rows = []
    by_code = {}
    for row in balance_rows:
        code = str(row.get("activityCode") or "")
        if not code:
            continue
        item = by_code.setdefault(code, {"received": 0, "remaining": 0,
                                         "receive_time": "", "expire_time": ""})
        item["received"] += _as_int(row.get("receivedTokenAmount"))
        item["remaining"] += _as_int(row.get("remainingToken"))
        item["receive_time"] = item["receive_time"] or str(row.get("receiveTime") or "")
        item["expire_time"] = item["expire_time"] or str(row.get("expireTime") or "")
    status_map = {str(row.get("activityCode") or ""): row for row in status_rows}
    out = []
    for code in ALL_CODES:
        status = status_map.get(code) or {}
        detail = by_code.get(code) or {}
        claimed = str(status.get("claimStatus") or "").upper() == "CLAIMED"
        out.append({
            "activity_code": code,
            "label": label_of(code),
            "activity_name": str(status.get("activityName") or label_of(code)),
            "claimed": claimed,
            "claim_status": str(status.get("claimStatus") or ""),
            "consecutive_days": status.get("consecutiveDays"),
            "default_tokens": endpoints.ACTIVITY_DEFAULT_TOKENS.get(code, 0),
            "received_tokens": int(detail.get("received") or 0),
            "remaining_tokens": int(detail.get("remaining") or 0),
            "receive_time": str(detail.get("receive_time") or ""),
            "expire_time": str(detail.get("expire_time") or ""),
        })
    claimable = [row["activity_code"] for row in out if not row["claimed"]]
    daily = next((row for row in out
                  if row["activity_code"] == endpoints.ACTIVITY_DAILY), {})
    _persist_state(db, account, claimable=len(claimable),
                   daily_claimed=bool(daily.get("claimed")))
    return {"ok": True, "account_id": account_id, "account": account.name,
            "activities": out, "claimable": claimable}


def claim_one(db: Session, account: Account, code: str) -> dict:
    """领一档。**已领取也算成功**（`already=True`）。"""
    data = acc.ensure_token(db, account)
    try:
        result = client.welfare_claim(acc.token_of(data), str(code),
                                      realm=acc.realm_of(account),
                                      account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        return {"ok": False, "activity_code": str(code), "label": label_of(code),
                "tokens": 0, "reason": str(exc.message or "")[:160],
                "already": False}
    detail = result.get("data") if isinstance(result.get("data"), dict) else {}
    tokens = _as_int(detail.get("receivedTokenAmount")) \
        or endpoints.ACTIVITY_DEFAULT_TOKENS.get(str(code), 0)
    return {
        "ok": bool(result.get("ok")),
        "activity_code": str(code),
        "label": label_of(code),
        "already": bool(result.get("already")),
        "tokens": tokens if result.get("ok") else 0,
        "receive_time": str(detail.get("receiveTime") or ""),
        "expire_time": str(detail.get("expireTime") or ""),
        "code": result.get("code"),
        "reason": "" if result.get("ok") else str(result.get("message") or "领取失败")[:160],
    }


def claim_account(db: Session, account: Account, codes=ALL_CODES,
                  *, refresh_quota: bool = True) -> dict:
    """给**一个号**领一组活动，并（默认）顺手刷一次额度。"""
    items: list[dict] = []
    gained = 0
    total = len(tuple(codes))
    for code in codes:
        item = claim_one(db, account, code)
        items.append(item)
        if item.get("ok") and not item.get("already"):
            gained += int(item.get("tokens") or 0)
    if refresh_quota:
        try:
            acc.sync_quota(db, account)
        except Exception:  # noqa: BLE001 - 刷额度失败不影响领取结论
            logger.debug("领取后刷额度失败 acc=%s", account.id, exc_info=True)
    daily = next((item for item in items
                  if str(item.get("activity_code")) == endpoints.ACTIVITY_DAILY), {})
    if daily:
        _persist_state(db, account, daily_claimed=bool(daily.get("ok")))
    ok_all = all(item.get("ok") for item in items) if items else False
    claimed = [item for item in items if item.get("ok") and not item.get("already")]
    summary = "领取 %d/%d 档" % (len(claimed), total) if total else "无活动"
    if gained:
        summary += "，到账 %s token" % "{:,}".format(gained)
    return {
        "ok": ok_all,
        "account_id": int(account.id or 0),
        "account": account.name,
        "items": items,
        "claimed": len(claimed),
        "gained_tokens": gained,
        "balance_remain": int(account.balance_remain or 0),
        "summary": summary,
    }


def checkin_account(db: Session, account: Account) -> dict:
    """单号「每日签到」= 领 `1003`。"""
    result = claim_account(db, account, DAILY_CODES)
    items = result.get("items") or []
    first = items[0] if items else {}
    if first.get("ok"):
        if first.get("already"):
            reason = "今日已签到（%s）" % label_of(endpoints.ACTIVITY_DAILY)
        else:
            reason = "签到成功 %s token" % "{:,}".format(int(first.get("tokens") or 0))
    else:
        reason = str(first.get("reason") or "签到失败")
    return {**result, "task": "checkin", "supported": True,
            "reason": reason, "summary": reason}


# ---------------------------------------------------------------------------
# 全池任务
# ---------------------------------------------------------------------------
def _accounts(db: Session, realm: str = "") -> list[Account]:
    query = db.query(Account).filter(Account.platform == PLATFORM)
    if realm:
        query = query.filter(Account.domain == realm)
    return query.order_by(Account.id.asc()).all()


def _run_for_pool(db: Session, codes, *, realm: str = "",
                  only_status: str = "active") -> dict:
    rows = _accounts(db, realm)
    if only_status:
        rows = [row for row in rows if (row.status or "active") == only_status]
    if not rows:
        return {"ok": True, "task": "", "items": [], "probed": 0, "refreshed": 0,
                "failed": [], "skipped": 0,
                "summary": "没有可用的 MobileClaw 账号"}

    items: list[dict] = []
    failed: list[dict] = []
    gained = 0
    claimed = 0
    already = 0
    skipped = 0
    for account in rows:
        try:
            info = acc.credentials_of(account)
            if not acc.token_of(info) and not acc.refresh_of(info):
                skipped += 1
                continue
            result = claim_account(db, account, codes)
        except client.UpstreamError as exc:
            failed.append({"account_id": account.id, "account": account.name,
                           "error": str(exc.message or "")[:120]})
            continue
        except Exception as exc:  # noqa: BLE001 - 单号失败不影响整批
            logger.exception("MobileClaw 活动领取异常 acc=%s", account.id)
            failed.append({"account_id": account.id, "account": account.name,
                           "error": str(exc)[:120]})
            continue
        gained += int(result.get("gained_tokens") or 0)
        claimed += int(result.get("claimed") or 0)
        for item in result.get("items") or []:
            if item.get("already"):
                already += 1
            if not item.get("ok"):
                failed.append({"account_id": account.id, "account": account.name,
                               "error": "%s：%s" % (item.get("label"),
                                                    item.get("reason") or "领取失败")})
            items.append({"account_id": account.id, "account": account.name,
                          **item})
    summary_parts = []
    if claimed:
        summary_parts.append("新领 %d 档" % claimed)
    if gained:
        summary_parts.append("到账 %s token" % "{:,}".format(gained))
    if already:
        summary_parts.append("%d 档本期已领" % already)
    if skipped:
        summary_parts.append("%d 个号缺凭证已跳过" % skipped)
    if failed:
        summary_parts.append("%d 条失败" % len(failed))
    return {
        "ok": not failed,
        "items": items,
        "probed": len(rows),
        "refreshed": claimed,
        "failed": failed[:50],
        "skipped": skipped,
        "gained_tokens": gained,
        "at": datetime.utcnow().isoformat() + "Z",
        "summary": "，".join(summary_parts) or "没有可领取的活动",
    }


def run_daily_checkin(db: Session, schedule=None) -> dict:
    """**每日签到**任务：全池领 `1003 每日打卡礼`。

    名字对齐客户端语义（「每日打卡礼」就是签到），返回里也写清
    「今日已签到」与「签到成功 N token」的区别 —— 两者都是 `ok=True`。
    """
    realm = str(getattr(schedule, "realm", "") or "")
    result = _run_for_pool(db, DAILY_CODES, realm=realm)
    result["task"] = "mobileclaw_checkin"
    if not result.get("summary"):
        result["summary"] = "每日打卡礼：无变化"
    return result


def run_claim_activities(db: Session, schedule=None) -> dict:
    """**活动奖励领取**任务：全池把三档（注册礼 / 每月登录礼 / 每日打卡礼）都领一遍。

    幂等：已领取的档位上游回 `400002`，这里计成「本期已领」，不算失败。
    """
    realm = str(getattr(schedule, "realm", "") or "")
    result = _run_for_pool(db, ALL_CODES, realm=realm)
    result["task"] = "mobileclaw_claim_activities"
    return result


# ---------------------------------------------------------------------------
# 额度明细（对应客户端「活动发放明细」页）
# ---------------------------------------------------------------------------
def credit_details(db: Session, account: Account, *, status: str = "VALID",
                   page: int = 1, page_size: int = 50) -> dict:
    """活动发放明细（分页）。

    `status` 只认 `valid` / `expired` —— 上游只有这两个查询状态。
    """
    data = acc.ensure_token(db, account)
    query_status = "EXPIRED" if str(status or "").lower() == "expired" else "VALID"
    rows = client.welfare_balance(acc.token_of(data), query_status=query_status,
                                  realm=acc.realm_of(account),
                                  account_id=int(account.id or 0))
    page = max(1, int(page or 1))
    size = max(1, min(200, int(page_size or 50)))
    start = (page - 1) * size
    items = []
    for row in rows[start:start + size]:
        received = _as_int(row.get("receivedTokenAmount"))
        remaining = _as_int(row.get("remainingToken"))
        items.append({
            "activity_code": str(row.get("activityCode") or ""),
            "activity_name": str(row.get("activityName") or
                                 label_of(str(row.get("activityCode") or ""))),
            "total_tokens": received,
            "used_tokens": max(0, received - remaining),
            "remaining_tokens": remaining,
            "receive_time": str(row.get("receiveTime") or ""),
            "expire_time": str(row.get("expireTime") or ""),
        })
    return {"total": len(rows), "items": items, "page": page,
            "page_size": size, "status": query_status.lower()}
