"""Reward snapshot regressions with native source loading and synthetic dependencies.

The entire real rewards module executes with synthetic imports; no config or DB is read.
"""
from __future__ import annotations

import importlib.util
import sys
from types import ModuleType
import json
import logging
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest


DAY = "2026-12-05"
NOW = datetime(2026, 12, 5, 10)
DRAW = "/api/v1/lottery"
BOX = "/api/v1/lottery/blind-box"
COUNTS = ("tickets_available", "tickets_used", "boxes_available", "boxes_opened")
ORIGINAL = (7, 11, 5, 13)


class _Column:
    def __init__(self, name):
        self.name = name

    def __eq__(self, value):
        return lambda row: getattr(row, self.name) == value

    def in_(self, values):
        return lambda row: getattr(row, self.name) in values


class _Account:
    pass


class _State:
    account_id = _Column("account_id")

    def __init__(self, account_id=1):
        self.account_id = account_id
        self.day = DAY
        self.checkin_status = "ok"
        self.checkin_amount = 300
        for name, value in zip(COUNTS, ORIGINAL):
            setattr(self, name, value)
        self.last_run_at = self.updated_at = None
        self.last_error = "previous synthetic error"


class _Event:
    id = _Column("id")
    account_id = _Column("account_id")
    day = _Column("day")
    action = _Column("action")
    status = _Column("status")
    amount = _Column("amount")

    def __init__(self, **values):
        self.__dict__.update(values)


class _Query:
    def __init__(self, rows, columns):
        self.rows = list(rows)
        self.columns = columns

    def filter(self, *conditions):
        self.rows = [row for row in self.rows if all(test(row) for test in conditions)]
        return self

    def all(self):
        if len(self.columns) == 1 and self.columns[0] is _State:
            return self.rows
        return [tuple(getattr(row, col.name) for col in self.columns) for row in self.rows]

    def first(self):
        return next(iter(self.all()), None)


class _Db:
    def __init__(self):
        self.account = SimpleNamespace(id=1, uid="synthetic@example.invalid",
                                       platform="xingchi", status="active",
                                       auth_json="{}", balance_remain=None)
        self.state = _State()
        self.events = [_Event(id=1, account_id=1, day=DAY, action="checkin",
                              status="ok", amount=300)]
        self.commits = 0

    def get(self, model, key):
        assert key == 1
        return self.account if model is _Account else self.state

    def query(self, *columns):
        rows = [self.state] if len(columns) == 1 and columns[0] is _State else self.events
        return _Query(rows, columns)

    def add(self, row):
        if isinstance(row, _State):
            self.state = row
        else:
            row.id = len(self.events) + 1
            self.events.append(row)

    def commit(self):
        self.commits += 1

    def rollback(self):
        raise AssertionError("synthetic persistence must not fail")

    def close(self):
        pass


class _BudgetExpired:
    pass


def _ok(data):
    return 200, {"code": 0, "data": data}


def _draw(available=2, used=4):
    return _ok({"available_tickets": available, "used_tickets": used})


def _box(available=3, used=6):
    return _ok({"available": available, "used": used})


