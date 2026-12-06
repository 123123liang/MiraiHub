"""Xingchi import contracts with temporary SQLite and native HTTP/service/Ops."""
from datetime import datetime, timedelta
import json
from types import ModuleType, SimpleNamespace
import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from admin.db import Base, get_db
from admin.models import Account
from admin.platform.xingchi.services import accounts as xa
from admin.platform.xingchi import platform_gateway as pg
from admin.routers import accounts as route
from admin.security import require_admin


class FakeJob:
    def __init__(self, key, total):
        self.key, self.total, self.done = key, total, 0
        self.job_id = "synthetic-" + key
        self.status, self.result = "running", None
        self.started_at = self.updated_at = datetime.utcnow()
        self.progress = []
    def set_phase(self, phase):
        self.phase = phase
    def set_done(self, done, note=""):
        self.done = done
        self.progress.append((done, note))
    def snapshot(self):
        return {"job_id": self.job_id, "status": self.status, "total": self.total, "done": self.done, "result": self.result}

class FakeRunner:
    def __init__(self):
        self.job = self.running = None
        self.starts = 0
    def get(self, key):
        return self.running
    def by_id(self, job_id):
        return self.job if self.job and self.job.job_id == job_id else None
    def start(self, key, total, worker, title=""):
        self.starts += 1
        self.job = FakeJob(key, total)
        self.job.result = worker(self.job)
        self.job.status = "finished"
        return self.job

def record(n=1, **extra):
    return {"email": "synthetic-%s@example.invalid" % n, "key": "sk-synthetic-%s" % n, **extra}

