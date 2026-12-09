"""星驰额度影子计划（只读）。

后台每 ``XINGCHI_QUOTA_INTERVAL`` 秒抓一次站点额度状态，用
:mod:`admin.platform.xingchi.services.quota` 算出"下一轮该把并发给谁"，
只写内存 + 日志 + ``GET /api/xingchi/quota``，**不改变 pick() 的结果**。

## 安全边界

* 只发 GET：``/user/welfare``、``/auth/me``、``/user/dedicated-balance``、``/lottery``；
* **不刷新 token**：``refresh_token`` 是一次性的，影子服务绝不抢签到/奖励任务的刷新；
* 任何异常都吞掉：影子失败不能影响转发；
* ``XINGCHI_QUOTA_SHADOW=0`` 可整体关闭；``XINGCHI_QUOTA_INTERVAL`` 调周期；
* 内存里只留额度数字（``me``/``lottery`` 先脱敏再缓存），不保存邮箱/身份/token。
"""
from __future__ import annotations

import copy
import json
import logging
import os
import random
import threading
import time
from datetime import datetime, timedelta

from admin.db import SessionLocal
from admin.models import UsageLog
from admin.platform.xingchi.services import accounts as xaccounts
from admin.platform.xingchi.services import quota

logger = logging.getLogger("admin.platform.xingchi.quota_shadow")

ENABLED = (os.environ.get("XINGCHI_QUOTA_SHADOW") or "1").strip().lower() not in (
    "0", "false", "no", "off",
)
#: 活跃号（最近一小时内有转发）的完整抓取间隔。
ACTIVE_INTERVAL = max(60.0, float(os.environ.get("XINGCHI_QUOTA_ACTIVE_INTERVAL") or 600.0))
#: 空闲号（一小时内没有转发）的抓取间隔：一小时一次，不持续请求。
IDLE_INTERVAL = max(ACTIVE_INTERVAL, float(os.environ.get("XINGCHI_QUOTA_IDLE_INTERVAL") or 3600.0))
#: 启动缓加载：第一个号立即抓，之后每号再隔这么久（默认 30 秒）。
WARMUP_STAGGER = max(0.0, float(os.environ.get("XINGCHI_QUOTA_STAGGER") or 30.0))
#: 多久没转发算"活跃"。
ACTIVE_WINDOW = 3600.0
#: 调度节拍：只决定多久检查一次"谁到期"，不是请求间隔。
TICK_SECONDS = 2.0
SAMPLE = max(1, int(os.environ.get("XINGCHI_QUOTA_SAMPLE") or 200))
CACHE_TTL = 1800.0
#: 活跃号在计划过期前留出的刷新余量（秒）。计划有效期见 accounts.quota_plan_max_age()。
REFRESH_MARGIN = 120.0
#: 计划已经超过正常刷新周期时，下一次抓取最多等这么久，避免再等一个 IDLE_INTERVAL。
STALE_REFRESH_DELAY = 5.0
#: 单号抓取失败的退避：不要让每个业务请求都反复触发同一个失败抓取。
FAILURE_BACKOFF = 300.0

_LOCK = threading.RLock()   # 重入：start() 持锁期间会调用 _prime()
#: 每号最近一次"有转发"的单调时钟；选号钩子会在每条请求上打点。
_TOUCH: dict[int, float] = {}
#: 每号下次抓取时间（单调时钟）。启动缓加载就是靠初始错位实现。
_DUE: dict[int, float] = {}
#: 最近一次成功的账号状态，按账号累积（不必整轮重算整池）。
_STATES: dict = {}
_ERRORS: dict[str, str] = {}
_TOUCHED_AT: dict[int, float] = {}
_STOP: threading.Event | None = None
_THREAD: threading.Thread | None = None
_LAST_GOOD: dict[int, dict] = {}
_SNAPSHOT: dict = {
    "enabled": ENABLED,
    "generated_at": None,
    "generated_ts": 0.0,
    "slots": 0,
    "demand_budget": None,
    "hours_left": 0.0,
    "accounts": [],
    "plan": [],
    "errors": {},
}


