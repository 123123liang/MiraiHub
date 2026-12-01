"""QuWork 每日签到（`/api/user/daily-reward/*`）。

## 上游语义（拆客户端源码得到的严格定义，2026-11-30）

    GET  /api/user/daily-reward/status
         -> {can_claim, claimed, points, consecutive_days, next_refresh_at,
             wechat_required?}
    POST /api/user/daily-reward/claim
         -> {granted, points, consecutive_days}

四个必须处理对的分支：

1. **已经签到**：`claimed=true` 且 `can_claim=false` → 这是**成功**（幂等），
   不能记成失败，否则每日任务每天都会报一次红。
2. **重复领取**：`granted=false`（服务端用后即焚）→ 同样按成功处理。
3. **要绑微信**：`wechat_required=true` → 明确告诉用户「先去客户端绑微信」，
   而不是循环重试（永远失败）。
4. **没有账号令牌**：这个号只导了 `sk-…`，签到接口要的是用户令牌 →
   返回 `supported=True`（平台支持）+ `ok=False` + 原因，让前端提示去绑令牌。

签到走的是 `llm.rrzu.com`，**不是** `llm.quwork.cn` —— 打错主机只会得到
`401 未登录且未提供有效的认证信息`，看起来像令牌坏了。
"""
from __future__ import annotations

import json
import logging

from sqlalchemy.orm import Session

from admin.models import Account
from admin.platform.quwork.core import client
from admin.platform.quwork.services import accounts as qa

logger = logging.getLogger("admin.platform.quwork.checkin")

#: 单账号签到的返回结构（`/api/quwork/checkin` 与 `/api/accounts/{id}/task` 共用）
def _result(account: Account, **fields) -> dict:
    payload = {"account_id": int(account.id or 0),
               "account": account.name or "",
               "platform": qa.PLATFORM}
    payload.update(fields)
    return payload


def _summary_of(points: int, days: int) -> str:
    parts = []
    if points:
        parts.append("+%d 积分" % int(points))
    if days:
        parts.append("连续 %d 天" % int(days))
    return "，".join(parts)


def checkin_status(db: Session, account: Account) -> dict:
    """只读：今天能不能领、领了没有、连续多少天。"""
    access = qa.ensure_access_token(db, account)
    if not access:
        return _result(account, ok=False, supported=True, reason="no_access_token",
                       summary="该账号没有账号令牌（签到需要登录态，不是 sk-… 密钥）")
    try:
        status = client.daily_reward_status(access, account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        return _result(account, ok=False, reason="upstream_error",
                       summary=exc.message[:160])
    return _result(account, ok=True, status=status,
                   claimed=bool(status.get("claimed")),
                   can_claim=bool(status.get("can_claim")),
                   wechat_required=bool(status.get("wechat_required")),
                   points=int(status.get("points") or 0),
                   consecutive_days=int(status.get("consecutive_days") or 0),
                   next_refresh_at=int(status.get("next_refresh_at") or 0),
                   summary=_summary_of(int(status.get("points") or 0),
                                       int(status.get("consecutive_days") or 0))
                   or "今天还没签到")


def checkin_account(db: Session, account: Account) -> dict:
    """单账号签到。幂等：已签 / 已领都算成功。"""
    access = qa.ensure_access_token(db, account)
    if not access:
        return _result(
            account, ok=False, supported=True, reason="no_access_token",
            need_token=True,
            summary="该账号只导入了 API Key；签到要的是账号令牌"
                    "（客户端登录后才有），请到「账号」里补令牌或走手机号登录")

    account_id = int(account.id or 0)
    try:
        status = client.daily_reward_status(access, account_id=account_id)
    except client.UpstreamError as exc:
        if exc.kind == "auth":
            return _result(account, ok=False, reason="token_expired",
                           summary="账号令牌已失效，请重新登录后重试")
        return _result(account, ok=False, reason=exc.kind,
                       summary="查询签到状态失败：%s" % exc.message[:140])

    claimed = bool(status.get("claimed"))
    can_claim = bool(status.get("can_claim"))
    base_points = int(status.get("points") or 0)
    base_days = int(status.get("consecutive_days") or 0)

    if bool(status.get("wechat_required")):
        return _result(account, ok=False, reason="wechat_required",
                       need_wechat=True, claimed=claimed,
                       summary="上游要求先绑定微信才能签到（客户端 → 设置 → 账号）")

    if claimed and not can_claim:
        return _result(account, ok=True, already=True, claimed=True,
                       points=base_points, consecutive_days=base_days,
                       summary="今日已签到" + (
                           "（%s）" % _summary_of(base_points, base_days)
                           if (base_points or base_days) else ""))

    try:
        claim = client.daily_reward_claim(access, account_id=account_id)
    except client.UpstreamError as exc:
        # 「今天已领过」被上游当成业务错误抛出来时，仍然按成功算
        message = exc.message or ""
        if "已" in message and ("签到" in message or "领取" in message):
            return _result(account, ok=True, already=True, claimed=True,
                           points=base_points, consecutive_days=base_days,
                           summary="今日已签到（%s）" % message[:60])
        if exc.kind == "auth":
            return _result(account, ok=False, reason="token_expired",
                           summary="账号令牌已失效，请重新登录后重试")
        return _result(account, ok=False, reason=exc.kind,
                       summary="签到失败：%s" % message[:140])

    granted = bool(claim.get("granted"))
    points = int(claim.get("points") or base_points or 0)
    days = int(claim.get("consecutive_days") or base_days or 0)
    if granted:
        summary = "签到成功" + (
            "（%s）" % _summary_of(points, days) if (points or days) else "")
    else:
        summary = "今日已签到" + (
            "（%s）" % _summary_of(points, days) if (points or days) else "")
    # 积分变了就顺手写回，账号列表不用再等一次刷新
    if points:
        data = qa.credentials_of(account)
        data["points"] = points
        account.auth_json = json.dumps(data, ensure_ascii=False)
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
    return _result(account, ok=True, granted=granted, claimed=True,
                   points=points, consecutive_days=days, summary=summary)


def run_daily_checkin(db: Session, schedule=None, realm: str = "") -> dict:
    """全池签到（定时任务入口）。`schedule` 由调度层传入，可空。"""
    rows = qa.accounts_for(db, realm)
    items: list[dict] = []
    ok = failed = skipped = 0
    for account in rows:
        if (getattr(account, "status", "") or "") != "active":
            skipped += 1
            continue
        try:
            item = checkin_account(db, account)
        except Exception as exc:  # noqa: BLE001 - 单号失败不能中断整批
            logger.exception("QuWork 签到异常 acc=%s", account.id)
            item = _result(account, ok=False, reason="exception",
                           summary=str(exc)[:140])
        items.append(item)
        if item.get("ok"):
            ok += 1
        else:
            failed += 1

    gained = sum(int(item.get("points") or 0) for item in items
                 if item.get("granted"))
    no_token = sum(1 for item in items if item.get("reason") == "no_access_token")
    summary = "签到 %d 个号：成功 %d、失败 %d" % (len(items), ok, failed)
    if gained:
        summary += "，共 +%d 积分" % gained
    if no_token:
        summary += "（%d 个号没有账号令牌）" % no_token

    return {
        "ok": failed == 0,
        "platform": qa.PLATFORM,
        "total": len(rows),
        "checked": ok + failed,
        "success": ok,
        "failed": failed,
        "skipped": skipped,
        "points": gained,
        "items": items,
        "summary": summary,
    }


def task_runner(db: Session, schedule=None) -> dict:
    """调度层签名 `(db, schedule)`。"""
    return run_daily_checkin(db, schedule)