@pytest.fixture
def synthetic(monkeypatch):
    source = Path(__file__).resolve().parents[1] / "admin/platform/xingchi/services/rewards.py"
    db = _Db()
    busy = set()
    replies = {}
    clients = []

    class _Client:
        def __init__(self, *_args, **_kwargs):
            self.budget_exceeded = False
            self.need_login = False
            self.credential_persist_failed = False
            self.balance = None
            self.balance_confirmed = False
            self.calls = []
            self.access_ok = True
            clients.append(self)

        def ensure_access(self):
            return self.access_ok

        def call(self, path, *, method="GET", **_kwargs):
            self.calls.append((method, path))
            queue = replies.get((method, path), [])
            assert queue, "unexpected synthetic call: %s %s" % (method, path)
            response = queue.pop(0)
            if isinstance(response, _BudgetExpired):
                self.budget_exceeded = True
                return 0, {"reason": "budget_exceeded"}
            return response

        def read_balance(self, **_kwargs):
            return None

        @staticmethod
        def reason(payload, status):
            return payload.get("reason", "http_%s" % status)

    ns = {"json": json, "logger": logging.getLogger(__name__),
          "datetime": datetime, "time": SimpleNamespace(monotonic=lambda: 1.0),
          "Account": _Account, "XingchiRewardState": _State,
          "XingchiRewardEvent": _Event, "_RewardClient": _Client,
          "SessionLocal": lambda: db, "PLATFORM": "xingchi",
          "MAX_DRAWS_PER_RUN": 20, "MAX_BOXES_PER_RUN": 20,
          "_CHECKIN_DONE_STATES": ("ok", "already"),
          "_site_now": lambda: NOW, "_site_today": lambda _now=None: DAY,
          "_now_utc": lambda: NOW, "_inter_request_delay": lambda: 0,
          "_busy_remaining": lambda aid: int(aid in busy),
          "_mark_busy": busy.add, "_acquire_slot": lambda _aid: True,
          "_release_slot": lambda _aid: None,
          "_merge_auth": lambda *_args, **_kwargs: None,
          "xaccounts": SimpleNamespace(list_accounts=lambda _db: [db.account])}
    # Execute the complete on-disk module, including its unchanged native
    # run_account -> _run_account -> _save_state/_save_events connections.
    # Install only synthetic dependencies while the source is loaded; restore
    # sys.modules immediately so these tests cannot replace unrelated app imports.
    def stub(name, **values):
        obj = ModuleType(name)
        obj.__dict__.update(values)
        return obj

    modules = {name: stub(name, __path__=[]) for name in (
        "admin", "admin.platform", "admin.platform.xingchi",
        "admin.platform.xingchi.services")}
    modules.update({
        "admin.db": stub("admin.db", SessionLocal=lambda: db),
        "admin.models": stub("admin.models", Account=_Account,
                             XingchiRewardState=_State, XingchiRewardEvent=_Event),
        "admin.platform.xingchi.platform_gateway": stub(
            "admin.platform.xingchi.platform_gateway"),
        "admin.platform.xingchi.services.accounts": stub(
            "admin.platform.xingchi.services.accounts", PLATFORM="xingchi"),
    })
    spec = importlib.util.spec_from_file_location("_reward_observation_native", source)
    native = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as imports:
        for name, value in modules.items():
            imports.setitem(sys.modules, name, value)
        spec.loader.exec_module(native)
    native.__dict__.update(ns)
    ns = native.__dict__

    def run(**options):
        defaults = {"checkin": False, "max_draws": 0, "max_boxes": 0}
        defaults.update(options)
        return ns["run_account"](1, "manual", **defaults)

    def respond(path, *responses, method="GET"):
        replies[(method, path)] = list(responses)

    return SimpleNamespace(db=db, ns=ns, busy=busy, clients=clients, run=run,
                           respond=respond, native=native, counts=lambda: tuple(getattr(db.state, key) for key in COUNTS))


def test_checkin_only_preserves_unobserved_nonzero_reward_counts(synthetic):
    h = synthetic
    h.respond("/api/v1/user/checkin", _ok({"claimed_today": True, "today": DAY}))
    result = h.run(checkin=True, checkin_only=True)
    assert result["checkin"] == {"status": "already", "amount": 300, "reason": "claimed_today"}
    assert h.counts() == ORIGINAL
    assert h.clients[0].calls == [("GET", "/api/v1/user/checkin")]
    assert all(result[key] == 0 for key in ("tickets_available", "tickets_used", "boxes_available"))


@pytest.mark.parametrize("failed_path", [DRAW, BOX])
@pytest.mark.parametrize("response", [(503, {"reason": "synthetic_unavailable"}),
                                      (200, {"code": 7, "data": {"available_tickets": 0, "used_tickets": 0,
                                                                          "available": 0, "used": 0}})])
@pytest.mark.parametrize("read_only", [False, True])
def test_failed_state_read_preserves_only_failed_group(synthetic, failed_path, response, read_only):
    h = synthetic
    h.respond(DRAW, response if failed_path == DRAW else _draw(0, 0))
    h.respond(BOX, response if failed_path == BOX else _box(0, 0))
    h.run(draw=not read_only, box=not read_only)
    assert h.counts() == ((7, 11, 0, 0) if failed_path == DRAW else (0, 0, 5, 13))


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("payload", [{"code": 0, "data": {}},
                                    {"code": 0, "data": {"unrelated": 0}}])
