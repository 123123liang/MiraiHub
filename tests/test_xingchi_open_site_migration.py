"""Open-site migration regressions: synthetic accounts, fake CDP and fake hosts only."""
from __future__ import annotations

import importlib
import json
from types import SimpleNamespace
from pathlib import Path
import threading

from admin.platform.xingchi.services import browser, open_site as op

import pytest

from admin.platform.xingchi.core.cdp import CDPPage


def test_open_site_service_is_available():
    op = importlib.import_module("admin.platform.xingchi.services.open_site")
    assert op.LOGIN_URL == "https://xingchiapi.com/login"
    assert callable(op.open_window)


def test_cdp_disconnect_does_not_close_target_or_dispose_context():
    calls = []
    page = CDPPage.__new__(CDPPage)
    page.target_id, page.context_id = "target", "context"
    page._page = SimpleNamespace(close=lambda: calls.append("page-socket"))
    page._browser = SimpleNamespace(close=lambda: calls.append("browser-socket"))
    page.disconnect()
    assert calls == ["page-socket", "browser-socket"]
    assert (page.target_id, page.context_id) == ("target", "context")
    assert page._page is page._browser is None


def test_cdp_evaluation_selects_the_requested_execution_context():
    calls = []
    page = CDPPage.__new__(CDPPage)
    page.send = lambda method, params, **kwargs: calls.append((method, params)) or {"result": {"value": "filled"}}
    assert page.evaluate("'filled'", execution_context_id=37) == "filled"
    assert calls == [("Runtime.evaluate", {"expression": "'filled'", "returnByValue": True,
                                            "awaitPromise": True, "contextId": 37})]