def _as_float(value, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number == number else default


def _account_token(acc) -> str:
    try:
        info = json.loads(acc.auth_json or "{}")
    except (TypeError, ValueError):
        return ""
    return str((info or {}).get("access_token") or "").strip() if isinstance(info, dict) else ""


# ---------------------------------------------------------------------------
# 只读抓取
# ---------------------------------------------------------------------------
def _req(path: str, token: str):
    """只读 GET；失败返回 None（不刷新 token、不重试到阻塞）。"""
    from admin.platform.xingchi import platform_gateway as pg

    try:
        status, payload = pg._req(path, token=token, timeout=8.0)
    except Exception:  # noqa: BLE001 - 网络异常按 None 处理
        return None
    if status != 200 or not isinstance(payload, dict):
        return None
    data = payload.get("data")
    return data if isinstance(data, dict) else None


def _sanitize(group: str, data: dict) -> dict:
    """只保留算法字段，避免把邮箱/身份/最近抽奖留在内存里。"""
    if not isinstance(data, dict):
        return {}
    if group == "welfare":
        rebate = data.get("rebate") or {}
        return {"rebate": {key: rebate.get(key) for key in (
            "enabled", "day", "spent", "rebated", "next_spend", "next_rebate",
            "tiers", "reset_at",
        )}}
    if group == "me":
        return {key: data.get(key) for key in ("balance", "dedicated_balance", "concurrency")}
    if group == "dedicated":
        return {
            "enabled": data.get("enabled"),
            "balance": data.get("balance"),
            "week_start": data.get("week_start"),
            "week_end": data.get("week_end"),
            "groups": data.get("groups") or [],
        }
    if group == "lottery":
        return {key: data.get(key) for key in (
            "available_tickets", "consumed_toward_next", "consume_per_ticket",
            "available_blind_boxes", "total_tickets", "used_tickets", "reset_at",
        )}
    return {}


def _cache_get(account_id: int, group: str):
    entry = _LAST_GOOD.get(account_id) or {}
    item = entry.get(group)
    if not isinstance(item, dict):
        return None
    if time.monotonic() - float(item.get("at") or 0) > CACHE_TTL:
        return None
    data = item.get("data")
    return data if isinstance(data, dict) and data else None


def _cache_put(account_id: int, group: str, data) -> None:
    if not data:
        return
    entry = _LAST_GOOD.setdefault(account_id, {})
    entry[group] = {"at": time.monotonic(), "data": data}


def _usage_credits(credits, prompt, cached, completion) -> float:
    """把一段用量汇总还原成余额消耗。

    优先使用本地已落库的 ``credits``（P3 官方计价后与站点逐请求一致）；
    没有 credits 时才按官方分档价重算。``prompt`` 是总 prompt（含缓存），
    因此重算时要先减去 ``cached``，否则会把缓存读按输入价高估。
    """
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


def _estimate_spent(db, account_id: int) -> float | None:
    """接口失败且无缓存时，用当天本地账本估 spent（标 estimated）。"""
    try:
        from sqlalchemy import func

        start = (datetime.utcnow() + timedelta(hours=8)).replace(
            hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=8)
        row = (
            db.query(func.coalesce(func.sum(UsageLog.credits), 0),
                     func.coalesce(func.sum(UsageLog.prompt_tokens), 0),
                     func.coalesce(func.sum(UsageLog.cached_tokens), 0),
                     func.coalesce(func.sum(UsageLog.completion_tokens), 0))
            .filter(UsageLog.platform == "xingchi",
                    UsageLog.account_id == account_id,
                    UsageLog.created_at >= start)
            .first()
        )
        credits, prompt, cached, completion = (row or (0, 0, 0, 0))
        return _usage_credits(credits, prompt, cached, completion)
    except Exception:  # noqa: BLE001
        return None


def _state_of(acc, db, *, weekly: bool = False) -> quota.AccountState:
    """抓一个号的状态。`weekly=True` 时才多取一次周档（默认不取，省一次调用）。"""
    account_id = int(acc.id)
    token = _account_token(acc)
    if not token:
        return quota.AccountState(account_id=account_id,
                                  balance=xaccounts.balance_of(acc),
                                  spent=0.0, data_source="unknown")
    sources: set[str] = set()

    def get(group: str, path: str):
        data = _req(path, token)
        if data is not None:
            data = _sanitize(group, data)
            _cache_put(account_id, group, data)
            sources.add("live")
            return data
        cached = _cache_get(account_id, group)
        if cached is not None:
            sources.add("cached")
            return cached
        sources.add("missing")
        return None

    welfare = get("welfare", "/api/v1/user/welfare") or {}
    me = get("me", "/api/v1/auth/me") or {}
    if weekly:
        dedicated = get("dedicated", "/api/v1/user/dedicated-balance") or {}
    else:
        dedicated = _cache_get(account_id, "dedicated") or {}
    lottery = get("lottery", "/api/v1/lottery") or {}

    rebate = welfare.get("rebate") or {}
    groups = dedicated.get("groups") or []
    group = groups[0] if groups and isinstance(groups[0], dict) else {}

    spent = _as_float(rebate.get("spent"))
    balance = me.get("balance")
    if balance is None:
        balance = xaccounts.balance_of(acc)
    else:
        balance = _as_float(balance, xaccounts.balance_of(acc))

    if not welfare:
        estimate = _estimate_spent(db, account_id)
        if estimate is not None:
            spent = estimate
            sources.add("estimated")

    if not welfare and not _cache_get(account_id, "welfare"):
        source = "estimated" if spent else "unknown"
    elif "missing" in sources:
        source = "unknown"
    elif "cached" in sources:
        source = "cached"
    else:
        source = "live"
    return quota.AccountState(
        account_id=account_id,
        balance=balance,
        spent=spent,
        rebated=_as_float(rebate.get("rebated")),
        tiers=quota.normalize_tiers(rebate.get("tiers") or ()),
        tickets=int(lottery.get("available_tickets") or 0),
        consumed_toward_next=_as_float(lottery.get("consumed_toward_next")),
        consume_per_ticket=_as_float(lottery.get("consume_per_ticket"), 500.0),
        boxes=int(lottery.get("available_blind_boxes") or 0),
        weekly_spent=_as_float(group.get("spent")),
        weekly_next_at=_as_float(group.get("next_at")),
        weekly_per=_as_float(group.get("per"), 15000.0),
        weekly_amount=_as_float(group.get("amount"), 5000.0),
        today_spend_estimate=spent,
        data_source=source,
        tickets_total=int(lottery.get("total_tickets") or 0),
        tickets_used=int(lottery.get("used_tickets") or 0),
        observed_ts=time.time(),
        welfare_reset_at=str(rebate.get("reset_at") or ""),
        lottery_reset_at=str(lottery.get("reset_at") or ""),
    )


def _hours_left() -> float:
    now = datetime.now()
    return max(0.0, 24.0 - now.hour - now.minute / 60.0 - now.second / 3600.0)


def _days_left() -> float:
    now = datetime.now()
    weekday = now.weekday()  # 周一=0；站点周档在周一 00:00 重置
    return max(0.0, (7 - weekday) - (now.hour + now.minute / 60.0) / 24.0)


def _demand_budget(db, hours_left: float) -> float | None:
    """最近一小时实际消耗 × 剩余小时（需求估计，不看请求时长）。"""
    try:
        from sqlalchemy import func

        since = datetime.utcnow() - timedelta(hours=1)
        row = (
            db.query(func.coalesce(func.sum(UsageLog.credits), 0),
                     func.coalesce(func.sum(UsageLog.prompt_tokens), 0),
                     func.coalesce(func.sum(UsageLog.cached_tokens), 0),
                     func.coalesce(func.sum(UsageLog.completion_tokens), 0))
            .filter(UsageLog.platform == "xingchi", UsageLog.created_at >= since)
            .first()
        )
        credits, prompt, cached, completion = (row or (0, 0, 0, 0))
        rate = _usage_credits(credits, prompt, cached, completion)
        return max(0.0, rate * hours_left)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 计划
# ---------------------------------------------------------------------------
def _entry_json(entry: quota.PlanEntry) -> dict:
    goal = entry.goal
    return {
        "account_id": int(entry.account_id),
        "slots": int(entry.slots),
        "goal": None if goal is None else {
            "kind": goal.kind,
            "need": round(float(goal.need), 2),
            "payout": round(float(goal.payout), 2),
            "value": round(float(goal.value), 4),
            "target_spend": round(float(goal.target_spend), 2),
        },
        "end_balance": round(float(entry.end_balance), 2),
        "tomorrow_tier_if_done": float(entry.tomorrow_tier_if_done),
        "tomorrow_tier_if_parked": float(entry.tomorrow_tier_if_parked),
        "mature_recommended": bool(entry.mature_recommended),
        "reason": entry.reason,
    }


def _iso_local(ts) -> str | None:
    """epoch 秒 → 本地时区 ISO；0/坏值返回 None（前端不会把它当数据）。"""
    try:
        value = float(ts)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value).astimezone().isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def _account_json(state: quota.AccountState) -> dict:
    nxt = quota.next_tier(state.tiers, state.spent)
    next_spend = float(nxt[0]) if nxt is not None else None
    next_rebate = float(nxt[1]) if nxt is not None else None
    tier_gap = None
    if next_spend is not None:
        tier_gap = round(max(0.0, next_spend - float(state.spent)), 2)
    known = str(state.data_source or "") != "unknown"
    return {
        "account_id": int(state.account_id),
        "balance": round(float(state.balance), 2),
        "spent": round(float(state.spent), 2),
        "rebated": round(float(state.rebated), 2),
        "tickets": int(state.tickets),
        "tickets_total": int(state.tickets_total),
        "tickets_used": int(state.tickets_used),
        "tickets_known": bool(known),
        "boxes": int(state.boxes),
        "consume_per_ticket": round(float(state.consume_per_ticket), 2),
        "consumed_toward_next": round(float(state.consumed_toward_next), 2),
        "ticket_gap": round(quota.ticket_gap(
            state.consumed_toward_next, state.consume_per_ticket), 2),
        "next_tier_spend": None if next_spend is None else round(next_spend, 2),
        "next_tier_rebate": None if next_rebate is None else round(next_rebate, 2),
        "tier_gap": tier_gap,
        "tier_known": bool(known),
        "tier_maxed": bool(known and next_spend is None),
        "welfare_reset_at": state.welfare_reset_at or None,
        "lottery_reset_at": state.lottery_reset_at or None,
        "observed_at": _iso_local(state.observed_ts),
        "observed_ts": float(state.observed_ts or 0.0),
        "weekly_spent": round(float(state.weekly_spent), 2),
        "weekly_next_at": round(float(state.weekly_next_at), 2),
        "data_source": state.data_source,
        "tiers": [[float(a), float(b)] for a, b in state.tiers],
    }


