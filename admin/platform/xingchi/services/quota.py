"""星驰额度算法：纯函数层（无 IO、无数据库、无网络，可离线测试）。

职责只有一件：**给定站点状态，算出这个号下一笔钱该花在哪本账上、值多少**。

三本账（都来自站点接口，抓取见 quota_shadow.py）：

* 日档：``/user/welfare`` 的 ``rebate.spent / next_spend / next_rebate / tiers``
* 周档：``/user/dedicated-balance`` 的 ``groups[].spent / per / amount / next_at``
* 抽奖：``/lottery`` 的 ``consumed_toward_next / consume_per_ticket``

本模块不判断"请求要多久"——按用户要求，算法不看单次请求时长，只看
已消耗、余额和站点给的门槛。计划每轮重算，慢任务只会让目标自然降档。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

__all__ = [
    "DEFAULT_TIERS",
    "TICKET_CONSUME",
    "TICKET_EV",
    "TICKET_EV_PER_CREDIT",
    "MATURITY_PRINCIPAL",
    "DEFAULT_WEEKLY_DAYS_LEFT",
    "AccountState",
    "Goal",
    "PlanEntry",
    "Plan",
    "normalize_tiers",
    "rebate_at",
    "next_tier",
    "min_principal",
    "highest_reachable",
    "ticket_gap",
    "unlock_probability",
    "official_credits",
    "estimate_spent",
    "choose_goal",
    "plan",
]

#: 站点默认档位（可被 ``/user/welfare`` 的 ``rebate.tiers`` 覆盖，不要写死）
DEFAULT_TIERS: tuple[tuple[float, float], ...] = (
    (600.0, 300.0),
    (1200.0, 600.0),
    (2400.0, 1600.0),
    (4800.0, 3300.0),
    (9600.0, 9600.0),
    (15000.0, 20000.0),
)

#: 每消耗多少余额换 1 次转盘
TICKET_CONSUME = 500.0

#: 一次转盘的期望收益：转盘 61.75 + 5% × 盲盒 354 ≈ 79.45
TICKET_EV = 79.45
TICKET_EV_PER_CREDIT = TICKET_EV / TICKET_CONSUME  # ≈ 0.1589

#: 成熟到 2400 档需要的最低本金（用于"要不要停车养号"的判断）
MATURITY_PRINCIPAL = 1500.0

#: gpt-6.1-sol 官方计价（2026-12-07 由 /usage 每请求明细反解，单位：余额/百万 token）
#: 普通上下文：输入 2、输出 10、缓存读 0.1；长上下文（总上下文 >= 阈值）：4/15/0.2
OFFICIAL_PRICE_NORMAL = (2.0, 10.0, 0.1)
OFFICIAL_PRICE_LONG = (4.0, 15.0, 0.2)
LONG_CONTEXT_THRESHOLD = 272_000.0
#: 本地没有缓存拆分时的经验折算（今天 9 个号 spent / 总 prompt token 的中位数附近）
EFFECTIVE_PER_M = 0.82

#: 默认"本周还剩几天"（周一 00:00 重置；调用方可用站点 week_end 覆盖）
DEFAULT_WEEKLY_DAYS_LEFT = 6.0

#: 转盘奖池（权重, 金额）；金额 0 的是谢谢参与，100 权重的 blind_box 单独算
_WHEEL_BALANCE_PRIZES: tuple[tuple[float, float], ...] = (
    (0.0, 665.0),
    (20.0, 475.0),
    (50.0, 380.0),
    (100.0, 228.0),
    (300.0, 114.0),
    (1000.0, 38.0),
)
_WHEEL_TOTAL = sum(w for _, w in _WHEEL_BALANCE_PRIZES) + 100.0  # 2000
_BLIND_BOX_WEIGHT = 100.0

#: 盲盒奖池（金额, 权重），含专属奖品；专属不值钱时可把权重调低
_BOX_PRIZES: tuple[tuple[float, float], ...] = (
    (100.0, 30.0),
    (200.0, 25.0),
    (500.0, 15.0),
    (1000.0, 6.0),
    (3000.0, 1.0),
    (200.0, 12.0),
    (500.0, 8.0),
    (1500.0, 3.0),
)
_BOX_TOTAL = sum(w for _, w in _BOX_PRIZES)  # 100


# ---------------------------------------------------------------------------
# 档位数学
# ---------------------------------------------------------------------------
def normalize_tiers(raw: Iterable) -> tuple[tuple[float, float], ...]:
    """把站点 ``tiers`` 归一成 ``((spend, rebate), ...)``，按门槛升序、去重。

    站点给的是 ``[{"spend":600,"rebate":300}, ...]``；非法行直接跳过，
    空结果回落到 :data:`DEFAULT_TIERS`（宁可算旧表，也不能让计划层没有档位）。
    """
    out: dict[float, float] = {}
    for item in raw or ():
        try:
            if isinstance(item, dict):
                spend = float(item.get("spend"))
                rebate = float(item.get("rebate"))
            else:
                spend, rebate = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if spend > 0 and rebate >= 0:
            out[spend] = rebate
    if not out:
        return DEFAULT_TIERS
    return tuple(sorted(out.items()))


def rebate_at(tiers: Sequence[tuple[float, float]], spend: float) -> float:
    """累计返利：所有 ``门槛 <= spend`` 的档位返利之和（站点口径：各档叠加）。"""
    return float(sum(rebate for threshold, rebate in tiers if spend + 1e-9 >= threshold))


def next_tier(
    tiers: Sequence[tuple[float, float]], spend: float
) -> tuple[float, float] | None:
    """下一个未跨过的档位 ``(门槛, 本档返利)``；打满返回 ``None``。"""
    for threshold, rebate in tiers:
        if spend + 1e-9 < threshold:
            return float(threshold), float(rebate)
    return None


def min_principal(
    tiers: Sequence[tuple[float, float]], start: float, target: float
) -> float:
    """从当前消耗 ``start`` 打到 ``target``，**最少需要多少余额**。

    逐档检查"跨过该档之前的余额"，取过程中的最大缺口。返利只在跨档后到账，
    所以不能拿 ``target - start`` 当门槛。例：从 0 打 1200 需要 900
    （600 档先返 300），从 1163.60 打 1200 只需要 36.40。
    """
    if target <= start:
        return 0.0
    required = 0.0
    passed = 0.0  # 已跨过的档位返利合计（start 之后、当前档之前）
    for threshold, rebate in tiers:
        if threshold <= start + 1e-9:
            continue
        if threshold > target + 1e-9:
            break
        required = max(required, (threshold - start) - passed)
        passed += rebate
    return max(0.0, required)


def highest_reachable(
    tiers: Sequence[tuple[float, float]], start: float, balance: float
) -> float:
    """从 ``start`` 出发、余额 ``balance`` 能打到的最高档位；一个都到不了返回 0。"""
    best = 0.0
    for threshold, _ in tiers:
        if threshold <= start + 1e-9:
            best = max(best, float(threshold))
            continue
        if min_principal(tiers, start, threshold) <= balance + 1e-9:
            best = float(threshold)
        else:
            break
    return best


def official_credits(
    input_tokens: float,
    output_tokens: float,
    cache_read_tokens: float = 0.0,
    *,
    threshold: float = LONG_CONTEXT_THRESHOLD,
) -> float:
    """按站点官方价算一次请求的余额消耗（用于本地估算，不能替代站点 spent）。

    ``input_tokens`` 是**非缓存输入**；总上下文 = ``input + cache_read``，
    超过阈值整笔按长上下文价（站点实测是非边际计价）。
    """
    total = float(input_tokens or 0.0) + float(cache_read_tokens or 0.0)
    price_in, price_out, price_cache = (
        OFFICIAL_PRICE_LONG if total >= threshold else OFFICIAL_PRICE_NORMAL
    )
    return (
        float(input_tokens or 0.0) * price_in
        + float(output_tokens or 0.0) * price_out
        + float(cache_read_tokens or 0.0) * price_cache
    ) / 1e6


def estimate_spent(
    prompt_tokens_total: float,
    output_tokens: float = 0.0,
    *,
    per_million: float = EFFECTIVE_PER_M,
) -> float:
    """本地兜底估算：只有"总 prompt（含缓存）"时用经验单价折。

    站点 spent 拿不到、本地缓存也没有时才用；精度约 ±20%，必须标 estimated。
    """
    return (float(prompt_tokens_total or 0.0) * per_million + float(output_tokens or 0.0) * 10.0) / 1e6


def ticket_gap(consumed_toward_next: float, consume_per_ticket: float = TICKET_CONSUME) -> float:
    """再消耗多少能换下一张转盘券。"""
    per = float(consume_per_ticket or TICKET_CONSUME)
    if per <= 0:
        return 0.0
    used = max(0.0, min(float(consumed_toward_next or 0.0), per))
    return max(0.0, per - used)


def unlock_probability(shortfall: float) -> float:
    """一次抽奖的奖品能覆盖 ``shortfall`` 余额缺口的概率（转盘 + 5% 盲盒）。"""
    if shortfall <= 0:
        return 0.0
    wheel = sum(w for amount, w in _WHEEL_BALANCE_PRIZES if amount + 1e-9 >= shortfall)
    prob = wheel / _WHEEL_TOTAL
    if _BOX_TOTAL > 0:
        box = sum(w for amount, w in _BOX_PRIZES if amount + 1e-9 >= shortfall)
        prob += (_BLIND_BOX_WEIGHT / _WHEEL_TOTAL) * (box / _BOX_TOTAL)
    return min(1.0, max(0.0, prob))


# ---------------------------------------------------------------------------
# 状态与目标
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class AccountState:
    """一个号的当前站点状态（全部来自只读接口）。"""

    account_id: int
    balance: float
    spent: float
    rebated: float = 0.0
    tiers: tuple[tuple[float, float], ...] = DEFAULT_TIERS
    tickets: int = 0
    consumed_toward_next: float = 0.0
    consume_per_ticket: float = TICKET_CONSUME
    boxes: int = 0
    weekly_spent: float = 0.0
    weekly_next_at: float = 0.0
    weekly_per: float = 15000.0
    weekly_amount: float = 5000.0
    today_spend_estimate: float = 0.0
    health: str = "active"
    data_source: str = "live"  # live / cached / estimated / unknown
    #: 站点 ``total_tickets`` / ``used_tickets``（站点 UI 标成“本周”口径）。
    tickets_total: int = 0
    tickets_used: int = 0
    #: 本次状态抓取的墙钟时间（epoch 秒）；0 表示未知。
    observed_ts: float = 0.0
    #: 日档/券的重置时间（站点原样字符串，可能为空）。
    welfare_reset_at: str = ""
    lottery_reset_at: str = ""

    def __post_init__(self) -> None:
        # 冻结的 dataclass 也能在这里做一次宽松校验：坏值归零，字符串转 float。
        for name in ("balance", "spent", "rebated", "consumed_toward_next",
                     "weekly_spent", "weekly_next_at", "today_spend_estimate",
                     "observed_ts"):
            value = getattr(self, name)
            try:
                object.__setattr__(self, name, float(value))
            except (TypeError, ValueError):
                object.__setattr__(self, name, 0.0)


@dataclass(frozen=True)
class Goal:
    """一个号在下一轮计划里的目标。"""

    account_id: int
    kind: str  # daily / weekly / ticket
    need: float
    payout: float
    value: float  # 每 1 余额消耗的期望回报（含券的基础 0.159）
    target_spend: float
    end_balance: float
    reason: str = ""


@dataclass(frozen=True)
class PlanEntry:
    """计划表里的一行：目标、槽位、明天的可达档、是否建议停车养号。"""

    account_id: int
    goal: Goal | None
    slots: int
    end_balance: float
    tomorrow_tier_if_done: float
    tomorrow_tier_if_parked: float
    mature_recommended: bool
    reason: str = ""


@dataclass(frozen=True)
class Plan:
    """一轮计划：按价值排序的行 + 总槽位。"""

    entries: tuple[PlanEntry, ...]
    total_slots: int

    @property
    def active(self) -> tuple[PlanEntry, ...]:
        """需要接单的行（有目标且未被建议停车）。"""
        return tuple(e for e in self.entries if e.goal is not None and not e.mature_recommended)


def _within_budget(need: float, demand_budget: float | None) -> bool:
    """需求预算本身是估算（±20%），给 10% + 5 的松弛，避免在边界上来回跳。"""
    if demand_budget is None:
        return True
    return need <= demand_budget * 1.10 + 5.0


def _daily_goal(state: AccountState, demand_budget: float | None = None) -> Goal | None:
    """日档目标：余额够跨下一档、且剩余需求装得下时就成立。

    ``demand_budget`` 是"到重置前还能花出去的余额"（只用实测消耗/需求估，
    不看单次请求时长）；``None`` 表示不做需求门禁。
    """
    nxt = next_tier(state.tiers, state.spent)
    if nxt is None:
        return None
    threshold, rebate = nxt
    need = max(0.0, threshold - state.spent)
    if need <= 0 or rebate <= 0:
        return None
    if not _within_budget(need, demand_budget):
        return None
    if min_principal(state.tiers, state.spent, threshold) > state.balance + 1e-9:
        return None
    end_balance = state.balance - need + rebate
    value = rebate / need + TICKET_EV_PER_CREDIT
    return Goal(
        account_id=state.account_id,
        kind="daily",
        need=need,
        payout=rebate,
        value=value,
        target_spend=threshold,
        end_balance=end_balance,
        reason=f"日档 {threshold:.0f} 返 {rebate:.0f}",
    )


def _weekly_goal(state: AccountState, days_left: float) -> Goal | None:
    """周档目标：仅在"本周还推得动"时成立。

    用 ``today_spend_estimate * days_left`` 估本周还能投入的量（不用延迟），
    推不到下一个 5 000 就不给周档价值——这就是"达不到就不追"的口径。
    """
    if state.weekly_amount <= 0 or state.weekly_next_at <= 0:
        return None
    daily_capacity = max(0.0, state.today_spend_estimate, state.spent)
    capacity = daily_capacity * max(0.0, days_left)
    if capacity + 1e-9 < state.weekly_next_at:
        return None
    need = state.weekly_next_at
    value = state.weekly_amount / need + TICKET_EV_PER_CREDIT
    return Goal(
        account_id=state.account_id,
        kind="weekly",
        need=need,
        payout=state.weekly_amount,
        value=value,
        target_spend=state.weekly_spent + need,
        end_balance=state.balance,  # 周档是多日目标，不占今天的本金约束
        reason=f"周档还差 {need:.0f} 拿 {state.weekly_amount:.0f}",
    )


def _ticket_goal(
    state: AccountState, daily: Goal | None, demand_budget: float | None = None
) -> Goal | None:
    """抽奖目标：日档够不到、但下一张券够得到时的"期权"。

    期望 = 券的基础回报 0.159 + ``P(奖品 >= 日档缺口) * 日档返利 / 券 gap``。
    """
    gap = ticket_gap(state.consumed_toward_next, state.consume_per_ticket)
    if gap <= 0 or state.balance + 1e-9 < gap:
        return None
    if not _within_budget(gap, demand_budget):
        return None
    payout = 0.0
    shortfall = 0.0
    if daily is None:
        nxt = next_tier(state.tiers, state.spent)
        if nxt is not None:
            threshold, rebate = nxt
            principal = min_principal(state.tiers, state.spent, threshold)
            shortfall = max(0.0, principal - state.balance)
            if shortfall > 0:
                payout = rebate * unlock_probability(shortfall)
    value = TICKET_EV_PER_CREDIT + (payout / gap if gap > 0 else 0.0)
    return Goal(
        account_id=state.account_id,
        kind="ticket",
        need=gap,
        payout=TICKET_EV + payout,
        value=value,
        target_spend=state.spent + gap,
        end_balance=state.balance - gap + TICKET_EV,
        reason=("券 gap %.2f" % gap) + (f"，缺口 {shortfall:.2f} 有 {unlock_probability(shortfall):.0%} 概率补上" if shortfall > 0 else ""),
    )


def choose_goal(
    state: AccountState,
    days_left: float = DEFAULT_WEEKLY_DAYS_LEFT,
    demand_budget: float | None = None,
) -> Goal | None:
    """按"每块价值"选一个目标：日档 > 周档 > 抽奖（价值本身已体现顺序）。"""
    daily = _daily_goal(state, demand_budget)
    weekly = _weekly_goal(state, days_left)
    ticket = _ticket_goal(state, daily, demand_budget)
    candidates = [g for g in (daily, weekly, ticket) if g is not None]
    if not candidates:
        return None
    return max(candidates, key=lambda g: (g.value, -g.need))


def _tomorrow_tier(state: AccountState, end_balance: float) -> float:
    """明天签到后（+300）从 0 消耗能到达的最高档。"""
    return highest_reachable(state.tiers, 0.0, end_balance + 300.0)


def plan(
    states: Sequence[AccountState],
    total_slots: int,
    *,
    cap: int = 10,
    days_left: float = DEFAULT_WEEKLY_DAYS_LEFT,
    demand_budget: float | None = None,
    min_value: float = 0.0,
) -> Plan:
    """把 ``total_slots`` 个并发槽分给最值的号；不平均分。

    规则：
    1. 每个号先选一个目标（``choose_goal``）；
    2. 按 ``value`` 降序，依次给槽，单号最多 ``cap``；
    3. 目标价值低于 ``min_value`` 的号不接单；
    4. 如果今天的计划会让"明天的可达档"下降、且目标价值 < 1，建议停车养号。

    返回的行按优先级排序，调用方可直接照此派单。
    """
    rows: list[PlanEntry] = []
    for state in states:
        goal = choose_goal(state, days_left, demand_budget) if state.health == "active" else None
        if goal is not None and goal.value < min_value:
            goal = None
        if goal is None:
            rows.append(
                PlanEntry(
                    account_id=state.account_id,
                    goal=None,
                    slots=0,
                    end_balance=state.balance,
                    tomorrow_tier_if_done=_tomorrow_tier(state, state.balance),
                    tomorrow_tier_if_parked=_tomorrow_tier(state, state.balance),
                    mature_recommended=False,
                    reason="无目标（余额不够任何档/券）",
                )
            )
            continue
        tier_if_done = _tomorrow_tier(state, goal.end_balance)
        tier_if_parked = _tomorrow_tier(state, state.balance)
        mature = (
            goal.kind in ("daily", "ticket")
            and tier_if_done < tier_if_parked
            and goal.value < 1.0
        )
        rows.append(
            PlanEntry(
                account_id=state.account_id,
                goal=goal,
                slots=0,
                end_balance=goal.end_balance,
                tomorrow_tier_if_done=tier_if_done,
                tomorrow_tier_if_parked=tier_if_parked,
                mature_recommended=mature,
                reason=goal.reason,
            )
        )

    rows.sort(
        key=lambda e: (
            e.goal is None,
            e.mature_recommended,
            -(e.goal.value if e.goal is not None else 0.0),
            e.account_id,
        )
    )

    remaining = max(0, int(total_slots))
    out: list[PlanEntry] = []
    for row in rows:
        if row.goal is None or row.mature_recommended or remaining <= 0:
            out.append(row)
            continue
        slots = min(int(cap), remaining)
        out.append(
            PlanEntry(
                account_id=row.account_id,
                goal=row.goal,
                slots=slots,
                end_balance=row.end_balance,
                tomorrow_tier_if_done=row.tomorrow_tier_if_done,
                tomorrow_tier_if_parked=row.tomorrow_tier_if_parked,
                mature_recommended=row.mature_recommended,
                reason=row.reason,
            )
        )
        remaining -= slots
    return Plan(entries=tuple(out), total_slots=int(total_slots))