def test_open_site_reads_only_saved_credentials_without_writing_or_capturing(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from admin.platform.xingchi.routers import accounts as xrouter
    from admin.security import require_admin

    assert hasattr(xrouter, "xopen"), "the open-site service must be wired into the existing router"
    stored = {"email": "saved@example.invalid", "password": "SYNTHETIC_PASSWORD",
              "access_token": "SYNTHETIC_AT", "refresh_token": "SYNTHETIC_RT"}
    account = SimpleNamespace(id=7, platform=xrouter.xaccounts.PLATFORM,
                              uid="uid@example.invalid", auth_json=json.dumps(stored))
    calls = {"closed": 0, "opened": []}

    class Session:
        def get(self, model, account_id):
            assert model is xrouter.Account
            return account if account_id == 7 else None

        def close(self):
            calls["closed"] += 1

    def open_window(**kwargs):
        calls["opened"].append(kwargs)
        return {"ok": True, "url": xrouter.xopen.LOGIN_URL, "private": True,
                "prefilled": kwargs["email"] is not None}

    monkeypatch.setattr(xrouter, "SessionLocal", Session)
    monkeypatch.setattr(xrouter.xopen, "open_window", open_window)
    monkeypatch.setattr(xrouter.xlogin, "capture", lambda **kw: pytest.fail("open-site must not capture"))
    monkeypatch.setattr(xrouter.xaccounts, "upsert", lambda *a, **kw: pytest.fail("open-site must not write accounts"))
    app = FastAPI()
    app.include_router(xrouter.router)
    app.dependency_overrides[require_admin] = lambda: True
    with TestClient(app) as client:
        response = client.post("/api/xingchi/open-site", json={"account_id": 7,
            "email": "supplied@example.invalid", "password": "SUPPLIED_PASSWORD"})
        assert response.status_code == 200
        assert response.json() == {"ok": True, "url": "https://xingchiapi.com/login",
                                   "private": True, "prefilled": True}
        assert calls["opened"] == [{"email": stored["email"], "password": stored["password"]}]
        assert calls["closed"] == 1 and json.loads(account.auth_json) == stored
        for secret in (*stored.values(), "SUPPLIED_PASSWORD"):
            assert secret not in response.text
        assert client.post("/api/xingchi/open-site", json={}).json()["prefilled"] is False
        assert calls["opened"][-1] == {"email": None, "password": None}
        assert client.post("/api/xingchi/open-site", json={"account_id": 999}).status_code == 404
        assert len(calls["opened"]) == 2



@pytest.fixture(autouse=True)
def close_owned_windows():
    yield
    op._shutdown_windows()
    assert not op._WINDOWS


def _fake_runtime(monkeypatch, tmp_path, status="filled"):
    calls = {"hosts": [], "disconnect": 0, "close": 0, "shutdown": 0, "starts": 0,
             "targets": [], "browser_commands": [], "page_commands": [], "evaluations": 0}

    class Host:
        def __init__(self, **kwargs):
            kwargs.setdefault("port", op._free_port())
            self.__dict__.update(kwargs)
            self._proc = SimpleNamespace(poll=lambda: None, wait=lambda **kw: 0)
            self._xvfb = None
            self.startup_blank_ids = frozenset({"startup-blank", "startup-navigated"})
            calls["hosts"].append(self)

        def ensure(self):
            return {}

        def shutdown(self):
            calls["shutdown"] += 1

    class Page:
        target_id = "synthetic-target"

        def __init__(self, port):
            def send(method, params=None, **kwargs):
                calls["browser_commands"].append((method, params))
                return {"targetInfos": calls["targets"]}
            self._browser = SimpleNamespace(send=send)

        def navigate(self, url):
            assert url == op.LOGIN_URL

        def evaluate(self, script, **kwargs):
            assert kwargs["execution_context_id"] == 101
            calls["evaluations"] += 1
            return status

        def send(self, method, params=None, **kwargs):
            calls["page_commands"].append((method, params))
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "main", "loaderId": "document-one",
                    "url": op.LOGIN_URL, "securityOrigin": op.LOGIN_ORIGIN}}}
            assert method == "Page.createIsolatedWorld"
            assert params["frameId"] == "main" and set(params) == {"frameId", "worldName"}
            return {"executionContextId": 101}

        def disconnect(self):
            calls["disconnect"] += 1

        def close(self):
            calls["close"] += 1

    class Thread:
        def __init__(self, **kwargs):
            assert kwargs["daemon"] is True

        def start(self):
            calls["starts"] += 1

    monkeypatch.setattr(op, "PrivateBrowserHost", Host)
    monkeypatch.setattr(op, "_visible_desktop_available", lambda: True)
    monkeypatch.setattr(op, "CDPPage", Page)
    monkeypatch.setattr(op.threading, "Thread", Thread)
    # Cleanup must also stay inside fake CDP; no real local endpoint is probed.
    monkeypatch.setattr(op, "_http_json", lambda *a, **kw: {"webSocketDebuggerUrl": "ws://127.0.0.1:19191/devtools/browser/fake"})
    monkeypatch.setattr(op, "_Session", lambda *a, **kw: SimpleNamespace(
        send=lambda *a, **kw: {}, close=lambda: None))
    # Actual temporary directories let failure tests verify cleanup.
    original = op.tempfile.mkdtemp
    monkeypatch.setattr(op.tempfile, "mkdtemp", lambda **kwargs: original(dir=tmp_path, **kwargs))
    return calls


def test_private_windows_use_independent_profiles_ports_and_detach(monkeypatch, tmp_path):
    calls = _fake_runtime(monkeypatch, tmp_path)
    first = op.open_window(email="one@example.invalid", password="synthetic-one")
    second = op.open_window(email="two@example.invalid", password="synthetic-two")
    hosts = calls["hosts"]
    assert first == second == {"ok": True, "url": op.LOGIN_URL, "private": True, "prefilled": True}
    assert len({h.profile_dir for h in hosts}) == 2
    assert len({h.port for h in hosts}) == 2 and all(h.port != 9333 for h in hosts)
    assert all(h.private is True for h in hosts)
    assert calls["disconnect"] == 2 and calls["close"] == 0 and calls["shutdown"] == 0
    assert calls["starts"] == 2


def test_no_account_is_also_private_without_claiming_prefill(monkeypatch, tmp_path):
    calls = _fake_runtime(monkeypatch, tmp_path, status="opened")
    assert op.open_window()["prefilled"] is False
    assert calls["hosts"][0].private is True


