"""保活跑完之后，下一轮不能排回同一晚。

`_next_keepalive_at()` 给计划时刻加了 ±28 分钟的随机抖动。抖动是双向的：
22:00:04 刚跑完一次，正抖动会把「今天 22:19:47」算成下一个时刻，
于是同一晚再跑一轮全池换票 —— 实际间隔 19 分钟，不是 24 小时。
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta

import pytest

from admin import scheduler as sch
from admin.config import settings


def _keepalive_hour() -> int:
    hours = sorted({h for h in settings.KEEPALIVE_HOURS if 0 <= h <= 23})
    return hours[0] if hours else 22


def _now_just_after_plan() -> tuple[datetime, int, object]:
    """计划时刻过后 4 秒（UTC naive）与当时的本地小时差。"""
    tz = sch._tz_offset()
    hour = _keepalive_hour()
    now_local = datetime(2026, 12, 4, hour, 0, 4)
    return now_local - tz, hour, tz


def test_jitter_alone_can_land_back_on_the_same_night(monkeypatch):
    """先钉住旧行为：只靠抖动，下一轮会回到今晚。这是本修复的动机。"""
    now, _hour, tz = _now_just_after_plan()
    monkeypatch.setattr(random, "uniform", lambda low, high: high)   # 正上限抖动
    nxt = sch._next_keepalive_at(now)
    assert nxt > now
    assert (nxt + tz).date() == (now + tz).date()


def test_next_run_after_a_finished_keepalive_is_tomorrow(monkeypatch):
    now, _hour, tz = _now_just_after_plan()
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    nxt = sch._next_keepalive_at(now, skip_today=True)
    assert nxt > now
    assert (nxt + tz).date() > (now + tz).date()
    # 间隔应接近一整天，而不是十几分钟
    assert (nxt - now).total_seconds() > 23 * 3600


def test_negative_jitter_still_moves_to_tomorrow(monkeypatch):
    """负抖动时旧实现本来就落到明天；新参数不能把它算反。"""
    now, _hour, tz = _now_just_after_plan()
    monkeypatch.setattr(random, "uniform", lambda low, high: low)    # 负上限抖动
    nxt = sch._next_keepalive_at(now, skip_today=True)
    assert (nxt + tz).date() > (now + tz).date()


def test_plan_not_due_yet_keeps_todays_slot(monkeypatch):
    """还没到今天的计划时刻时，仍然必须是今天（不能一口气推到明天）。"""
    tz = sch._tz_offset()
    hour = _keepalive_hour()
    if hour < 3:
        pytest.skip("保活小时过早，这个时间点构造不出「还没到今天计划」的同日样本")
    now_local = datetime(2026, 12, 4, hour, 0, 0) - timedelta(hours=2)
    now = now_local - tz
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    nxt = sch._next_keepalive_at(now)
    assert (nxt + tz).date() == now_local.date()