def _publish(db) -> None:
    """把已累积的账号状态重算成计划并发布（每次抓取后调用，纯本地计算）。"""
    with _LOCK:
        states = [state for state in _STATES.values() if state is not None]
        errors = dict(_ERRORS)
        touched = dict(_TOUCHED_AT)
    slots = max(10, len(states) * 10)
    hours_left = _hours_left()
    budget = _demand_budget(db, hours_left)
    result = quota.plan(states, slots, cap=10, days_left=_days_left(),
                        demand_budget=budget)
    snapshot = {
        "enabled": ENABLED,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "generated_ts": time.time(),
        "slots": slots,
        "demand_budget": None if budget is None else round(budget, 2),
        "hours_left": round(hours_left, 3),
        "accounts": [_account_json(state) for state in states],
        "plan": [_entry_json(entry) for entry in result.entries],
        "errors": errors,
    }
    with _LOCK:
        _SNAPSHOT.clear()
        _SNAPSHOT.update(snapshot)


def note_activity(account_id: int) -> None:
    """记录一次真实转发，并把该号的下次抓取拉回活跃节奏。

    关键点：启动暖加载时账号还没有业务请求，``_TOUCH`` 为空，``_reschedule``
    会按空闲排到 ``IDLE_INTERVAL``（1 小时）。如果之后流量来了却只更新
    ``_TOUCH``，计划会在 600 秒后过期，直到 1 小时后才重抓。这里只把 ``_DUE``
    向前拉，不因为每条请求都往后顺延：

    * 计划已经超过正常刷新周期：下一拍立刻抓（最多等 STALE_REFRESH_DELAY）；
    * 计划还新鲜：最晚在计划过期前 REFRESH_MARGIN 秒抓一次；
    * 单号抓取失败：先退避 FAILURE_BACKOFF，避免每个请求都重试。
    """
    try:
        aid = int(account_id)
        now = time.monotonic()
        with _LOCK:
            _TOUCH[aid] = now
            due = _DUE.get(aid)
            target = now + ACTIVE_INTERVAL
            generated = (_SNAPSHOT or {}).get("generated_ts")
            if isinstance(generated, (int, float)):
                age = max(0.0, time.time() - float(generated))
                if age >= ACTIVE_INTERVAL:
                    target = now + STALE_REFRESH_DELAY
                else:
                    remaining = (xaccounts.quota_plan_max_age()
                                 - age - REFRESH_MARGIN)
                    target = min(target, now + max(0.0, remaining))
            if _ERRORS.get(str(aid)):
                target = max(target, now + FAILURE_BACKOFF)
            if due is None or due > target:
                _DUE[aid] = target
    except Exception:  # noqa: BLE001 - 打点失败绝不影响转发
        return


