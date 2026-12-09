"""星驰奖励切片：纯逻辑回归（不连网、不连库）。

覆盖四件事：

* 每日签到窗口 / 「这一轮该不该签」的判定（含窗口外与低余额补签）；
* 转盘 / 盲盒单轮上限裁剪（站点给多少、本地封顶多少）；
* `redact()` 必须把 `new_refresh` / token 类字段递归剔除；
* 调度器里 `xingchi_checkin` 已被 `xingchi_rewards` 取代。

这些用例全部只读模块级常量与纯函数，**不建立数据库会话、不发任何 HTTP**。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.services import rewards as R
from admin.scheduler import _SUPERSEDED_TASKS, _TASK_SCHEDULE_META

DAY = "2026-12-05"


def test_checkin_window_is_deterministic_and_bounded() -> None:
    """每个号的到点落在 08:50~09:40，窗口关闭固定 09:40；同日同号结果稳定。"""
    for account_id in (1, 2, 7, 39, 100):
        due, end = R.checkin_window(account_id, DAY)
        assert due == R.checkin_window(account_id, DAY)[0]
        assert datetime.strptime(DAY, "%Y-%m-%d").replace(hour=8, minute=50) <= due
        assert due <= datetime.strptime(DAY, "%Y-%m-%d").replace(hour=9, minute=40)
        assert end == datetime.strptime(DAY, "%Y-%m-%d").replace(hour=9, minute=40)
        assert -10 <= R._offset_minutes(account_id, DAY) <= 40


def test_checkin_eligible_and_allowed() -> None:
    """窗口前不签；到点后签；过了 09:40 仍算迟到补签；手动触发不受窗口限制。"""
    due, end = R.checkin_window(39, DAY)
    before = due - timedelta(seconds=1)

    assert R.checkin_eligible(39, DAY, before) == (False, "before_due")
    assert R.checkin_eligible(39, DAY, due) == (True, "window")
    assert R.checkin_eligible(39, DAY, end) == (True, "window")
    assert R.checkin_eligible(39, DAY, end + timedelta(seconds=1)) == (
        True, "window_late")

    class _EmptyDb:
        """`_has_checkin_success` 用一个必然报错的 query 兜底成「没签过」。"""

        def query(self, *_args, **_kwargs):
            raise RuntimeError("no db in pure-logic test")

    db = _EmptyDb()
    assert R._checkin_allowed(db, 39, DAY, "manual", None, before) == (
        True, "trigger")
    assert R._checkin_allowed(db, 39, DAY, "schedule", 999.0, before) == (
        False, "outside_window")
    # 余额 < 50 且今天没有成功签到 → 立即补签，不看窗口。
    assert R._checkin_allowed(db, 39, DAY, "schedule", 10.0, before) == (
        True, "low_balance")


class _FakeClient:
    """只实现 `_do_draws` / `_do_boxes` 用到的那几个成员。"""

    def __init__(self, *, tickets: int = 0, boxes: int = 0) -> None:
        self.tickets = tickets
        self.boxes = boxes
        self.calls: list[tuple[str, str]] = []
        self.budget_exceeded = False

    def call(self, path: str, method: str = "GET", **_kwargs):
        self.calls.append((path, method))
        if path == "/api/v1/lottery":
            return 200, {"code": 0, "data": {
                "available_tickets": self.tickets, "used_tickets": 0,
                "daily_limit": 0, "draws_today": 0}}
        if path == "/api/v1/lottery/draw":
            self.tickets = max(0, self.tickets - 1)
            return 200, {"code": 0, "data": {
                "prize_kind": "balance", "prize_amount": 1,
                "prize_index": 0, "available_tickets": self.tickets}}
        if path == "/api/v1/lottery/blind-box":
            return 200, {"code": 0, "data": {
                "available": self.boxes, "used": 0}}
        if path == "/api/v1/lottery/blind-box/open":
            self.boxes = max(0, self.boxes - 1)
            return 200, {"code": 0, "data": {
                "prize_kind": "blind_box", "prize_amount": 1,
                "prize_index": 0, "available": self.boxes}}
        raise AssertionError("unexpected path: %s" % path)

    def reason(self, _payload, status: int) -> str:
        return "HTTP %s" % status


def test_draws_and_boxes_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    """站点给 999 次也只抽/开 20 次（模块级硬上限），并尊重更小的显式上限。"""
    monkeypatch.setenv("XINGCHI_REWARD_DELAY", "0")

    result: dict = {"draw_items": [], "box_items": []}
    events: list[dict] = []
    errors: list[str] = []
    client = _FakeClient(tickets=999, boxes=999)
    R._do_draws(client, 1, 10_000, result, events, errors)
    R._do_boxes(client, 1, 10_000, result, events, errors)

    assert len(result["draw_items"]) == R.MAX_DRAWS_PER_RUN == 20
    assert len(result["box_items"]) == R.MAX_BOXES_PER_RUN == 20
    assert not errors

    # 显式上限比模块上限更小时，按调用方给的值裁剪。
    result2: dict = {"draw_items": [], "box_items": []}
    client2 = _FakeClient(tickets=999, boxes=999)
    R._do_draws(client2, 2, 3, result2, [], [])
    R._do_boxes(client2, 2, 2, result2, [], [])
    assert len(result2["draw_items"]) == 3
    assert len(result2["box_items"]) == 2


def test_redact_strips_refresh_and_token_fields() -> None:
    """`redact()` 递归剔除凭证字段，但保留 key_id / round_used 这类普通字段。"""
    payload = {
        "ok": True,
        "new_refresh": "rt-secret",
        "new_access": "at-secret",
        "nested": {
            "refresh_token": "rt",
            "access_token": "at",
            "password": "pw",
            "key": "sk-secret",
            "key_id": 12,
            "round_used": 7,
        },
        "results": [
            {"account": "a@b.c", "authorization": "Bearer x", "balance": 300},
        ],
    }

    cleaned = pg.redact(payload)

    assert "new_refresh" not in cleaned
    assert "new_access" not in cleaned
    assert cleaned["nested"] == {"key_id": 12, "round_used": 7}
    assert cleaned["results"] == [{"account": "a@b.c", "balance": 300}]
    assert cleaned["ok"] is True
    # 标量/None 原样返回，不因脱敏丢掉类型。
    assert pg.redact(None) is None
    assert pg.redact("plain") == "plain"


def test_ops_checkin_redacts_rotated_tokens(monkeypatch) -> None:
    """`_Ops.checkin()` 的返回值会整段进 `schedules.last_result`：不能带凭证原文。

    `checkin_account()` 在 refresh 成功时返回 `new_refresh` / `new_access`，
    而调度器把 `results` 原样落库、前端直接展示「上次结果」——
    这里断言那两个字段已经被 `redact()` 剔掉，同时不误伤金额/状态。
    """
    from types import SimpleNamespace

    acc = SimpleNamespace(id=1, uid="synthetic@example.invalid", status="active", auth_json="{}",
                          balance_remain=0, balance_total=0)

    monkeypatch.setattr(pg.xaccounts, "list_accounts", lambda db: [acc])
    monkeypatch.setattr(pg, "checkin_gap", lambda: 0.0)
    monkeypatch.setattr(pg, "save_rotated", lambda a, r, db: None)
    monkeypatch.setattr(pg, "checkin_with_retry", lambda a, db=None: {
        "ok": True, "amount": 300, "balance": 300,
        "new_refresh": "rt-secret", "new_access": "at-secret",
        "nested": {"token": "nested-secret", "round_used": 2},
    })

    reads = []
    db = SimpleNamespace(
        rollback=lambda: reads.append("rollback"),
        expire=lambda row: reads.append("expire"),
        get=lambda model, aid: acc,
        refresh=lambda row: reads.append("refresh"),
        add=lambda *args, **kwargs: None, commit=lambda: None)
    out = pg._Ops().checkin(db)
    assert reads == ["rollback", "expire", "refresh"]

    blob = repr(out)
    for secret in ("rt-secret", "at-secret", "nested-secret"):
        assert secret not in blob, f"结果里漏出了凭证：{secret}"
    row = out["results"][0]
    assert out["ok"] == 1 and out["total"] == 1
    assert row["account"] == "synthetic@example.invalid" and row["amount"] == 300
    assert row["nested"] == {"round_used": 2}


def test_superseded_tasks_replace_xingchi_checkin() -> None:
    """旧签到任务必须被奖励任务取代，且新任务有 30 分钟的排期元数据。"""
    pairs = dict(_SUPERSEDED_TASKS)
    assert pairs == {"xingchi_checkin": "xingchi_rewards"}
    assert _TASK_SCHEDULE_META["xingchi_rewards"] == ("星驰签到/转盘/宝箱", 30)
    assert _TASK_SCHEDULE_META["xingchi_rewards"][1] < 1440

def test_second_window_is_2100_with_own_stagger() -> None:
    """第二窗口在 21:00，错峰范围 -10~+40 分钟，关闭 21:40。"""
    first, second = R.checkin_windows(39, DAY)
    assert first == R.checkin_window(39, DAY)
    base = datetime.strptime(DAY, "%Y-%m-%d").replace(hour=21, minute=0)
    assert base + timedelta(minutes=-10) <= second[0] <= base + timedelta(minutes=40)
    assert second[1] == base + timedelta(minutes=40)


def test_eligible_reaches_second_window() -> None:
    """过了第一窗口后仍是迟到补签；到 21:00 窗口内算正常窗口。"""
    _, second = R.checkin_windows(39, DAY)
    assert R.checkin_eligible(39, DAY, second[0]) == (True, "window")
    assert R.checkin_eligible(39, DAY, second[0] - timedelta(hours=6)) == (
        True, "window_late")


def test_scheduled_checkin_skips_upstream_when_local_log_says_done(monkeypatch) -> None:
    """排表触发先看本地日志：已签到就不花任何上游调用。"""
    monkeypatch.setattr(R, "_has_checkin_success", lambda *a, **k: True)
    monkeypatch.setattr(R, "_today_checkin_amount", lambda *a, **k: 300)

    class _MustNotCall:
        budget_exceeded = False

        def call(self, *_a, **_k):
            raise AssertionError("已签到不应再调用上游")

    events: list[dict] = []
    status, amount, why = R._do_checkin(
        None, _MustNotCall(), None, 39, "schedule", R._site_now(),
        {"day": DAY}, events)
    assert (status, amount, why) == ("already", 300, "local_log")
    assert events and events[0]["reason"] == "local_log"


def test_manual_trigger_ignores_local_log(monkeypatch) -> None:
    """手动/登录类触发不受本地日志拦截，仍以上游为准。"""
    monkeypatch.setattr(R, "_has_checkin_success", lambda *a, **k: True)

    class _Called:
        budget_exceeded = False

        def __init__(self):
            self.used = False

        def call(self, *_a, **_k):
            self.used = True
            raise RuntimeError("stop-here")

    client = _Called()
    with pytest.raises(RuntimeError):
        R._do_checkin(None, client, None, 39, "manual", R._site_now(),
                      {"day": DAY}, [])
    assert client.used is True

def test_draw_jitter_default_and_overrides(monkeypatch) -> None:
    """默认 30 秒上限；显式配置可关闭；显式 REWARD_DELAY 让测试接管节奏。"""
    monkeypatch.delenv("XINGCHI_DRAW_JITTER", raising=False)
    monkeypatch.delenv("XINGCHI_REWARD_DELAY", raising=False)
    assert R._draw_jitter_seconds() == R.DRAW_JITTER_SECONDS
    monkeypatch.setenv("XINGCHI_DRAW_JITTER", "0")
    assert R._draw_jitter_seconds() == 0.0
    monkeypatch.setenv("XINGCHI_DRAW_JITTER", "7.5")
    assert R._draw_jitter_seconds() == 7.5
    monkeypatch.delenv("XINGCHI_DRAW_JITTER", raising=False)
    monkeypatch.setenv("XINGCHI_REWARD_DELAY", "0")
    assert R._draw_jitter_seconds() == 0.0


def test_draw_delay_stays_within_limit(monkeypatch) -> None:
    monkeypatch.setenv("XINGCHI_DRAW_JITTER", "30")
    for _ in range(20):
        delay = R._draw_delay(39)
        assert 0.0 <= delay <= 30.0


def test_wait_without_waiter_is_noop(monkeypatch) -> None:
    """没有可用的等待实现时返回 0，绝不抛异常、也不阻塞。"""
    from types import SimpleNamespace

    monkeypatch.setattr(R, "time", SimpleNamespace(monotonic=lambda: 0.0))

    class _Client:
        pass

    assert R._wait_within_budget(_Client(), 30.0) == 0.0
