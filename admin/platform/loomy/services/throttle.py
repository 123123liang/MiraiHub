"""上游限流后的**按号并发退让**（2026-11-30）。

## 为什么需要它

Loomy 从 2026-11 中旬开始对账号限并发：同一个号并发过高 / 频率过快就回
`429`，或者 `HTTP 200 + 业务码 6004`（「使用过于频繁，请稍后再试」）。
原来的处理是 `_cool_seconds("rate_limit") == 0` —— **不冷却、不降并发**，
只把号从「本轮换号」里排掉：下一个请求立刻又选到它、又撞一次 429。
越撞越凶的结果是整号被上游降级：`/models` 只剩 `spark-x2.6-*` 两个模型。

2026-11-30 实测确认了这个形态：

  · 11 个 active 号里 **10 个的目录只剩 `spark-x2.6-low` / `spark-x2.6-4b`**；
  · 只有 1 个号（acc=106）还能看到 `DeepSeek-V4.1-Flash` / `GLM-5.3-Flash`
    等 7 个模型；
  · 这 10 个号最近的成功调用全部落在 `spark-x2.6-low`（被上游静默替换）。

这里维护「每号动态并发上限」，让网关在第一次看到 429 时就主动退让：

  · 429 / 6004 → 该号上限 **-1**（下限 1），并进入 `PUNISH_SECONDS` 惩罚窗口；
  · 惩罚窗口内成功 → 只清 streak，不加上限（还在恢复期）；
  · 连续 `RECOVER_STREAK` 次成功且窗口过期 → 上限 **+1**，直到全局上限。

## 为什么放内存

进程重启清零。它只是一层**退让保护**：丢了最坏也就是回到「按全局上限硬撞」，
不影响正确性；落库反而会引入「降下去再也升不回来」的运维陷阱。
真正需要长期记住的是「这个号被上游降级了」——那是能力快照
（`credits_snapshot.model_ids` 缩水）的职责，见 `accounts.catalog_health`。
"""
from __future__ import annotations

import threading
import time

#: 一次限流后的惩罚窗口（秒）。窗口内不加回并发。
PUNISH_SECONDS = 120.0

#: 连续成功多少次后把上限 +1。
RECOVER_STREAK = 8

#: 动态上限的下限：**永远给 1**，否则这个号等于被摘掉。
MIN_LIMIT = 1

_LOCK = threading.Lock()

#: account_id -> {"limit": int, "until": float, "streak": int}
_STATE: dict[int, dict] = {}


def _key(account) -> int:
    try:
        return int(getattr(account, "id", 0) or 0)
    except (TypeError, ValueError):
        return 0


def cap_for(account, *, base: int = 0) -> int | None:
    """该号**当前**应使用的在途上限；`None` = 不干预（走全局规则）。

    `base` 是全局单号上限（`POOL.max_in_flight`）。<=0（不限）时按
    「不受限」处理 —— 那种配置下本模块没有意义，直接返回 `None`。
    """
    if base <= 0:
        return None
    key = _key(account)
    if not key:
        return None
    with _LOCK:
        state = _STATE.get(key)
        if not state:
            return None
        limit = int(state.get("limit") or base)
    return max(MIN_LIMIT, min(int(base), limit))


def on_rate_limited(account, *, base: int = 0) -> int:
    """记一次限流：上限 -1、进入惩罚窗口。返回新的上限（0 = 未启用）。"""
    if base <= 0:
        return 0
    key = _key(account)
    if not key:
        return 0
    now = time.monotonic()
    with _LOCK:
        state = _STATE.setdefault(key, {"limit": int(base), "until": 0.0,
                                        "streak": 0, "hits": 0})
        # 惩罚窗口里连续撞 429 不重复扣：一次退让就够，避免一路扣到 1。
        fresh = now >= float(state.get("until") or 0.0)
        state["hits"] = int(state.get("hits") or 0) + 1
        if fresh:
            state["limit"] = max(MIN_LIMIT, int(state.get("limit") or base) - 1)
        state["until"] = now + PUNISH_SECONDS
        state["streak"] = 0
        return int(state["limit"])


def on_success(account, *, base: int = 0) -> int:
    """记一次成功；恢复到全局上限时把这条状态删掉。返回当前上限。"""
    if base <= 0:
        return 0
    key = _key(account)
    if not key:
        return 0
    now = time.monotonic()
    with _LOCK:
        state = _STATE.get(key)
        if not state:
            return int(base)
        if now < float(state.get("until") or 0.0):
            # 还在惩罚窗口：只清连续计数，不加回并发。
            state["streak"] = 0
            return int(state.get("limit") or base)
        state["streak"] = int(state.get("streak") or 0) + 1
        if state["streak"] >= RECOVER_STREAK:
            state["streak"] = 0
            state["limit"] = min(int(base), int(state.get("limit") or base) + 1)
        limit = int(state["limit"])
        if limit >= int(base):
            _STATE.pop(key, None)
            return int(base)
        return limit


def snapshot() -> dict[str, dict]:
    """观测用：当前被限流的号（account_id -> 状态）。"""
    now = time.monotonic()
    with _LOCK:
        return {str(k): {"limit": int(v.get("limit") or 0),
                         "hits": int(v.get("hits") or 0),
                         "penalty_left_s": round(max(0.0, float(v.get("until") or 0.0) - now), 1),
                         "streak": int(v.get("streak") or 0)}
                for k, v in _STATE.items()}


def reset() -> None:
    """清空全部状态（测试 / 手动恢复用）。"""
    with _LOCK:
        _STATE.clear()