def _interval_for(account_id: int, now: float) -> float:
    """从没被打点过的号按空闲处理（不能把 0 当成"刚刚活跃"）。"""
    last = _TOUCH.get(int(account_id))
    if last is None:
        return IDLE_INTERVAL
    return ACTIVE_INTERVAL if (now - last) <= ACTIVE_WINDOW else IDLE_INTERVAL


def request_refresh(account_id: int) -> None:
    """让某个号在下一拍立即重抓（停车/重登/补签后主动刷新计划）。"""
    with _LOCK:
        _DUE[int(account_id)] = 0.0


def _reschedule(account_id: int, now: float | None = None) -> None:
    moment = time.monotonic() if now is None else float(now)
    with _LOCK:
        _DUE[int(account_id)] = moment + _interval_for(account_id, moment)


def _prime() -> None:
    """启动缓加载：余额最多的号先抓，之后每号再隔 WARMUP_STAGGER 秒。"""
    db = SessionLocal()
    try:
        accounts = [acc for acc in xaccounts.list_accounts(db)
                    if str(acc.status) == "active"]
        accounts.sort(key=lambda acc: -float(xaccounts.balance_of(acc) or 0.0))
        now = time.monotonic()
        with _LOCK:
            _DUE.clear()
            for index, acc in enumerate(accounts):
                _DUE[int(acc.id)] = now + index * WARMUP_STAGGER
        logger.info("星驰额度计划轮询启动：%d 个号，首个立即抓，之后每 %.0f 秒一个；"
                    "活跃间隔 %.0fs / 空闲间隔 %.0fs",
                    len(accounts), WARMUP_STAGGER, ACTIVE_INTERVAL, IDLE_INTERVAL)
    except Exception:  # noqa: BLE001 - 启动缓加载失败不阻塞线程
        logger.warning("星驰额度计划轮询初始化失败", exc_info=True)
    finally:
        db.close()