@pytest.mark.parametrize("email,password", [("x@example.invalid", None), (None, "secret"), ("", "secret"), ("x@example.invalid", "")])
def test_incomplete_credentials_never_start_a_browser(email, password):
    with pytest.raises(op.OpenSiteError, match="没有完整") as caught:
        op.open_window(email=email, password=password)
    assert caught.value.code == "saved_credentials_missing"
    assert not op._WINDOWS


@pytest.mark.parametrize("status,code", [("wrong_page", "unexpected_login_page"),
                                            ("input_present", "login_input_present"),
                                            ("verify_failed", "login_form_unverified"),
                                            (True, "login_form_unverified")])
def test_failed_or_unverified_prefill_cleans_up(monkeypatch, tmp_path, status, code):
    calls = _fake_runtime(monkeypatch, tmp_path, status=status)
    with pytest.raises(op.OpenSiteError) as caught:
        op.open_window(email="x@example.invalid", password="synthetic")
    assert caught.value.code == code
    assert calls["close"] == calls["shutdown"] == 1
    assert calls["starts"] == 0 and not op._WINDOWS
    assert list(tmp_path.iterdir()) == []


def test_timeout_never_reports_opened_as_filled(monkeypatch, tmp_path):
    calls = _fake_runtime(monkeypatch, tmp_path, status="waiting")
    monkeypatch.setattr(op, "FORM_TIMEOUT_S", 0.01)
    with pytest.raises(op.OpenSiteError) as caught:
        op.open_window(email="x@example.invalid", password="synthetic")
    assert caught.value.code == "login_form_timeout"
    assert calls["shutdown"] == 1


def test_unowned_cdp_port_never_receives_credentials(monkeypatch, tmp_path):
    calls = _fake_runtime(monkeypatch, tmp_path)
    original = op.PrivateBrowserHost.ensure
    def reused(self):
        original(self)
        self._proc = None
    monkeypatch.setattr(op.PrivateBrowserHost, "ensure", reused)
    with pytest.raises(op.OpenSiteError) as caught:
        op.open_window(email="x@example.invalid", password="synthetic")
    assert caught.value.code == "private_browser_unowned"
    assert calls["disconnect"] == calls["close"] == 0


def test_window_bound_rejects_without_starting_more_processes(monkeypatch, tmp_path):
    calls = _fake_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(op, "MAX_WINDOWS", 1)
    op.open_window()
    with pytest.raises(op.OpenSiteError) as caught:
        op.open_window()
    assert caught.value.code == "private_windows_full" and len(calls["hosts"]) == 1


@pytest.mark.parametrize("change", [
    {"url": "https://other.invalid/login"}, {"securityOrigin": "https://other.invalid"},
    {"url": "https://xingchiapi.com/register"}, {"urlFragment": "#other"}, {"parentId": "parent"},
])
def test_untrusted_browser_frame_never_receives_credential_code(change):
    frame = {"id": "main", "loaderId": "one", "url": op.LOGIN_URL, "securityOrigin": op.LOGIN_ORIGIN, **change}
    calls = []
    def send(method, *args, **kwargs):
        calls.append(method)
        assert method == "Page.getFrameTree"
        return {"frameTree": {"frame": frame}}
    page = SimpleNamespace(send=send, evaluate=lambda *a, **kw: pytest.fail("untrusted frame received credential code"))
    with pytest.raises(op.OpenSiteError) as caught:
        op._prepare_page(page, email="synthetic@example.invalid", password="synthetic")
    assert caught.value.code == "unexpected_login_page" and calls == ["Page.getFrameTree"]


def test_frame_is_rechecked_after_isolated_world_creation():
    trusted = {"id": "main", "loaderId": "one", "url": op.LOGIN_URL, "securityOrigin": op.LOGIN_ORIGIN}
    frames = iter([trusted, {**trusted, "url": "https://other.invalid/login", "securityOrigin": "https://other.invalid"}])
    def send(method, *args, **kwargs):
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": next(frames)}}
        assert method == "Page.createIsolatedWorld"
        return {"executionContextId": 11}
    page = SimpleNamespace(send=send, evaluate=lambda *a, **kw: pytest.fail("changed frame received credential code"))
    with pytest.raises(op.OpenSiteError) as caught:
        op._prepare_page(page, email="synthetic@example.invalid", password="synthetic")
    assert caught.value.code == "unexpected_login_page"


