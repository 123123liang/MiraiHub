"""Fixtures for isolated Xingchi account import tests.

Load explicitly with ``pytest -p tests.xingchi_import_fixtures``. The native
import service, account operations, API routes and temporary SQLite remain
under test; unrelated desktop discovery and background services are inert.
"""
from __future__ import annotations

import importlib
import os
import sys
import tempfile
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


# Set these before admin.config is imported, so deployment .env and database
# settings cannot enter this explicitly selected test process.
os.environ["WORKBUDDY_DESKTOP"] = "1"
os.environ["APP_ENV"] = "dev"
# A temporary file URL supports the native engine's pooling options.
_database_directory = tempfile.TemporaryDirectory(prefix="xingchi-import-db-")
os.environ["ADMIN_DATABASE_URL"] = "sqlite:///" + (
    Path(_database_directory.name) / "global.sqlite3").as_posix()
os.environ["ADMIN_JWT_SECRET"] = "xingchi-import-test-only"


for _name in ("admin.backend", "admin.wb_login", "admin.upstream_errors"):
    sys.modules[_name] = ModuleType(_name)
sys.modules["admin.wb_login"].validate_credential = lambda value: SimpleNamespace(
    ok=False, reason="test validate rejection", meta={})

_codec = ModuleType("admin.credential_codec")
_codec.CredentialDecodeError = type("CredentialDecodeError", (ValueError,), {})
_codec.encrypt_credential = _codec.normalize_credential = lambda value: value
sys.modules[_codec.__name__] = _codec

_security = ModuleType("admin.security")
_security.require_admin = lambda: True
_security.clean_display_name = lambda value: value
sys.modules[_security.__name__] = _security

_loader = ModuleType("admin.platform.loader")


def _load_xingchi_only():
    importlib.import_module("admin.platform.xingchi")
    return {"xingchi": True}


_loader.load_platforms = _load_xingchi_only
sys.modules[_loader.__name__] = _loader


def pytest_unconfigure(config):
    module = sys.modules.get("admin.db")
    if module is not None:
        module.engine.dispose()
    _database_directory.cleanup()


@pytest.fixture(autouse=True)
def _no_background_services(monkeypatch):
    from admin import jobrunner
    from tests.test_xingchi_import_contract_p27 import FakeRunner

    monkeypatch.setattr(jobrunner, "RUNNER", FakeRunner())
    scheduler = ModuleType("admin.scheduler")
    scheduler.ensure_platform_schedules = lambda db: None
    monkeypatch.setitem(sys.modules, scheduler.__name__, scheduler)