@pytest.fixture
def world(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///" + (tmp_path / "accounts.sqlite3").as_posix(), connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine, tables=[Account.__table__])
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = sessions()
    runner, scheduled, closed = FakeRunner(), [], []
    def factory():
        session = sessions()
        close = session.close
        def close_and_record():
            closed.append(True)
            close()
        session.close = close_and_record
        return session
    monkeypatch.setattr(route, "SessionLocal", factory)
    monkeypatch.setattr(route.jobrunner, "RUNNER", runner)
    scheduler = ModuleType("admin.scheduler")
    scheduler.ensure_platform_schedules = lambda value: scheduled.append(True)
    monkeypatch.setitem(sys.modules, scheduler.__name__, scheduler)
    app = FastAPI()
    app.include_router(route.router)
    def dependency():
        session = sessions()
        try:
            yield session
        finally:
            session.close()
    app.dependency_overrides[get_db] = dependency
    app.dependency_overrides[require_admin] = lambda: True
    with TestClient(app) as client:
        yield SimpleNamespace(db=db, sessions=sessions, runner=runner, client=client, scheduled=scheduled, closed=closed)
    db.close()
    engine.dispose()

def run_route(world, text="", storage="xingchi", **kwargs):
    response = world.client.post("/api/accounts/import-async", json={"storage": storage, "text": text, **kwargs})
    assert response.status_code == 200, response.text
    return response.json()

@pytest.mark.parametrize("entry", ["service", "batch", "ops", "manual", "async"])
@pytest.mark.parametrize("source,uid", [
    ({"account": " account@example.invalid ", "apiKey": " key-alias ", "refreshToken": " rt-alias ", "accessToken": " at-alias "}, "account@example.invalid"),
    ({"email": " ", "account": " ", "uid": " uid@example.invalid ", "key": " ", "api_key": " key-alias ", "refresh_token": " ", "refreshToken": " rt-alias ", "access_token": " ", "accessToken": " at-alias "}, "uid@example.invalid"),
    ({"key_id": 0}, "xingchi-key-0"),
    ({"key": " sk-only "}, "xingchi-key-sk-only"),
    ({"email": "rt@example.invalid", "refreshToken": " rt-only "}, "rt@example.invalid"),
])
def test_real_entrypoints_share_normalization(world, entry, source, uid):
    if entry == "service":
        xa.import_record(world.db, source)
    elif entry == "batch":
        assert xa.import_batch(world.db, json.dumps(source))["added"] == 1
    elif entry == "ops":
        pg._Ops().import_record(world.db, source)
    elif entry == "manual":
        response = world.client.post("/api/accounts", headers={"X-Platform": "xingchi"}, json={"auth_json": json.dumps(source)})
        assert response.status_code == 200, response.text
        assert response.json()["ok"] and not response.json()["duplicated"]
    else:
        assert run_route(world, json.dumps(source))["result"]["added"] == 1
    acc = world.db.query(Account).one()
    info = json.loads(acc.auth_json)
    assert acc.uid == info["email"] == uid
    if "key-alias" in str(source):
        assert (info["key"], info["refresh_token"], info["access_token"]) == ("key-alias", "rt-alias", "at-alias")
    assert not any(k in info for k in ("apiKey", "api_key", "refreshToken", "accessToken"))

@pytest.mark.parametrize("form", ["array", "accounts", "items", "jsonl", "shell"])
def test_bad_rows_keep_order_and_totals_across_real_async(world, form):
    rows = [record(1), 42, None, record(2), False, record(3), []]
    source = {"array": json.dumps(rows), "accounts": json.dumps({"accounts": rows}), "items": json.dumps({"items": rows}), "jsonl": "\n".join(json.dumps(r) for r in rows), "shell": "[\n" + ",\n".join(json.dumps(r) for r in rows) + ",\n]"}[form]
    direct = xa.import_batch(world.db, source)
    result = run_route(world, source)
    assert (direct["added"], direct["failed"], direct["total"]) == (3, 4, 7)
    assert (result["total"], result["done"], result["result"]["total"], result["result"]["failed"]) == (7, 7, 7, 4)
    assert result["result"]["updated"] == 3
    assert len(world.closed) == 1 and len(world.scheduled) == 1
    assert any("7" in e for e in result["result"]["errors"])

@pytest.mark.parametrize("source", ["[]", '{"accounts":[]}', '{"items":[]}', '{"accounts":[],"items":[{}]}'])
def test_empty_wrapper_totals_match(world, source):
    result = run_route(world, source)
    assert result["total"] == result["done"] == result["result"]["total"] == 0
    assert result["result"]["failed"] == 0

@pytest.mark.parametrize("source", ["sk-SYNTHETIC-SECRET", '"sk-SYNTHETIC-SECRET"', 'not-json-SYNTHETIC-SECRET\n[]'])
def test_invalid_text_is_counted_without_echo(world, source):
    direct = xa.import_batch(world.db, source)
    result = run_route(world, source)
    assert direct["failed"] == direct["total"] >= 1
    assert result["result"]["failed"] == result["total"] == direct["total"]
    assert "SYNTHETIC-SECRET" not in repr(direct) + repr(result)

@pytest.mark.parametrize("value", [None, "", "   "])
def test_blank_credentials_do_not_clear_existing_values_or_revive(world, value):
    acc, _ = xa.import_record(world.db, record(refresh_token="old-rt", access_token="old-at", password="old-pw", status="disabled"))
    updated, created = xa.import_record(world.db, {"email": acc.uid, "key": value, "refresh_token": value, "access_token": value, "password": value, "status": "active"})
    assert not created and updated.status == "disabled"
    info = json.loads(updated.auth_json)
    assert (info["key"], info["refresh_token"], info["access_token"], info["password"]) == (record()["key"], "old-rt", "old-at", "old-pw")

def test_identity_precedence_alias_fallback_and_no_dedup_migration(world):
    acc, _ = xa.import_record(world.db, {"email": " e ", "account": "a", "uid": "u", "key_id": 8, "apiKey": " k "})
    assert acc.uid == "e"
    b, _ = xa.import_record(world.db, {"email": " ", "account": " a ", "uid": "u", "key_id": 8, "key": "k"})
    assert b.uid == "a" and b.id != acc.id
    c, _ = xa.import_record(world.db, {"uid": "u", "key_id": 8, "key": "k"})
    assert c.uid == "u"
    xa.import_record(world.db, {"key_id": " ", "key": " k "})
    assert world.db.query(Account).count() == 4

@pytest.mark.parametrize("value,expected", [(12.75, 12), ("12.75", 12), ("-1.5", -1), (0, 0)])
def test_finite_balances_keep_local_integer_compatibility(world, value, expected):
    acc, _ = xa.import_record(world.db, record(balance=value))
    assert acc.balance_total == acc.balance_remain == expected

@pytest.mark.parametrize("value", ["SYNTHETIC-SECRET", "NaN", "Infinity", float("-inf")])
def test_balance_error_never_dirties_existing_row_or_echoes(world, value):
    acc, _ = xa.import_record(world.db, record(balance=5))
    before = acc.auth_json
    result = xa.import_batch(world.db, json.dumps([record(key="must-not-stick", balance=value), record(2)]))
    world.db.expire_all()
    assert (result["added"], result["failed"], result["total"]) == (1, 1, 2)
    assert world.db.get(Account, acc.id).auth_json == before
    assert "SYNTHETIC-SECRET" not in repr(result)

def test_real_dirty_flush_failure_rolls_back_before_following_commit(world):
    acc, _ = xa.import_record(world.db, record())
    before = acc.auth_json
    fired = []
    def fail_one(session, context, instances):
        if not fired and any(a.uid == acc.uid and "must-not-stick" in a.auth_json for a in session.dirty if isinstance(a, Account)):
            fired.append(True)
            raise RuntimeError("database parameters SYNTHETIC-SECRET")
    event.listen(world.db, "before_flush", fail_one)
    result = xa.import_batch(world.db, json.dumps([record(key="must-not-stick"), record(2)]))
    event.remove(world.db, "before_flush", fail_one)
    world.db.expire_all()
    assert fired and (result["added"], result["failed"]) == (1, 1)
    assert world.db.get(Account, acc.id).auth_json == before
    assert "SYNTHETIC-SECRET" not in repr(result)

def test_two_sessions_fresh_read_is_inside_account_lock(world, monkeypatch):
    acc, _ = xa.import_record(world.db, record(refresh_token="old-rt"))
    other = world.sessions()
    fresh = other.get(Account, acc.id)
    info = json.loads(fresh.auth_json)
    info["refresh_token"] = "rotated-rt"
    fresh.auth_json = json.dumps(info)
    other.commit()
    other.close()
    assert json.loads(acc.auth_json)["refresh_token"] == "old-rt"
    real_lock, real_fresh, held = xa.account_lock, xa._fresh, []
    class Lock:
        def __enter__(self):
            self.lock = real_lock(acc.id)
            self.lock.acquire()
            held.append(True)
        def __exit__(self, *args):
            held.pop()
            self.lock.release()
    monkeypatch.setattr(xa, "account_lock", lambda aid: Lock())
    def checked(db, row):
        assert held
        return real_fresh(db, row)
    monkeypatch.setattr(xa, "_fresh", checked)
    updated, _ = xa.import_record(world.db, record(key="new-key"))
    assert json.loads(updated.auth_json)["refresh_token"] == "rotated-rt"
    assert json.loads(updated.auth_json)["email"] == acc.uid

def test_fresh_failure_does_not_fall_back_to_old_snapshot(world, monkeypatch):
    acc, _ = xa.import_record(world.db, record())
    monkeypatch.setattr(xa, "_fresh", lambda *a: (_ for _ in ()).throw(RuntimeError("SYNTHETIC-SECRET")))
    result = xa.import_batch(world.db, json.dumps([record(key="must-not-stick"), record(2)]))
    assert (result["failed"], result["added"]) == (1, 1)
    world.db.refresh(acc)
    assert json.loads(acc.auth_json)["key"] == record()["key"]
    assert "SYNTHETIC-SECRET" not in repr(result)

@pytest.mark.parametrize("kind", ["two", "three", "broken"])
def test_progress_compatibility_and_bounded_errors(world, kind):
    seen = []
    if kind == "two":
        def callback(done, total):
            seen.append((done, total))
    elif kind == "three":
        def callback(done, total, note):
            seen.append((done, total))
    else:
        def callback(*args):
            raise RuntimeError("SYNTHETIC-SECRET")
    result = xa.import_batch(world.db, json.dumps([{}] * 41), on_progress=callback, probe=True, workers=8)
    assert result["failed"] == result["total"] == 41 and len(result["errors"]) == 20
    if kind != "broken":
        assert seen == [(n, 41) for n in range(1, 42)]

def test_async_error_storage_bound_is_twenty(world):
    result = run_route(world, json.dumps([{}] * 51))["result"]
    assert result["failed"] == result["total"] == 51
    assert len(result["errors"]) == 20

@pytest.mark.parametrize("text,expected", [("", []), ("wps_sid=synthetic", []), ('[{"x":1},42,null]', [{"x": 1}]), ('{"x":1}\nnot-json\n[]', [{"x": 1}]), ('{"items":[]}', [{"items": []}]), ('{"accounts":[]}', [{"accounts": []}])])
def test_non_xingchi_parser_is_exactly_legacy(text, expected):
    assert route._parse_backup_records(text) == expected

@pytest.mark.parametrize("text", ['[{"email":"e"},42,null]', '{"items":[{},false]}', '{"accounts":[]}', 'sk-SYNTHETIC', '{"email":"e"}\nnot-json\n[]'])
def test_shared_xingchi_parser_is_service_source(text):
    assert route._parse_backup_records(text, preserve_errors=True) == xa._records_of(text)

@pytest.mark.parametrize("count,sizes", [(11, [5, 5, 1]), (51, [51]), (201, [200, 1])])
def test_existing_chunk_and_progress_contract(world, monkeypatch, count, sizes):
    seen = []
    def importer(db, text, *, on_progress=None, _record_offset=0):
        rows = xa._records_of(text)
        seen.append(len(rows))
        on_progress(len(rows), len(rows), "synthetic-progress")
        return {"ok": True, "added": len(rows), "total": len(rows)}
    monkeypatch.setattr(route, "_platform_import_module", lambda storage: SimpleNamespace(import_batch=importer))
    result = run_route(world, json.dumps([record(n) for n in range(count)]))
    assert seen == sizes and result["done"] == result["total"] == count

def test_non_xingchi_raw_fallback_and_wb_items_verify_preserved(world, monkeypatch):
    seen = []
    def importer(db, text):
        seen.append(text)
        return {"ok": True, "added": 1, "total": 1}
    monkeypatch.setattr(route, "_platform_import_module", lambda storage: SimpleNamespace(import_batch=importer))
    assert run_route(world, " wps_sid=synthetic ", storage="wps-lingxi")["result"]["added"] == 1
    assert seen == ["wps_sid=synthetic"]
    captured = []
    def core(body, db, on_progress):
        captured.append((body.verify, body.items[0].auth_json))
        on_progress(1, 1)
        return {"ok": True, "added": 1, "total": 1}
    monkeypatch.setattr(route, "_batch_add_core", core)
    for storage, verify in [("workbuddy", False), ("codebuddy", True)]:
        run_route(world, storage=storage, items=[{"auth_json": "synthetic-wb"}], verify=verify)
    assert captured == [(False, "synthetic-wb"), (True, "synthetic-wb")]

def test_running_reuse_stale_takeover_and_cleanup(world):
    running = FakeJob("account-import:xingchi", 1)
    world.runner.running = running
    assert run_route(world, json.dumps(record()))["reused"]
    assert world.runner.starts == 0
    running.started_at = running.updated_at = datetime.utcnow() - timedelta(hours=1)
    result = run_route(world, json.dumps(record()))
    assert running.status == "failed" and running.error == "stale_takeover"
    assert result["result"]["added"] == 1 and len(world.closed) == 1

def test_manual_errors_are_safe_and_duplicate_shape_kept(world, monkeypatch):
    response = world.client.post("/api/accounts", headers={"X-Platform": "xingchi"}, json={"auth_json": json.dumps(record(balance="SYNTHETIC-SECRET"))})
    assert response.status_code == 400 and "SYNTHETIC-SECRET" not in response.text
    for duplicate in (False, True):
        good = world.client.post("/api/accounts", headers={"X-Platform": "xingchi"}, json={"auth_json": json.dumps(record())})
        assert good.status_code == 200 and good.json()["duplicated"] is duplicate
        assert set(("id", "name", "ok", "duplicated", "message")) <= good.json().keys()
    original = xa.upsert
    monkeypatch.setattr(xa, "upsert", lambda *a: (_ for _ in ()).throw(RuntimeError("database parameters SYNTHETIC-SECRET")))
    broken = world.client.post("/api/accounts", headers={"X-Platform": "xingchi"}, json={"auth_json": json.dumps(record())})
    assert broken.status_code == 400 and "SYNTHETIC-SECRET" not in broken.text

def test_raw_export_roundtrip_last_wins_and_platform_local_identity(world):
    result = xa.import_batch(world.db, '{"email":"e","key":"first","key":"last","refresh_token":"rt"}')
    assert result["added"] == 1
    acc = world.db.query(Account).one()
    assert json.loads(acc.auth_json)["key"] == "last"
    payload = route._export_items([acc], "backup")[0]
    assert xa.import_batch(world.db, payload)["updated"] == 1
    other = Account(platform="workbuddy", uid="e", name="other", auth_json='{"key":"other"}', status="disabled")
    world.db.add(other)
    world.db.commit()
    xa.import_record(world.db, {"email": "e", "key": "new"})
    world.db.refresh(other)
    assert other.status == "disabled" and json.loads(other.auth_json)["key"] == "other"

@pytest.mark.parametrize("entry", ["direct", "async"])
def test_error_position_cannot_be_spoofed_by_source_metadata(world, entry):
    source = json.dumps([record(n) for n in range(1, 6)] + [{"__import_index__": 998877665544332211, "balance": "SYNTHETIC-SECRET"}, None])
    result = xa.import_batch(world.db, source) if entry == "direct" else run_route(world, source)["result"]
    assert (result["added"], result["failed"], result["total"]) == (5, 2, 7)
    assert result["errors"][0].startswith("第 6 条") and result["errors"][1].startswith("第 7 条")
    assert "998877665544332211" not in repr(result) and "SYNTHETIC-SECRET" not in repr(result)

def test_json_alias_precedence_and_initial_status_contract(world):
    acc, _ = xa.import_record(world.db, {"email": "e", "key": " first ", "apiKey": "second", "refresh_token": " r1 ", "refreshToken": "r2", "access_token": " a1 ", "accessToken": "a2", "status": "disabled"})
    info = json.loads(acc.auth_json)
    assert (info["key"], info["refresh_token"], info["access_token"]) == ("first", "r1", "a1")
    assert acc.status == "disabled"
    other, _ = xa.import_record(world.db, {"email": "other"})
    assert other.status == "active"

@pytest.mark.parametrize("alias", ["key", "upstream_key", "api_key", "apiKey"])
def test_all_old_model_key_aliases_and_oauth_token_boundary(world, alias):
    acc, _ = xa.import_record(world.db, {"uid": "alias", alias: " model-key "})
    assert json.loads(acc.auth_json)["key"] == "model-key"
    oauth, _ = xa.import_record(world.db, {"email": "oauth", "token": "session-token"})
    assert "key" not in json.loads(oauth.auth_json)
    result = xa.import_batch(world.db, '{"token":"session-token"}')
    assert result["failed"] == 1 and "session-token" not in repr(result)

@pytest.mark.parametrize("text,expected", [
    ('[{"x":1},42,null]', [{"x": 1}]),
    ('{"x":1}\nnot-json\n[]', [{"x": 1}]),
    ('{"items":[{"x":1}]}', [{"items": [{"x": 1}]}]),
    ('{"accounts":[]}', [{"accounts": []}]),
])
def test_other_platform_async_inputs_keep_default_filtering(world, monkeypatch, text, expected):
    seen = []
    def importer(db, body):
        rows = [json.loads(line) for line in body.splitlines()]
        seen.extend(rows)
        return {"ok": True, "total": len(rows)}
    monkeypatch.setattr(route, "_platform_import_module", lambda storage: SimpleNamespace(import_batch=importer))
    result = run_route(world, text, storage="qoder")
    assert seen == expected and result["total"] == result["result"]["total"] == len(expected)