def test_changed_document_loader_is_retried_before_credential_code():
    trusted = {"id": "main", "loaderId": "one", "url": op.LOGIN_URL, "securityOrigin": op.LOGIN_ORIGIN}
    frames = iter([trusted, {**trusted, "loaderId": "two"}, {**trusted, "loaderId": "two"}, {**trusted, "loaderId": "two"}])
    contexts, evaluations = [], []
    def send(method, *args, **kwargs):
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": next(frames)}}
        assert method == "Page.createIsolatedWorld"
        contexts.append(len(contexts) + 11)
        return {"executionContextId": contexts[-1]}
    page = SimpleNamespace(send=send, evaluate=lambda *a, **kw: evaluations.append(kw["execution_context_id"]) or "filled")
    assert op._prepare_page(page, email="synthetic@example.invalid", password="synthetic") is True
    assert contexts == [11, 12] and evaluations == [12]


def test_only_unchanged_startup_blank_targets_are_closed(monkeypatch, tmp_path):
    calls = _fake_runtime(monkeypatch, tmp_path, status="opened")
    calls["targets"] = [
        {"targetId": "startup-blank", "type": "page", "url": "about:blank"},
        {"targetId": "startup-navigated", "type": "page", "url": "https://example.invalid/"},
        {"targetId": "new-user-blank", "type": "page", "url": "about:blank"},
        {"targetId": "synthetic-target", "type": "page", "url": op.LOGIN_URL},
    ]
    op.open_window()
    assert calls["browser_commands"] == [("Target.getTargets", None),
        ("Target.closeTarget", {"targetId": "startup-blank"})]


def test_cancelled_prefill_never_evaluates_credential_script():
    stop = threading.Event()
    stop.set()
    page = SimpleNamespace(evaluate=lambda *a, **kw: pytest.fail("cancelled prefill evaluated credentials"))
    with pytest.raises(op.OpenSiteError) as caught:
        op._prepare_page(page, email="x@example.invalid", password="synthetic", cancelled=stop)
    assert caught.value.code == "private_window_cancelled"


def test_cancelled_startup_cleans_owned_process_without_attaching(monkeypatch, tmp_path):
    calls = _fake_runtime(monkeypatch, tmp_path)
    def ensure(self):
        next(iter(op._WINDOWS.values())).stop.set()
    monkeypatch.setattr(op.PrivateBrowserHost, "ensure", ensure)
    with pytest.raises(op.OpenSiteError) as caught:
        op.open_window(email="x@example.invalid", password="synthetic")
    assert caught.value.code == "private_window_cancelled"
    assert calls["shutdown"] == 1 and calls["close"] == 0 and not op._WINDOWS


def test_window_expiry_releases_owned_resources(monkeypatch, tmp_path):
    calls = _fake_runtime(monkeypatch, tmp_path)
    op.open_window()
    window = next(iter(op._WINDOWS.values()))
    monkeypatch.setattr(op, "WINDOW_LIFETIME_S", 0)
    window.watch()
    assert window.finished.is_set() and not op._WINDOWS
    assert calls["shutdown"] == 1 and not Path(window.profile).exists()


def test_inner_file_disappearing_during_cleanup_does_not_abandon_profile(monkeypatch, tmp_path):
    _fake_runtime(monkeypatch, tmp_path)
    op.open_window()
    window = next(iter(op._WINDOWS.values()))
    original = op.shutil.rmtree
    attempts = []
    def raced(path):
        attempts.append(path)
        if len(attempts) == 1:
            raise FileNotFoundError(2, "synthetic inner file removed by Chromium", str(Path(path) / "inner"))
        return original(path)
    with monkeypatch.context() as patch:
        patch.setattr(op.shutil, "rmtree", raced)
        window.close()
    assert len(attempts) == 2 and window.finished.is_set()
    assert not Path(window.profile).exists() and not op._WINDOWS


