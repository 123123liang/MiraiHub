"""Live meters for the Xingchi account page (read-only, no upstream calls).

The account page consumes one SSE connection with two event types:

* ``inflight`` — process-local in-flight counts, published by
  :mod:`admin.platform.xingchi.routers.inflight` on every change;
* ``meters`` — a complete dynamic snapshot (balance, today's spend, tickets,
  tier gap, health, limits) published here.

The SSE request loop never touches SQL or upstream. This module owns a small
background broadcaster that builds the snapshot at most every ``INTERVAL``
seconds while at least one SSE subscriber is attached. Balances/spend are
"site anchor + local consumption since the anchor": the site reading stays
authoritative, local usage logs only advance it between upstream refreshes.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, func

from admin.db import SessionLocal
from admin.models import Account, UsageLog
from admin.platform.xingchi.services import accounts as xaccounts
from admin.platform.xingchi.services import quota
from admin.platform.xingchi.services import quota_shadow

logger = logging.getLogger("admin.platform.xingchi.live")

ENABLED = (os.environ.get("XINGCHI_LIVE_METERS") or "1").strip().lower() not in (
    "0", "false", "no", "off",
)
#: 动态快照最多多久重建一次；只有存在 SSE 订阅者时才跑。
INTERVAL = max(1.0, float(os.environ.get("XINGCHI_METERS_INTERVAL") or 3.0))
#: 站点日（+08）的重置口径；与 quota_shadow._estimate_spent 保持一致。
SITE_TZ = timezone(timedelta(hours=8))

_LOCK = threading.RLock()
_LATEST: dict = {"revision": "", "generated_at": None, "accounts": []}
_SUBSCRIBERS = 0
_STOP: threading.Event | None = None
_WAKE = threading.Event()
_THREAD: threading.Thread | None = None


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _as_float(value, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number == number else default


def _naive_utc(value):
    if value is None:
        return None
    try:
        if getattr(value, "tzinfo", None) is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
    except (OverflowError, OSError, ValueError):
        return None
    return value


def _iso_utc(value) -> str | None:
    value = _naive_utc(value)
    if value is None:
        return None
    try:
        return value.replace(tzinfo=timezone.utc).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def _iso_epoch(ts) -> str | None:
    try:
        value = float(ts)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def _epoch_utc_naive(ts):
    try:
        value = float(ts)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc).replace(tzinfo=None)
    except (OverflowError, OSError, ValueError):
        return None


def site_today_start_utc() -> datetime:
    """站点日（+08）的 00:00，转成 DB 使用的 naive UTC。"""
    local_now = datetime.now(SITE_TZ)
    local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return local_midnight.astimezone(timezone.utc).replace(tzinfo=None)


def _usage_credits(credits, prompt, cached, completion) -> float:
    """把一段用量汇总还原成余额消耗；credits 缺失时按官方价重算。"""
    try:
        value = float(credits or 0.0)
    except (TypeError, ValueError):
        value = 0.0
    if value > 0:
        return value
    try:
        prompt_n = max(0.0, float(prompt or 0.0))
        cached_n = max(0.0, float(cached or 0.0))
        completion_n = max(0.0, float(completion or 0.0))
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, quota.official_credits(
        max(0.0, prompt_n - cached_n), completion_n, cached_n))


def balance_after_usage(site_balance, usage_since_anchor) -> float | None:
    """站点余额 − 锚点之后本地新消耗；未知返回 None，负数夹到 0。"""
    if site_balance is None:
        return None
    return max(0.0, _as_float(site_balance) - max(0.0, _as_float(usage_since_anchor)))


def spent_after_usage(site_spent, usage_since_anchor) -> float:
    """站点今日消耗 + 锚点之后本地新消耗。"""
    return max(0.0, _as_float(site_spent) + max(0.0, _as_float(usage_since_anchor)))


def ticket_progress(consumed_toward_next, consume_per_ticket, usage_since_anchor=0.0):
    """返回 ``(gap, pending)``；跨过一张时 pending=True，不在本地增加券数。"""
    per = _as_float(consume_per_ticket, 500.0)
    if per <= 0:
        return 0.0, False
    consumed = max(0.0, _as_float(consumed_toward_next) + max(0.0, _as_float(usage_since_anchor)))
    if consumed + 1e-9 >= per:
        return 0.0, True
    return max(0.0, per - consumed), False


def tier_progress(tiers, spent_est: float):
    """返回 ``(next_spend, next_rebate, gap)``；已打满返回三个 None。"""
    nxt = quota.next_tier(tiers or quota.DEFAULT_TIERS, _as_float(spent_est))
    if nxt is None:
        return None, None, None
    threshold, rebate = float(nxt[0]), float(nxt[1])
    return threshold, rebate, max(0.0, threshold - _as_float(spent_est))


def health_of(acc: Account) -> tuple[str, str]:
    """与列表接口相同的星驰三态，但只读账号行/内存。"""
    try:
        if xaccounts.parked(acc):
            return "paused", "余额不足，今日不接单"
        if str(acc.status or "") != "active" or xaccounts.auth_pending(acc.id):
            if xaccounts.auth_pending(acc.id):
                return "abnormal", "正在自动重登，暂不接单"
            if (acc.cool_kind or "") == "banned":
                return "abnormal", acc.last_err_msg or "账号被封禁"
            if (acc.cool_kind or "") == "need_login":
                return "abnormal", acc.last_err_msg or "凭证失效，需要重新登录"
            if (acc.cool_kind or "") == "manual_disabled":
                return "abnormal", "手动停用"
            return "abnormal", acc.last_err_msg or "账号不可用"
        return "normal", ""
    except Exception:  # noqa: BLE001 - 展示投影失败不能影响列表
        return "normal", ""


# ---------------------------------------------------------------------------
# 本地用量
# ---------------------------------------------------------------------------


def _usage_since(db, account_id: int, since) -> float:
    anchor = _naive_utc(since)
    if anchor is None:
        return 0.0
    try:
        row = (
            db.query(func.coalesce(func.sum(UsageLog.credits), 0.0),
                     func.coalesce(func.sum(UsageLog.prompt_tokens), 0),
                     func.coalesce(func.sum(UsageLog.cached_tokens), 0),
                     func.coalesce(func.sum(UsageLog.completion_tokens), 0))
            .filter(UsageLog.platform == "xingchi",
                    UsageLog.account_id == int(account_id),
                    UsageLog.created_at >= anchor,
                    func.coalesce(UsageLog.error_kind, "").in_(("", "success")))
            .first()
        )
    except Exception as exc:  # noqa: BLE001 - 本地账本读失败按没有增量
        logger.warning("星驰 meters 本地用量读取失败：%s", type(exc).__name__)
        return 0.0
    return _usage_credits(*(row or (0, 0, 0, 0)))


def _today_usage(db) -> dict[int, dict]:
    start = site_today_start_utc()
    success = func.coalesce(UsageLog.error_kind, "").in_(("", "success"))
    try:
        rows = (
            db.query(UsageLog.account_id,
                     func.coalesce(func.sum(case((success, UsageLog.credits), else_=0.0)), 0.0),
                     func.coalesce(func.sum(case((success, UsageLog.prompt_tokens), else_=0)), 0),
                     func.coalesce(func.sum(case((success, UsageLog.cached_tokens), else_=0)), 0),
                     func.coalesce(func.sum(case((success, UsageLog.completion_tokens), else_=0)), 0),
                     func.count(UsageLog.id),
                     func.coalesce(func.sum(case((success, 0), else_=1)), 0))
            .filter(UsageLog.platform == "xingchi",
                    UsageLog.created_at >= start)
            .group_by(UsageLog.account_id)
            .all()
        )
    except Exception as exc:  # noqa: BLE001 - 今日用量失败按空
        logger.warning("星驰 meters 今日用量读取失败：%s", type(exc).__name__)
        return {}
    result: dict[int, dict] = {}
    for aid, credits, prompt, cached, completion, requests, failed in rows:
        if aid is None:
            continue
        result[int(aid)] = {
            "credits": _usage_credits(credits, prompt, cached, completion),
            "requests": int(requests or 0),
            "failed": int(failed or 0),
        }
    return result


# ---------------------------------------------------------------------------
# 快照
# ---------------------------------------------------------------------------


def _account_payload(db, acc: Account, state: dict | None, today: dict | None) -> dict:
    account_id = int(acc.id)
    site_balance = xaccounts.known_balance_of(acc)
    if site_balance is None and acc.balance_synced_at is not None:
        site_balance = _as_float(acc.balance_remain)
    balance_delta = _usage_since(db, account_id, acc.balance_synced_at)
    balance = balance_after_usage(site_balance, balance_delta)

    observed_ts = _as_float((state or {}).get("observed_ts"))
    observed_anchor = _epoch_utc_naive(observed_ts)
    usage_since_observed = _usage_since(db, account_id, observed_anchor) if observed_anchor else 0.0

    today_local = _as_float((today or {}).get("credits"))
    if state is not None:
        today_credits = spent_after_usage(state.get("spent"), usage_since_observed)
        today_source = "site+local" if usage_since_observed > 0 else "site"
        data_source = str(state.get("data_source") or "unknown")
    else:
        today_credits = today_local
        today_source = "local"
        data_source = "local"

    # ``data_source=unknown`` means the upstream snapshot could not provide the
    # lottery/welfare fields; do not disguise that as a real zero.
    quota_known = state is not None and str(state.get("data_source") or "") != "unknown"
    tickets = state.get("tickets") if quota_known else None
    tickets_total = int((state or {}).get("tickets_total") or 0) if quota_known else 0
    tickets_used = int((state or {}).get("tickets_used") or 0) if quota_known else 0
    boxes = state.get("boxes") if quota_known else None
    consume_per_ticket = _as_float((state or {}).get("consume_per_ticket"), 500.0)
    consumed_toward_next = _as_float((state or {}).get("consumed_toward_next"))
    if quota_known:
        ticket_gap, ticket_pending = ticket_progress(
            consumed_toward_next, consume_per_ticket, usage_since_observed)
    else:
        consumed_toward_next = 0.0
        ticket_gap, ticket_pending = None, False

    if quota_known:
        next_spend, next_rebate, tier_gap = tier_progress(
            quota.normalize_tiers(state.get("tiers") or ()), today_credits)
    else:
        next_spend = next_rebate = tier_gap = None
    tier_known = bool(quota_known)
    tier_maxed = bool(tier_known and next_spend is None)

    health, health_reason = health_of(acc)
    limit = xaccounts.effective_inflight(acc)
    return {
        "account_id": account_id,
        "balance": None if balance is None else round(float(balance), 2),
        "balance_synced_at": _iso_utc(acc.balance_synced_at),
        "balance_estimated": bool(balance_delta > 1e-9),
        "today_credits": round(float(today_credits), 2),
        "today_requests": int((today or {}).get("requests") or 0),
        "today_failed": int((today or {}).get("failed") or 0),
        "today_source": today_source,
        "next_tier_spend": None if next_spend is None else round(next_spend, 2),
        "next_tier_rebate": None if next_rebate is None else round(next_rebate, 2),
        "tier_gap": None if tier_gap is None else round(tier_gap, 2),
        "tickets": None if tickets is None else int(tickets),
        "tickets_total": tickets_total,
        "tickets_used": tickets_used,
        "tickets_known": bool(quota_known),
        "boxes": None if boxes is None else int(boxes),
        "consume_per_ticket": round(consume_per_ticket, 2),
        "consumed_toward_next": round(consumed_toward_next, 2) if quota_known else None,
        "ticket_gap": None if ticket_gap is None else round(float(ticket_gap), 2),
        "ticket_pending": bool(ticket_pending),
        "tier_known": tier_known,
        "tier_maxed": tier_maxed,
        "observed_at": _iso_epoch(observed_ts),
        "data_source": data_source,
        "estimated": bool(
            balance_delta > 1e-9
            or usage_since_observed > 1e-9
            or data_source in ("cached", "estimated", "local", "unknown")
        ),
        "inflight": int(xaccounts.inflight_of(account_id)),
        "inflight_limit": int(limit),
        "status": str(acc.status or ""),
        "health": health,
        "health_reason": health_reason,
        "last_used_at": _iso_utc(acc.last_used_at),
        "welfare_reset_at": (state or {}).get("welfare_reset_at"),
        "lottery_reset_at": (state or {}).get("lottery_reset_at"),
    }


def build(db, *, quota_snapshot: dict | None = None) -> dict:
    """Build one complete dynamic snapshot (read-only)."""
    accounts = sorted(xaccounts.list_accounts(db), key=lambda acc: int(acc.id))
    snapshot = quota_snapshot if isinstance(quota_snapshot, dict) else (quota_shadow.snapshot() or {})
    states = {
        int(item.get("account_id")): item
        for item in (snapshot.get("accounts") or [])
        if isinstance(item, dict) and item.get("account_id") is not None
    }
    today = _today_usage(db)
    payload = []
    for acc in accounts:
        try:
            payload.append(_account_payload(db, acc, states.get(int(acc.id)),
                                            today.get(int(acc.id))))
        except Exception as exc:  # noqa: BLE001 - one dirty row must not freeze all meters
            logger.warning("星驰 meters 单号投影失败 account=%s err=%s",
                           getattr(acc, "id", "?"), type(exc).__name__)
    body = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "accounts": payload}
    revision = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False)
                             .encode("utf-8")).hexdigest()[:16]
    body["revision"] = revision
    return body


def publish(body: dict) -> None:
    global _LATEST
    if not isinstance(body, dict):
        return
    with _LOCK:
        _LATEST = {
            "revision": str(body.get("revision") or ""),
            "generated_at": body.get("generated_at"),
            "accounts": list(body.get("accounts") or []),
        }


def snapshot() -> dict:
    with _LOCK:
        return {
            "revision": _LATEST.get("revision") or "",
            "generated_at": _LATEST.get("generated_at"),
            "accounts": [dict(item) for item in (_LATEST.get("accounts") or [])],
        }


def subscriber_count() -> int:
    with _LOCK:
        return int(_SUBSCRIBERS)


def note_subscriber(delta: int) -> None:
    global _SUBSCRIBERS
    with _LOCK:
        _SUBSCRIBERS = max(0, int(_SUBSCRIBERS) + int(delta))
    if delta > 0:
        _WAKE.set()


# ---------------------------------------------------------------------------
# 后台广播
# ---------------------------------------------------------------------------


def _ready() -> bool:
    try:
        from admin.lifecycle import get_lifecycle
        return get_lifecycle().snapshot()["phase"] in ("starting", "ready")
    except Exception:  # noqa: BLE001 - 没有生命周期时按就绪处理（测试/独立工具）
        return True


def _refresh_once() -> bool:
    if subscriber_count() <= 0 or not _ready():
        return False
    db = None
    try:
        db = SessionLocal()
        body = build(db)
        publish(body)
        return True
    except Exception as exc:  # noqa: BLE001 - 广播失败保留上一版，不杀流
        logger.warning("星驰 meters 快照构建失败：%s", type(exc).__name__)
        return False
    finally:
        if db is not None:
            db.close()


def _loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            _refresh_once()
        except Exception as exc:  # noqa: BLE001
            logger.warning("星驰 meters 循环异常：%s", type(exc).__name__)
        _WAKE.wait(INTERVAL)
        _WAKE.clear()


def start() -> bool:
    global _STOP, _THREAD
    if not ENABLED:
        return False
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return False
        stop = threading.Event()
        thread = threading.Thread(target=_loop, args=(stop,),
                                  name="xingchi-live-meters", daemon=True)
        _STOP, _THREAD = stop, thread
    thread.start()
    return True


def stop(timeout: float = 1.0) -> None:
    global _STOP, _THREAD
    with _LOCK:
        stop, thread = _STOP, _THREAD
        _STOP = _THREAD = None
    if stop is not None:
        stop.set()
    _WAKE.set()
    if thread is not None and thread.is_alive():
        try:
            thread.join(max(0.0, float(timeout)))
        except Exception:  # noqa: BLE001
            pass
    _WAKE.clear()
