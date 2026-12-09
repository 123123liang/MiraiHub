"""Isolate pytest storage, desktop probes and deployment identity switches."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile

import pytest

# Set these before collection can import admin.config or admin.db. Deployment
# database URLs must never be inherited by tests that create or drop tables.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
_TEST_STORAGE = tempfile.TemporaryDirectory(prefix="miraihub-pytest-",
                                          ignore_cleanup_errors=True)
_TEST_DATABASE = Path(_TEST_STORAGE.name) / "admin-test.db"
os.environ["ADMIN_DATABASE_URL"] = "sqlite:///" + _TEST_DATABASE.as_posix()

# Tests may explicitly replace the probe with a stub; collection never probes
# a gateway already serving on the local machine by default.
os.environ.setdefault("MIRAIHUB_SHELL_REUSE_EXTERNAL", "0")

# Device identity and generator routes are configured explicitly by each test.
_SWITCHES = (
    "QIMEI_STATE_DIR",
    "QIMEI_TABLE_PATH",
    "QIMEI_POOL_PATH",
    "QIMEI_SNAPSHOT_PATH",
    "QIMEI_MANAGED_IDENTITY",
    "QIMEI_MAX_OWNERS_PER_DEVICE",
    "QIMEI_GEN_URL",
    "QIMEI_GEN_CMD",
    "QIMEI_GEN_SHELL",
    "QIMEI_GEN_TIMEOUT",
    "QIMEI_GEN_SUDO",
    "QIMEI_PYTHON_GENERATOR_ENABLED",
    "QIMEI_PYTHON_GENERATOR_CONFIG",
    "MARVIS_QIMEI36",
    "MARVIS_USKEY_BACKEND",
    "MARVIS_USKEY_SERVICE",
    "MARVIS_USKEY_FORCE_SIDECAR",
)


def _clear() -> dict:
    saved = {}
    for name in _SWITCHES:
        if name in os.environ:
            saved[name] = os.environ.pop(name)
    return saved


_clear()


#: 这四个文件是「直接 `python tests/xxx.py` 跑」的自检脚本：模块顶层就执行
#: 探测并在结尾 `sys.exit()`。被 pytest 收集到时会以
#: `INTERNALERROR ... SystemExit: 0` 结束整轮，导致一个用例都跑不成。
#: 它们是可用脚本，但不是 pytest 用例，所以只跳过收集，不删文件。
collect_ignore = [
    "test_marvis_keepalive.py",
    "test_marvis_no_redirect.py",
    "test_marvis_stream_framing.py",
    "test_marvis_stream_latency.py",
]


@pytest.fixture()
def db():
    """Return an independent in-memory SQLite session for one test."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from admin.db import Base
    from tests import assert_test_database

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    assert_test_database(engine)
    try:
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine)()
        try:
            yield session
        finally:
            session.close()
            Base.metadata.drop_all(engine)
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def _deployment_env_isolation():
    """每个用例前后都回到「没开任何设备身份开关」的状态。"""
    saved = _clear()
    try:
        yield
    finally:
        _clear()
        os.environ.update(saved)