def test_cleanup_failure_retains_bounded_slot_until_retry(monkeypatch, tmp_path):
    _fake_runtime(monkeypatch, tmp_path)
    op.open_window()
    window = next(iter(op._WINDOWS.values()))
    def blocked(path):
        raise PermissionError("synthetic file still locked")
    with monkeypatch.context() as patch:
        patch.setattr(op.shutil, "rmtree", blocked)
        patch.setattr(op.time, "sleep", lambda _: None)
        window.close()
    assert not window.finished.is_set() and window.key in op._WINDOWS
    window.close()
    assert window.finished.is_set() and not op._WINDOWS


def test_no_visible_desktop_fails_before_creating_a_hidden_browser(monkeypatch, tmp_path):
    calls = _fake_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(op, "_visible_desktop_available", lambda: False)
    with pytest.raises(op.OpenSiteError) as caught:
        op.open_window()
    assert caught.value.code == "desktop_required"
    assert not calls["hosts"] and not op._WINDOWS


@pytest.mark.parametrize("binary,flag", [("C:/Browser/msedge.exe", "--inprivate"), ("C:/Browser/chrome.exe", "--incognito")])
def test_private_browser_launch_flags_do_not_use_default_profile(monkeypatch, tmp_path, binary, flag):
    calls = []
    host = browser.BrowserHost(port=12345, profile_dir=str(tmp_path), private=True)
    host.binary = binary
    monkeypatch.setattr(browser.subprocess, "Popen", lambda args, **kwargs: calls.append(args) or SimpleNamespace())
    host._start_browser()
    assert flag in calls[0] and calls[0][-1] == "about:blank"
    assert "--user-data-dir=" + str(tmp_path) in calls[0]
    assert "--remote-debugging-port=12345" in calls[0]


