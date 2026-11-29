"""Marvis 3000100：冷却窗口长度 + 成功即解除 + 起步节流（2026-11-29）。

背景（线上现象）：一次突发并发把某个号该模型的当次预算挤穿，上游回
`3000100`。上游**没有冷却**（同一份请求 2 秒后再发就 200），但本地把
(账号 × 模型) 隔离了 1800 秒 —— 池子越摘越小，剩下的号被压得更狠，
下一条请求继续 3000100。真正该做的是：

  1. 隔离窗口只留「防同一秒重撞」的量级，并且**这个组合成功一次就撤**；
  2. 防突发做在**发送侧**：每账号起步节流，让同一瞬间不出现一批请求。

这里锁三件事：

  * `MODEL_QUOTA_TIGHT_SECONDS` 是秒级小窗口，且可被环境变量覆盖；
  * `_clear_model_quota_tight()` 只删 `kind='model_quota'` 那一行；
  * `upstream_dispatch.before_send_sync()` 会按每账号间隔 sleep，且封顶、
    失败放行（节流不能变成可用性前置条件）。
"""
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from admin import upstream_dispatch  # noqa: E402
from admin.platform.marvis import gateway  # noqa: E402


class _Account:
    def __init__(self, account_id=7):
        self.id = account_id


class _Row:
    def __init__(self, *, account_id=0, model="", until=None, kind="", reason="",
                 upstream_error="", reset_source="", hits=0):
        self.account_id = account_id
        self.model = model
        self.until = until
        self.kind = kind
        self.reason = reason
        self.upstream_error = upstream_error
        self.reset_source = reset_source
        self.hits = hits


class _Query:
    """够 _note_model_quota_tight / _clear_model_quota_tight 用。"""

    def __init__(self, db):
        self._db = db
        self._criteria = {}

    def filter(self, *exprs, **_kwargs):
        for expr in exprs:
            try:
                self._criteria[expr.left.key] = expr.right.value
            except AttributeError:
                continue
        return self

    def first(self):
        key = (self._criteria.get("account_id"), self._criteria.get("model"))
        return self._db.rows.get(key)

    def delete(self, **_kwargs):
        want_kind = self._criteria.get("kind")
        key = (self._criteria.get("account_id"), self._criteria.get("model"))
        row = self._db.rows.get(key)
        if row is None or (want_kind is not None and row.kind != want_kind):
            return 0
        self._db.rows.pop(key, None)
        return 1


class _FakeDB:
    def __init__(self):
        self.rows = {}
        self.commits = 0

    def query(self, _model):
        return _Query(self)

    def add(self, row):
        self.rows[(row.account_id, row.model)] = row

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


def test_quota_mark_is_a_short_window_not_thirty_minutes():
    """1800 秒是「越限越死」的放大器：上游 2 秒后就又能用。"""
    assert 0 <= gateway.MODEL_QUOTA_TIGHT_SECONDS <= 120, (
        "隔离窗口必须是秒级：上游没有冷却，长窗口只会把池子越摘越小")
    assert gateway.MODEL_QUOTA_TIGHT_KIND == "model_quota"


def test_note_quota_tight_writes_short_expiry():
    db = _FakeDB()
    before = datetime.utcnow()
    gateway._note_model_quota_tight(db, _Account(7), "main-auto",
                                    code="3000100")
    row = db.rows[(7, "main-auto")]
    delta = (row.until - before).total_seconds()
    assert 0 <= delta <= gateway.MODEL_QUOTA_TIGHT_SECONDS + 5
    assert row.kind == gateway.MODEL_QUOTA_TIGHT_KIND
    assert row.upstream_error == "3000100"


def test_success_clears_only_the_quota_mark():
    db = _FakeDB()
    gateway._note_model_quota_tight(db, _Account(7), "main-auto")
    assert (7, "main-auto") in db.rows

    gateway._clear_model_quota_tight(db, _Account(7), "main-auto")

    assert (7, "main-auto") not in db.rows
    assert db.commits >= 1


def test_success_leaves_daily_quota_marks_alone():
    """日额度耗尽（kind=model_daily）是持久事实，不能被一次成功顺手删掉。"""
    db = _FakeDB()
    db.rows[(7, "main-auto")] = _Row(account_id=7, model="main-auto",
                                     kind="model_daily")
    gateway._clear_model_quota_tight(db, _Account(7), "main-auto")
    assert (7, "main-auto") in db.rows


def test_before_send_sync_sleeps_for_the_account_interval(monkeypatch):
    slept = []
    monkeypatch.setattr(upstream_dispatch, "_interval_ms_cached", lambda ttl=5.0: 75)
    monkeypatch.setattr(upstream_dispatch, "_claim", lambda key, ms: 0.4)
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))

    waited = upstream_dispatch.before_send_sync("acc-7")

    assert slept == [0.4]
    assert waited == pytest.approx(400.0)


def test_before_send_sync_caps_the_wait(monkeypatch):
    slept = []
    monkeypatch.setattr(upstream_dispatch, "_interval_ms_cached", lambda ttl=5.0: 75)
    monkeypatch.setattr(upstream_dispatch, "_claim", lambda key, ms: 30.0)
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))

    upstream_dispatch.before_send_sync("acc-7", max_wait=2.0)

    assert slept == [2.0], "节流最多等 2 秒：它不能把请求拖成超时"


def test_before_send_sync_is_transparent_when_disabled_or_broken(monkeypatch):
    slept = []
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))

    monkeypatch.setattr(upstream_dispatch, "_interval_ms_cached", lambda ttl=5.0: 0)
    assert upstream_dispatch.before_send_sync("acc-7") == 0.0

    def boom(key, ms):
        raise RuntimeError("redis down")

    monkeypatch.setattr(upstream_dispatch, "_interval_ms_cached", lambda ttl=5.0: 75)
    monkeypatch.setattr(upstream_dispatch, "_claim", boom)
    assert upstream_dispatch.before_send_sync("acc-7") == 0.0, (
        "节流不可用必须放行：它是保护手段，不是可用性前置条件")

    assert upstream_dispatch.before_send_sync("") == 0.0
    assert slept == []
