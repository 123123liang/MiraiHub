"""Offline regressions for the Xingchi browser login capture flow."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from admin.platform.xingchi.services import login_capture as lc


class _Query:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *_args):
        return self

    def all(self):
        return list(self.rows)


class _Session:
    def __init__(self, accounts):
        self.accounts = accounts

    def get(self, _model, account_id):
        return next((a for a in self.accounts if a.id == account_id), None)

    def query(self, _model):
        return _Query(self.accounts)

    def close(self):
        pass


class _Job:
    def __init__(self):
        self.items = []

    def set_phase(self, _phase):
        pass

    def beat(self, _message):
        pass

    def add_item(self, item):
        self.items.append(item)


def _account(account_id=7, *, email="person@example.com", platform="xingchi", **info):
    return SimpleNamespace(
        id=account_id,
        platform=platform,
        uid=email,
        auth_json=json.dumps({"email": email, **info}),
    )


def _install_capture_mocks(monkeypatch, *, accounts=(), email="person@example.com",
                           browser_closed=False, temp_profile=True):
    accounts = list(accounts)
    state = {"auth_token": "offline-token",
             "auth_user": json.dumps({"email": email})}
    calls = {"create_key": 0, "upsert": [], "reactivate": []}

    class Host:
        def __init__(self, *, port, profile_dir, private):
            self.port = port
            self._proc = None

        def ensure(self):
            return {}

        def shutdown(self):
            pass

    class Page:
        target_id = "offline-target"

        def __init__(self, _port):
            pass

        def navigate(self, _url):
            pass

        def evaluate(self, _script):
            return ""

        def close(self):
            pass

    monkeypatch.setattr(lc, "_LOGIN_LOCK", threading.Lock())
    monkeypatch.setattr(lc.xbrowser, "BrowserHost", Host)
    monkeypatch.setattr(lc, "CDPPage", Page)
    monkeypatch.setattr(lc, "_free_port", lambda: 12345)
    monkeypatch.setattr(lc, "_close_blank_targets", lambda *_args: None)
    monkeypatch.setattr(lc, "_storage", lambda _page: state)
    monkeypatch.setattr(lc, "_browser_closed", lambda *_args: browser_closed)
    monkeypatch.setattr(lc.time, "sleep", lambda _seconds: None)

    if temp_profile:
        monkeypatch.setattr(lc.tempfile, "mkdtemp", lambda **_kwargs: "offline-profile")

    monkeypatch.setattr(lc, "SessionLocal", lambda: _Session(accounts))

    def create_key(*_args, **_kwargs):
        calls["create_key"] += 1
        return {"key": "new-key", "id": 91, "group": {"name": "test"}, "group_id": 3}

    monkeypatch.setattr(lc.pg, "_create_key", create_key)

    def upsert(_db, record):
        calls["upsert"].append(dict(record))
        acc = next((a for a in accounts if a.uid == record["email"]), None)
        created = acc is None
        if acc is None:
            acc = _account(account_id=100 + len(accounts), email=record["email"])
            accounts.append(acc)
        merged = json.loads(acc.auth_json or "{}")
        for name in ("password", "refresh_token", "access_token", "key", "key_id",
                     "group", "group_id", "user_id", "balance"):
            if record.get(name) is not None:
                merged[name] = record[name]
        acc.auth_json = json.dumps(merged)
        return acc, created

    monkeypatch.setattr(lc.xaccounts, "upsert", upsert)
    monkeypatch.setattr(
        lc.xaccounts, "reactivate",
        lambda _db, acc: calls["reactivate"].append(acc.id))

    from admin.platform.xingchi.services import rewards
    monkeypatch.setattr(rewards, "after_login", lambda *_args, **_kwargs: {"ok": True})
    return calls


def test_selected_account_email_mismatch_has_no_key_or_account_side_effects(monkeypatch):
    selected = _account(info_key="unused")
    selected.auth_json = json.dumps({"email": selected.uid, "key": "existing-key"})
    calls = _install_capture_mocks(
        monkeypatch, accounts=[selected], email="someone-else@example.com")

    with pytest.raises(RuntimeError, match="不匹配"):
        lc.capture(account_id=selected.id)

    assert calls["create_key"] == 0
    assert calls["upsert"] == []
    assert calls["reactivate"] == []
    assert lc._LOGIN_LOCK.acquire(blocking=False)
    lc._LOGIN_LOCK.release()


def test_selected_account_requires_captured_email_when_auth_user_is_missing(monkeypatch):
    selected = _account()
    selected.auth_json = json.dumps({"email": selected.uid, "key": "existing-key"})
    calls = _install_capture_mocks(monkeypatch, accounts=[selected])
    monkeypatch.setattr(lc, "_storage", lambda _page: {
        "auth_token": "offline-token", "auth_user": "{}"})
    monkeypatch.setattr(lc.pg, "_req", lambda *_args, **_kwargs: (
        200, {"code": 0, "data": {"email": "someone-else@example.com"}}))

    with pytest.raises(RuntimeError, match="不匹配"):
        lc.capture(account_id=selected.id)

    assert calls["create_key"] == 0
    assert calls["upsert"] == []


def test_email_hint_is_not_used_as_identity_when_me_lookup_fails(monkeypatch):
    calls = _install_capture_mocks(monkeypatch, email="")
    monkeypatch.setattr(lc, "_storage", lambda _page: {
        "auth_token": "offline-token", "auth_user": "{}"})
    monkeypatch.setattr(lc.pg, "_req", lambda *_args, **_kwargs: (503, {}))

    with pytest.raises(RuntimeError, match="无法从登录态确认邮箱"):
        lc.capture(email_hint="caller-controlled@example.invalid")

    assert calls["create_key"] == 0
    assert calls["upsert"] == []


def test_closed_target_is_reported_by_offline_cdp_probe(monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def read(self):
            return b'[{"id":"another-page","type":"page"}]'

    monkeypatch.setattr(lc.urllib.request, "urlopen", lambda *_args, **_kwargs: Response())

    assert lc._target_is_open(12345, "capture-target") is False


def test_job_key_state_uses_the_merged_account_after_concurrent_key_arrives(monkeypatch):
    existing = _account()
    existing.auth_json = json.dumps({"email": existing.uid})
    _install_capture_mocks(monkeypatch, accounts=[existing])
    original_upsert = lc.xaccounts.upsert

    def upsert_with_concurrent_key(db, record):
        merged = json.loads(existing.auth_json)
        merged["key"] = "arrived-during-capture"
        existing.auth_json = json.dumps(merged)
        return original_upsert(db, record)

    monkeypatch.setattr(lc.xaccounts, "upsert", upsert_with_concurrent_key)

    def fail_key_creation(*_args, **_kwargs):
        raise RuntimeError("offline key creation stub")

    monkeypatch.setattr(lc.pg, "_create_key", fail_key_creation)
    job = _Job()
    lc.capture(job)

    assert job.items[0]["state"] == "ok"
    assert job.items[0]["error"].startswith("建 key 失败")


@pytest.mark.parametrize("account", [None, _account(platform="workbuddy")])
def test_invalid_selected_account_fails_before_profile_setup(monkeypatch, account):
    accounts = [] if account is None else [account]
    _install_capture_mocks(monkeypatch, accounts=accounts)
    monkeypatch.setattr(
        lc.tempfile, "mkdtemp",
        lambda **_kwargs: pytest.fail("profile creation should not be reached"))

    with pytest.raises(ValueError, match="不存在|不属于"):
        lc.capture(account_id=7)

    assert lc._LOGIN_LOCK.acquire(blocking=False)
    lc._LOGIN_LOCK.release()


def test_unselected_existing_email_reuses_key_and_merged_key_drives_job_state(monkeypatch):
    existing = _account(info_key="unused")
    existing.auth_json = json.dumps({"email": existing.uid, "key": "existing-key"})
    calls = _install_capture_mocks(
        monkeypatch, accounts=[existing], email="  PERSON@EXAMPLE.COM ")
    monkeypatch.setattr(
        lc.pg, "_create_key",
        lambda *_args, **_kwargs: pytest.fail("an existing account key must be reused"))
    job = _Job()

    result = lc.capture(job)

    assert result["created"] is False
    assert result["key_created"] is False
    assert calls["create_key"] == 0
    assert calls["upsert"][0]["email"] == existing.uid
    assert "key" not in calls["upsert"][0]
    assert job.items[0]["state"] == "ok"


def test_user_closed_browser_fails_promptly_and_releases_lock(monkeypatch):
    _install_capture_mocks(monkeypatch, browser_closed=True)
    monkeypatch.setattr(lc, "_storage", lambda _page: pytest.fail("closed browser polled"))

    with pytest.raises(RuntimeError, match="窗口已关闭"):
        lc.capture()

    assert lc._LOGIN_LOCK.acquire(blocking=False)
    lc._LOGIN_LOCK.release()


def test_temp_profile_failure_releases_login_lock(monkeypatch):
    _install_capture_mocks(monkeypatch, temp_profile=False)

    def fail_mkdtemp(**_kwargs):
        raise OSError("offline temp failure")

    monkeypatch.setattr(lc.tempfile, "mkdtemp", fail_mkdtemp)
    with pytest.raises(OSError, match="offline temp failure"):
        lc.capture()

    assert lc._LOGIN_LOCK.acquire(blocking=False)
    lc._LOGIN_LOCK.release()


@pytest.mark.parametrize('stage', ['create_key', 'reactivate'])
def test_failure_logs_do_not_include_upstream_exception_payload(monkeypatch, caplog, stage):
    marker = 'synthetic-sensitive-upstream-echo'
    selected = _account(key='synthetic-existing-key')
    calls = _install_capture_mocks(monkeypatch, accounts=[selected] if stage == 'reactivate' else [])
    def fail(*args, **kwargs):
        raise RuntimeError(marker)
    if stage == 'create_key':
        monkeypatch.setattr(lc.pg, '_create_key', fail)
    else:
        monkeypatch.setattr(lc.xaccounts, 'reactivate', fail)
    result = lc.capture(account_id=selected.id if stage == 'reactivate' else None)
    assert calls['upsert']
    assert marker not in json.dumps(result)
    assert marker not in caplog.text


def test_key_creation_error_does_not_include_upstream_response(monkeypatch):
    marker = 'synthetic-sensitive-upstream-echo'
    monkeypatch.setattr(lc.pg, '_req', lambda *a, **k: (429, {'code': 9, 'message': marker}))
    with pytest.raises(RuntimeError) as error:
        lc.pg._create_key('synthetic-token')
    assert '429' in str(error.value)
    assert marker not in str(error.value)