def _poll_due(stop: threading.Event) -> int:
    """抓所有到期的号，一次只抓一个号，避免同时段并发请求。"""
    moment = time.monotonic()
    with _LOCK:
        due = sorted((aid for aid, at in _DUE.items() if at <= moment),
                     key=lambda aid: _DUE.get(aid, 0.0))
    if not due:
        return 0
    polls = 0
    db = SessionLocal()
    try:
        for account_id in due:
            if stop.is_set():
                break
            acc = db.get(xaccounts.Account, account_id)
            if acc is None or str(acc.status) != "active":
                with _LOCK:
                    _DUE.pop(account_id, None)
                    _STATES.pop(account_id, None)
                    _TOUCHED_AT.pop(account_id, None)
                continue
            first = account_id not in _STATES
            try:
                state = _state_of(acc, db, weekly=first)
            except Exception as exc:  # noqa: BLE001 - 单号失败不拖垮整轮
                with _LOCK:
                    _ERRORS[str(account_id)] = type(exc).__name__
                _reschedule(account_id)
                continue
            with _LOCK:
                _STATES[account_id] = state
                _ERRORS.pop(str(account_id), None)
                _TOUCHED_AT[account_id] = time.monotonic()
            _reschedule(account_id)
            polls += 1
        if polls:
            _publish(db)
    finally:
        db.close()
    return polls