def test_missing_count_fields_do_not_confirm_zero(synthetic, read_only, payload):
    h = synthetic
    h.respond(DRAW, (200, payload))
    h.respond(BOX, (200, payload))
    h.run(draw=not read_only, box=not read_only)
    assert h.counts() == ORIGINAL
    for invalid in (None, [], {"code": 0, "data": {"available": None, "used": 0}},
                    {"code": 0, "data": {"available": "invalid", "used": 0}}):
        assert h.ns["_observed_counts"](200, invalid, "available", "used") == (None, None)


@pytest.mark.parametrize("read_only", [False, True])
def test_confirmed_zero_replaces_previous_nonzero_counts(synthetic, read_only):
    h = synthetic
    h.respond(DRAW, _draw(0, 0))
    h.respond(BOX, _box(0, 0))
    h.run(draw=not read_only, box=not read_only)
    assert h.counts() == (0, 0, 0, 0)


def test_budget_before_first_state_observation_preserves_both_groups(synthetic):
    h = synthetic
    h.respond(DRAW, _BudgetExpired())
    result = h.run()
    assert result["skipped"] == "budget_exceeded"
    assert h.counts() == ORIGINAL
    assert h.clients[0].calls == [("GET", DRAW)]


def test_budget_during_draw_keeps_observed_draw_and_unobserved_box(synthetic):
    h = synthetic
    h.respond(DRAW, _draw())
    h.respond(DRAW + "/draw", _BudgetExpired(), method="POST")
    result = h.run(max_draws=1)
    assert result["skipped"] == "budget_exceeded"
    assert h.counts() == (2, 4, 5, 13)


@pytest.mark.parametrize("read_only", [False, True])
def test_budget_on_box_read_keeps_confirmed_draw_zero_and_previous_box(synthetic, read_only):
    h = synthetic
    h.respond(DRAW, _draw(0, 0))
    h.respond(BOX, _BudgetExpired())
    h.run(draw=not read_only, box=not read_only)
    assert h.counts() == (0, 0, 5, 13)


def test_existing_busy_backoff_preserves_both_unobserved_groups(synthetic):
    h = synthetic
    h.busy.add(1)
    result = h.run()
    assert result["skipped"] == "busy_backoff"
    assert h.counts() == ORIGINAL
    assert h.clients[0].calls == []


@pytest.mark.parametrize("reason", ["LOTTERY_BUSY", "synthetic_post_failure"])
def test_failed_draw_post_keeps_observed_counts_and_preserves_unread_box(synthetic, reason):
    h = synthetic
    h.respond(DRAW, _draw())
    h.respond(DRAW + "/draw", (503, {"reason": reason}), method="POST")
    if reason != "LOTTERY_BUSY":
        h.respond(BOX, (503, {"reason": "synthetic_box_failure"}))
    h.run(max_draws=1)
    assert h.counts() == (2, 4, 5, 13)


@pytest.mark.parametrize("response", [_BudgetExpired(), (503, {"reason": "LOTTERY_BUSY"}),
                                     (503, {"reason": "synthetic_post_failure"})])
def test_partial_box_run_keeps_last_observation(synthetic, response):
    h = synthetic
    h.respond(DRAW, _draw(0, 0))
    h.respond(BOX, _box(2, 6))
    h.respond(BOX + "/open", _ok({"available": 1}), response, method="POST")
    h.run(max_boxes=2)
    assert h.counts() == (0, 0, 1, 7)


def test_redeem_preserves_checkin_fields(synthetic):
    h = synthetic
    h.respond(DRAW, _draw(0, 0))
    h.respond(BOX, _box(0, 0))
    h.run(checkin=False)
    row = h.db.state
    assert (row.day, row.checkin_status, row.checkin_amount) == (DAY, "ok", 300)


def test_reward_status_still_recovers_checkin_from_today_event(synthetic):
    h = synthetic
    h.db.state.checkin_status = "skipped"
    h.db.state.checkin_amount = 0
    row = h.ns["reward_status"](h.db, account_id=1)[0]
    assert row["claimed_today"] is True
    assert (row["checkin_status"], row["checkin_amount"]) == ("already", 300)


