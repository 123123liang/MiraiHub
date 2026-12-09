"""余额不足（402 / INSUFFICIENT_BALANCE）的异步确认入口。

实际执行在 `balance` 的维护 worker 里（单线程、单号单飞），这里只负责排队：
* 当前请求立刻换号，不阻塞；
* worker 做完整确认：余额 + 今日消耗 + 签到 + 券/盒 + 再读余额；
* 只有真读到 balance <= 0 才写「今日不接单」；
* 读取失败/429/5xx 只重试，不改账号状态。
"""
from __future__ import annotations

from admin.platform.xingchi.services import balance as xbalance


def request(account_id: int) -> bool:
    """把 402 的号排给余额 worker 做深度确认。"""
    try:
        xbalance.queue_refresh(int(account_id), deep=True)
        return True
    except Exception:  # noqa: BLE001 - 排队失败不能影响转发
        return False