def _fake_private_host(monkeypatch, tmp_path, *, websocket=None, targets=None, alive=True):
    monkeypatch.setenv("XINGCHI_CDP_PORT", "9333")
    monkeypatch.setattr(op, "_free_port", lambda: 19191)
    host = op.PrivateBrowserHost(profile_dir=str(tmp_path), private=True)
    host.binary = "synthetic-chromium"
    calls = []
    monkeypatch.setattr(host, "_start_display", lambda: None)

    def start():
        calls.append("start")
        host._proc = SimpleNamespace(poll=lambda: None if alive else 1)

    def http_json(port, path, **kwargs):
        assert port == 19191
        calls.append(path)
        if path == "/json/version":
            return {"webSocketDebuggerUrl": websocket or "ws://127.0.0.1:19191/devtools/browser/synthetic-owned"}
        assert path == "/json/list"
        return targets if targets is not None else [{"id": "owned-startup", "type": "page", "url": "about:blank"}]

    monkeypatch.setattr(host, "_start_browser", start)
    monkeypatch.setattr(host, "status", lambda: {"cdp_port": host.port})
    monkeypatch.setattr(op, "_http_json", http_json)
    ticks = iter(range(0, 1000, 5))
    monkeypatch.setattr(op.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(op.time, "sleep", lambda _: None)
    return host, calls


@pytest.mark.parametrize("hostname", ["127.0.0.1", "localhost", "[::1]"])
def test_fixed_free_cdp_port_ignores_shared_env_and_snapshots_owned_blanks(monkeypatch, tmp_path, hostname):
    host, calls = _fake_private_host(monkeypatch, tmp_path,
        websocket=f"ws://{hostname}:19191/devtools/browser/synthetic-owned")
    assert host.port == 19191 and host.port not in (0, 9333)
    assert host.private is True and host.profile_dir == str(tmp_path)
    assert host.ensure() == {"cdp_port": 19191}
    assert calls == ["start", "/json/version", "/json/list"]
    assert host.startup_blank_ids == frozenset({"owned-startup"})
    assert host._owned_browser_ws == f"ws://{hostname}:19191/devtools/browser/synthetic-owned"


@pytest.mark.parametrize("websocket", [
    "wss://127.0.0.1:19191/devtools/browser/other",
    "ws://outside.invalid:19191/devtools/browser/other",
    "ws://127.0.0.1:9333/devtools/browser/other",
    "ws://127.0.0.1:19191/devtools/page/other",
    "ws://user@127.0.0.1:19191/devtools/browser/other",
    "ws://user:password@127.0.0.1:19191/devtools/browser/other",
    "ws://127.0.0.1:19191/devtools/browser/other?query=unexpected",
    "ws://127.0.0.1:invalid/devtools/browser/other",
])
def test_private_host_rejects_untrusted_cdp_endpoint(monkeypatch, tmp_path, websocket):
    host, calls = _fake_private_host(monkeypatch, tmp_path, websocket=websocket)
    with pytest.raises(op.OpenSiteError) as caught:
        host.ensure()
    assert caught.value.code == "private_browser_unowned"
    assert host.startup_blank_ids == frozenset() and "/json/list" not in calls


@pytest.mark.parametrize("targets", [[], {}, [
    {"id": "foreign", "type": "page", "url": op.LOGIN_URL}], [
    {"id": "blank", "type": "page", "url": "about:blank"},
    {"id": "foreign", "type": "page", "url": "https://other.invalid/"}],
])
def test_private_host_rejects_content_or_missing_startup_pages(monkeypatch, tmp_path, targets):
    host, _ = _fake_private_host(monkeypatch, tmp_path, targets=targets)
    with pytest.raises(op.OpenSiteError) as caught:
        host.ensure()
    assert caught.value.code == "private_browser_unowned" and not host.startup_blank_ids


def test_private_host_requires_its_child_process_to_be_alive(monkeypatch, tmp_path):
    host, calls = _fake_private_host(monkeypatch, tmp_path, alive=False)
    with pytest.raises(op.OpenSiteError) as caught:
        host.ensure()
    assert caught.value.code == "private_browser_unowned" and calls == ["start"]


def test_unverified_endpoint_cleanup_never_sends_browser_close(monkeypatch, tmp_path):
    calls = _fake_runtime(monkeypatch, tmp_path)
    sent = []
    def unowned(self):
        raise op.OpenSiteError("private_browser_unowned", "synthetic unowned endpoint")
    monkeypatch.setattr(op.PrivateBrowserHost, "ensure", unowned)
    monkeypatch.setattr(op, "_http_json", lambda *a, **kw: {"webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/browser/foreign"})
    monkeypatch.setattr(op, "_Session", lambda url, **kw: SimpleNamespace(
        send=lambda method, **kw: sent.append((url, method)), close=lambda: None))
    with pytest.raises(op.OpenSiteError) as caught:
        op.open_window(email="synthetic@example.invalid", password="synthetic")
    assert caught.value.code == "private_browser_unowned"
    assert calls["shutdown"] == 1 and not op._WINDOWS
    assert sent == [], "cleanup must terminate only the owned child when endpoint ownership failed"


def test_verified_endpoint_cleanup_uses_startup_identity_without_requery(monkeypatch, tmp_path):
    calls = _fake_runtime(monkeypatch, tmp_path)
    owned_ws = "ws://127.0.0.1:19191/devtools/browser/synthetic-owned"
    def owned(self):
        self._owned_browser_ws = owned_ws
    sent = []
    monkeypatch.setattr(op.PrivateBrowserHost, "ensure", owned)
    monkeypatch.setattr(op, "_http_json", lambda *a, **kw: pytest.fail("cleanup must not adopt a changed port endpoint"))
    monkeypatch.setattr(op, "_Session", lambda url, **kw: SimpleNamespace(
        send=lambda method, **kw: sent.append((url, method)), close=lambda: None))
    op.open_window(email="synthetic@example.invalid", password="synthetic")
    window = next(iter(op._WINDOWS.values()))
    window.close()
    assert sent == [(owned_ws, "Browser.close")]
    assert calls["shutdown"] == 1 and window.finished.is_set()


def test_open_site_requires_admin_before_db_or_browser_access(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from admin.platform.xingchi.routers import accounts as xrouter
    monkeypatch.setattr(xrouter, "SessionLocal", lambda: pytest.fail("unauthorized DB read"))
    monkeypatch.setattr(xrouter.xopen, "open_window", lambda **kw: pytest.fail("unauthorized browser start"))
    app = FastAPI()
    app.include_router(xrouter.router)
    with TestClient(app) as client:
        assert client.post("/api/xingchi/open-site", json={"account_id": 7}).status_code == 401


@pytest.mark.parametrize("auth,uid", [
    ({}, "saved@example.invalid"), ({"password": ""}, "saved@example.invalid"),
    ({"password": 123}, "saved@example.invalid"),
    ({"email": 123, "password": "synthetic"}, "saved@example.invalid"),
    ({"email": "   ", "password": "synthetic"}, "saved@example.invalid"),
    ({"password": "synthetic"}, ""), ([], "saved@example.invalid"),
])
def test_missing_or_invalid_saved_credentials_never_open_a_window(monkeypatch, auth, uid):
    from admin.platform.xingchi.routers import accounts as xrouter
    account = SimpleNamespace(platform=xrouter.xaccounts.PLATFORM, uid=uid, auth_json=json.dumps(auth))
    closed = []
    session = SimpleNamespace(get=lambda *a: account, close=lambda: closed.append(True))
    monkeypatch.setattr(xrouter, "SessionLocal", lambda: session)
    monkeypatch.setattr(xrouter.xopen, "open_window", lambda **kw: pytest.fail("incomplete credentials opened browser"))
    result = xrouter.open_site(xrouter.OpenSiteBody(account_id=7))
    assert result["code"] == "saved_credentials_missing" and result["ok"] is False
    assert closed == [True]


def test_saved_uid_is_used_when_auth_email_is_missing(monkeypatch):
    from admin.platform.xingchi.routers import accounts as xrouter
    account = SimpleNamespace(platform=xrouter.xaccounts.PLATFORM, uid=" uid@example.invalid ",
                              auth_json=json.dumps({"password": "synthetic"}))
    monkeypatch.setattr(xrouter, "SessionLocal", lambda: SimpleNamespace(get=lambda *a: account, close=lambda: None))
    calls = []
    monkeypatch.setattr(xrouter.xopen, "open_window", lambda **kw: calls.append(kw) or {"ok": True})
    assert xrouter.open_site(xrouter.OpenSiteBody(account_id=7)) == {"ok": True}
    assert calls == [{"email": "uid@example.invalid", "password": "synthetic"}]


def test_foreign_platform_account_never_opens_a_window(monkeypatch):
    from fastapi import HTTPException
    from admin.platform.xingchi.routers import accounts as xrouter
    account = SimpleNamespace(platform="foreign")
    closed = []
    monkeypatch.setattr(xrouter, "SessionLocal", lambda: SimpleNamespace(get=lambda *a: account, close=lambda: closed.append(True)))
    monkeypatch.setattr(xrouter.xopen, "open_window", lambda **kw: pytest.fail("foreign account opened browser"))
    with pytest.raises(HTTPException) as caught:
        xrouter.open_site(xrouter.OpenSiteBody(account_id=7))
    assert caught.value.status_code == 404 and closed == [True]


@pytest.mark.parametrize("error,code", [(op.OpenSiteError("login_form_timeout", "登录表单未就绪"), "login_form_timeout"),
                                       (RuntimeError("SYNTHETIC_CREDENTIAL_ECHO"), "private_browser_failed")])
def test_open_site_errors_return_safe_summary_without_logging_secrets(monkeypatch, caplog, error, code):
    from admin.platform.xingchi.routers import accounts as xrouter
    def fail(**kwargs):
        raise error
    monkeypatch.setattr(xrouter.xopen, "open_window", fail)
    result = xrouter.open_site()
    assert result["ok"] is False and result["prefilled"] is False
    assert result["private"] is True and result["code"] == code
    assert "SYNTHETIC_CREDENTIAL_ECHO" not in json.dumps(result) + caplog.text


def test_form_script_contains_only_prefill_operations_and_fixed_results():
    script = op._form_script("synthetic@example.invalid", "synthetic-password")
    for prohibited in (".click(", ".submit(", ".requestSubmit(", "localStorage", "sessionStorage",
                       "fetch(", "XMLHttpRequest", "auth_token", "refresh_token"):
        assert prohibited not in script
    assert "HTMLInputElement.prototype" in script
    assert "window !== window.top" in script
    assert "self.origin !== 'https://xingchiapi.com'" in script
    assert "email.form !== pw.form" in script
    assert "email.value && email.value !== emailValue" in script


def test_cdp_default_context_and_existing_close_are_unchanged():
    calls = []
    page = CDPPage.__new__(CDPPage)
    page.send = lambda method, params, **kwargs: calls.append((method, params)) or {"result": {"value": 1}}
    assert page.evaluate("1") == 1
    assert "contextId" not in calls[0][1]
    page.target_id, page.context_id = "target", "context"
    page._page = SimpleNamespace(send=lambda method, **kw: calls.append(method), close=lambda: calls.append("page-socket"))
    page._browser = SimpleNamespace(send=lambda method, params, **kw: calls.append((method, params)), close=lambda: calls.append("browser-socket"))
    page.close()
    assert calls[1:] == ["Page.close", "page-socket", ("Target.disposeBrowserContext", {"browserContextId": "context"}), "browser-socket"]
    assert page.target_id == page.context_id == ""
    assert page._page is page._browser is None


def test_upstream_management_routes_and_pr152_interfaces_remain_available(monkeypatch):
    from admin.platform.xingchi.routers import accounts as xrouter
    from admin.security import require_admin
    # Newer FastAPI retains included subrouters as lazy route containers.
    # The management endpoints checked here are registered directly.
    routes = {r.path: r for r in xrouter.router.routes if hasattr(r, "path")}
    for path in ("/open-site", "/diagnose-bans", "/purge-banned", "/login-capture",
                 "/batch-register", "/checkin-all", "/redeem-all", "/refresh-all"):
        route = routes["/api/xingchi" + path]
        assert require_admin in [dep.call for dep in route.dependant.dependencies]
    assert all(callable(getattr(xrouter.xlogin, name)) for name in ("parse_storage", "build_record", "public_result", "capture"))
    assert issubclass(xrouter.xlogin.CaptureError, RuntimeError)
    assert xrouter.xlogin.parse_storage({"auth_token": "synthetic-token", "auth_user": "[1]"})["user"] == {}
    ops = xrouter.pg.XingchiGateway().account_ops()
    assert callable(ops.diagnose_bans) and callable(ops.purge_banned)


def test_upstream_checkin_gap_and_single_concurrency_are_retained(monkeypatch):
    from admin.platform.xingchi.routers import accounts as xrouter
    calls = {}
    monkeypatch.setattr(xrouter, "_active_ids", lambda: [1, 2])
    monkeypatch.setattr(xrouter.pg, "checkin_gap", lambda: 2.0)
    monkeypatch.setattr(xrouter.random, "random", lambda: 0.25)
    monkeypatch.setattr(xrouter.time, "sleep", lambda delay: calls.setdefault("sleeps", []).append(delay))
    def run_all(trigger, **kwargs):
        calls["trigger"], calls["concurrency"] = trigger, kwargs["concurrency"]
        for aid in kwargs["account_ids"]:
            kwargs["on_item"]({"account_id": aid, "ok": True})
        return {"ok": 2}
    def start(key, count, worker, **kwargs):
        worker(SimpleNamespace(add_item=lambda item: None))
        return SimpleNamespace(id="fake-job")
    monkeypatch.setattr(xrouter.xrewards, "run_all", run_all)
    monkeypatch.setattr(xrouter.jobrunner.RUNNER, "start", start)
    assert xrouter._rewards_job("synthetic", trigger="checkin", key="fake-job")["ok"] is True
    assert calls == {"trigger": "checkin", "concurrency": 1, "sleeps": [2.25]}