def test_native_full_module_connections_and_fixed_result_api(synthetic):
    h = synthetic
    source = Path(h.native.__file__).resolve()
    assert source == Path(__file__).resolve().parents[1] / "admin/platform/xingchi/services/rewards.py"
    for name in ("run_account", "_run_account", "_save_state", "_save_events", "reward_status"):
        function = getattr(h.native, name)
        assert Path(function.__code__.co_filename).resolve() == source
        assert function.__globals__ is h.native.__dict__
    h.respond("/api/v1/user/checkin", _ok({"claimed_today": True, "today": DAY}))
    result = h.run(checkin=True, checkin_only=True)
    assert set(result) == set(h.ns["_empty_result"](1, "manual")) | {"elapsed_ms"}
    assert result["boxes_opened"] == result["boxes"] == 0
    assert h.db.commits == 2  # unchanged state + native event persistence connections
    assert h.db.events[-1].action == "checkin" and h.db.events[-1].status == "already"


@pytest.mark.parametrize("path,present_key", [(DRAW, "available_tickets"),
                                                (DRAW, "used_tickets"),
                                                (BOX, "available"), (BOX, "used")])
@pytest.mark.parametrize("read_only", [False, True])
def test_incomplete_group_does_not_save_half_snapshot(synthetic, path, present_key, read_only):
    h = synthetic
    h.respond(DRAW, _ok({present_key: 0}) if path == DRAW else _draw(0, 0))
    h.respond(BOX, _ok({present_key: 0}) if path == BOX else _box(0, 0))
    h.run(draw=not read_only, box=not read_only)
    assert h.counts() == ((7, 11, 0, 0) if path == DRAW else (0, 0, 5, 13))


@pytest.mark.parametrize("response", [_BudgetExpired(), (503, {"reason": "LOTTERY_BUSY"}),
                                     (503, {"reason": "synthetic_post_failure"})])
def test_partial_draw_run_keeps_successful_consumption(synthetic, response):
    h = synthetic
    h.respond(DRAW, _draw(2, 4))
    h.respond(DRAW + "/draw", _ok({"available_tickets": 1}), response, method="POST")
    if isinstance(response, tuple) and response[1]["reason"] != "LOTTERY_BUSY":
        h.respond(BOX, (503, {"reason": "synthetic_box_failure"}))
    result = h.run(max_draws=2)
    assert h.counts() == (1, 5, 5, 13)
    assert result["drawn"] == 1 and len(result["draw_items"]) == 1


def test_daily_limit_keeps_observed_counts_without_post(synthetic):
    h = synthetic
    h.respond(DRAW, _ok({"available_tickets": 7, "used_tickets": 11,
                         "daily_limit": 3, "draws_today": 3}))
    h.respond(BOX, _box(0, 0))
    result = h.run(max_draws=20)
    assert h.counts() == (7, 11, 0, 0) and result["drawn"] == 0
    assert h.clients[0].calls == [("GET", DRAW), ("GET", BOX)]


@pytest.mark.parametrize("budget_expired", [False, True])
def test_access_not_observed_preserves_nonzero_counts(synthetic, monkeypatch, budget_expired):
    h = synthetic
    def denied(client):
        client.budget_exceeded = budget_expired
        return False
    monkeypatch.setattr(h.ns["_RewardClient"], "ensure_access", denied)
    result = h.run()
    assert h.counts() == ORIGINAL and h.clients[0].calls == []
    assert result["skipped"] == ("budget_exceeded" if budget_expired else "need_login")


def test_live_balance_write_and_fixed_zero_results_remain_compatible(synthetic, monkeypatch):
    h = synthetic
    writes = []
    def live(client, **options):
        assert options == {"force": True}
        client.balance_confirmed = True
        return 123.456789
    monkeypatch.setattr(h.ns["_RewardClient"], "read_balance", live)
    h.ns["_merge_auth"] = lambda db, acc, **values: writes.append((db, acc, values))
    h.respond(DRAW, _draw(0, 0))
    h.respond(BOX, _box(0, 0))
    result = h.run()
    assert writes == [(h.db, h.db.account, {"balance": 123.456789, "balance_confirmed": True})]
    assert result["balance"] == 123.456789 and result["ok"] is True
    assert all(type(result[key]) is int and result[key] == 0 for key in
               ("tickets_available", "tickets_used", "boxes_available", "boxes_opened"))


@pytest.mark.parametrize("value", [float("inf"), float("nan")])
def test_nonfinite_observation_is_unknown(synthetic, value):
    assert synthetic.ns["_observed_counts"](200, {"code": 0, "data": {"a": value, "u": 0}},
                                               "a", "u") == (None, None)