def _refresh_once() -> bool:
    """立刻把所有活跃号抓一遍（离线检查/手动触发用；正常路径走调度）。"""
    db = SessionLocal()
    try:
        accounts = [acc for acc in xaccounts.list_accounts(db)
                    if str(acc.status) == "active"]
        for acc in accounts:
            try:
                state = _state_of(acc, db, weekly=True)
            except Exception as exc:  # noqa: BLE001 - 单号失败不拖垮整轮
                with _LOCK:
                    _ERRORS[str(acc.id)] = type(exc).__name__
                continue
            with _LOCK:
                _STATES[int(acc.id)] = state
                _ERRORS.pop(str(acc.id), None)
                _TOUCHED_AT[int(acc.id)] = time.monotonic()
        _publish(db)
        return True
    except Exception:  # noqa: BLE001 - 影子失败不能影响任何东西
        logger.warning("星驰额度计划刷新失败", exc_info=True)
        return False
    finally:
        db.close()


def _loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            _poll_due(stop)
        except Exception:  # noqa: BLE001
            logger.warning("星驰额度计划轮询循环异常", exc_info=True)
        stop.wait(TICK_SECONDS)


# ---------------------------------------------------------------------------
# 生命周期与查询
# ---------------------------------------------------------------------------
def start() -> bool:
    """启动后台线程；已启动或关闭时返回 False。"""
    global _STOP, _THREAD
    if not ENABLED:
        return False
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return False
        stop = threading.Event()
        thread = threading.Thread(target=_loop, args=(stop,),
                                  name="xingchi-quota-shadow", daemon=True)
        _STOP, _THREAD = stop, thread
    # 缓加载的初始化要读库，必须在锁外做，否则会把启动路径卡住。
    _prime()
    thread.start()
    logger.info("星驰额度计划轮询已启动：活跃 %.0fs / 空闲 %.0fs / 缓加载 %.0fs、采样 1/%d",
                ACTIVE_INTERVAL, IDLE_INTERVAL, WARMUP_STAGGER, SAMPLE)
    return True


def stop(timeout: float = 1.0) -> None:
    global _STOP, _THREAD
    with _LOCK:
        stop, thread = _STOP, _THREAD
        _STOP, _THREAD = None, None
    if stop is not None:
        stop.set()
    if thread is not None and thread.is_alive():
        thread.join(max(0.0, float(timeout)))


def snapshot() -> dict:
    """只读快照：账号状态 + 计划 + 生成时间（不含 token/邮箱）。"""
    with _LOCK:
        return copy.deepcopy(_SNAPSHOT)


def note_selection(account_id: int, reason: str = "") -> None:
    """选号后的打点 + 计划对照日志（采样日志、绝不抛异常）。

    打点（`note_activity`）每次都要做——它是"活跃号才轮询"的判据；
    对照日志按 1/SAMPLE 采样。
    """
    note_activity(account_id)
    if not ENABLED or random.random() > 1.0 / SAMPLE:
        return
    try:
        with _LOCK:
            plan = list(_SNAPSHOT.get("plan") or ())
            generated = _SNAPSHOT.get("generated_ts")
        active = [item for item in plan if int(item.get("slots") or 0) > 0]
        if not active:
            return
        first = int(active[0].get("account_id") or 0)
        matched = any(int(item.get("account_id") or 0) == int(account_id) for item in active)
        age = (max(0.0, time.time() - float(generated))
               if isinstance(generated, (int, float)) else None)
        logger.info("星驰影子计划 | 实际=%s 计划首位=%s 命中=%s plan_age=%s reason=%s",
                    account_id, first, "是" if matched else "否",
                    "—" if age is None else "%.0fs" % age, reason or "")
    except Exception:  # noqa: BLE001 - 影子日志不能影响选号
        return
