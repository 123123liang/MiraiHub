"""Targeted native-function contracts with synthetic dependencies; no service startup."""
from __future__ import annotations

import ast
import copy
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
PG = ROOT / "admin/platform/xingchi/platform_gateway.py"
REWARDS = ROOT / "admin/platform/xingchi/services/rewards.py"


def method_source():
    tree = ast.parse(PG.read_text(encoding="utf-8"))
    ops = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "_Ops")
    method = next(node for node in ops.body if isinstance(node, ast.FunctionDef) and node.name == "checkin_account")
    cls = ast.ClassDef(name="_Ops", bases=[], keywords=[], body=[copy.deepcopy(method)], decorator_list=[])
    module = ast.fix_missing_locations(ast.Module(body=[cls], type_ignores=[]))
    scope = {"xaccounts": SimpleNamespace(PLATFORM="xingchi")}
    exec(compile(module, str(PG), "exec"), scope)
    return scope["_Ops"]()


def install_rewards(monkeypatch, run):
    services = ModuleType("admin.platform.xingchi.services")
    rewards = ModuleType("admin.platform.xingchi.services.rewards")
    rewards.run_account = run
    services.rewards = rewards
    monkeypatch.setitem(sys.modules, services.__name__, services)
    monkeypatch.setitem(sys.modules, rewards.__name__, rewards)


@pytest.mark.parametrize("status,ok,skipped,reason", [
    ("ok", True, "", "ok"), ("already", True, "", "already"),
    ("skipped", True, "budget_exceeded", "budget_exceeded"),
    ("skipped", False, "busy", "busy"), ("need_login", False, "need_login", "need_login"),
    ("failed", False, "", "checkin_failed"),
])
def test_single_task_delegates_exact_target_and_returns_only_safe_summary(monkeypatch, status, ok, skipped, reason):
    calls = []

    def run(*args, **kwargs):
        calls.append((args, kwargs))
        return {"ok": ok, "skipped": skipped, "checkin": {"status": status}, "unexpected": object()}

    install_rewards(monkeypatch, run)
    result = method_source().checkin_account(object(), SimpleNamespace(id=1, platform="xingchi"))
    assert calls == [((1, "checkin"), {"checkin_only": True})]
    assert set(result) == {"supported", "ok", "reason", "summary"}
    assert result["supported"] is True
    assert result["reason"] == reason
    assert result["ok"] is (ok and status in ("ok", "already"))
    assert isinstance(result["summary"], str) and result["summary"]


def test_wrong_platform_does_not_dispatch_and_failures_are_supported(monkeypatch):
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("unavailable")

    install_rewards(monkeypatch, fail)
    ops = method_source()
    assert ops.checkin_account(object(), SimpleNamespace(id=1, platform="other"))["supported"] is False
    assert calls == []
    result = ops.checkin_account(object(), SimpleNamespace(id=1, platform="xingchi"))
    assert result["supported"] is True
    assert result["ok"] is False
    assert result["reason"] == "checkin_failed"
    assert "unavailable" not in result["summary"]


def test_shared_task_contract_discovers_the_native_instance_delegate(monkeypatch):
    install_rewards(monkeypatch, lambda *args, **kwargs: {"ok": True, "checkin": {"status": "already"}})
    ops = method_source()
    registry = ModuleType("admin.platform.registry")
    registry.spec_of_account = lambda account: SimpleNamespace(realm="")
    registry.load_platform_gateway = lambda spec, realm: SimpleNamespace(account_ops=lambda: ops)
    platform = ModuleType("admin.platform")
    platform.registry = registry
    monkeypatch.setitem(sys.modules, platform.__name__, platform)
    monkeypatch.setitem(sys.modules, registry.__name__, registry)
    router_path = ROOT / "admin/routers/accounts.py"
    tree = ast.parse(router_path.read_text(encoding="utf-8"))
    helper = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_platform_checkin_account")
    scope = {"Session": object, "Account": object, "logger": SimpleNamespace(debug=lambda *args, **kwargs: None)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[copy.deepcopy(helper)], type_ignores=[])), str(router_path), "exec"), scope)
    result = scope["_platform_checkin_account"](object(), SimpleNamespace(id=1, platform="xingchi"))
    assert result["account_id"] == 1
    assert result["task"] == "checkin"
    assert result["supported"] is True
    assert result["ok"] is True
    assert result["reason"] == "already"
    assert set(result["item"]) == {"supported", "ok", "reason", "summary"}


class Column:
    def __eq__(self, other):
        return self

    def in_(self, other):
        return self


def status_source(state):
    tree = ast.parse(REWARDS.read_text(encoding="utf-8"))
    selected = [copy.deepcopy(node) for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name in {"_int", "reward_status"}]
    assert len(selected) == 2
    state_model = type("State", (), {"account_id": Column()})
    event_model = type("Event", (), {name: Column() for name in ["account_id", "amount", "day", "action", "status"]})

    class Query:
        def __init__(self, rows):
            self.rows = rows

        def filter(self, *args):
            return self

        def all(self):
            return self.rows

    db = SimpleNamespace(query=lambda *models: Query([state] if models == (state_model,) and state is not None else []))
    scope = {"_site_today": lambda: "2026-01-01", "XingchiRewardState": state_model, "XingchiRewardEvent": event_model,
             "_CHECKIN_DONE_STATES": ("ok", "already"), "_load_auth": lambda acc: {},
             "_cached_balance": lambda info, acc: None,
             "xaccounts": SimpleNamespace(list_accounts=lambda db: [SimpleNamespace(id=1, uid="", status="active")]),
             "logger": SimpleNamespace(warning=lambda *args: None)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[])), str(REWARDS), "exec"), scope)
    return scope["reward_status"](db)


@pytest.mark.parametrize("value", [None, 0, 3])
def test_status_projection_preserves_null_zero_and_positive(value):
    state = SimpleNamespace(account_id=1, day="2026-01-01", checkin_status="", checkin_amount=0,
                            tickets_available=value, tickets_used=value, boxes_available=value, boxes_opened=value,
                            last_run_at=None, last_error="")
    result = status_source(state)[0]
    for name in ["tickets_available", "tickets_used", "boxes_available", "boxes_opened"]:
        assert result[name] == value


def test_status_projection_without_persisted_row_is_unknown():
    result = status_source(None)[0]
    for name in ["tickets_available", "tickets_used", "boxes_available", "boxes_opened"]:
        assert result[name] is None
