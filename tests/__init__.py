"""Database guard for tests that create, clear or drop tables."""
from __future__ import annotations

from pathlib import Path
import tempfile
from urllib.parse import unquote, urlsplit


def assert_test_database(engine) -> None:
    """Allow only in-memory SQLite or a SQLite file in the temporary tree.

    Inspect the URL without connecting. A test-like username, hostname or
    query parameter does not make a deployment database disposable. Errors
    deliberately omit the URL, which may contain credentials.
    """
    message = ("拒绝在非临时 SQLite 数据库上运行清表用例；"
               "请使用 pytest 的临时库或 SQLite 内存库。")
    try:
        raw = str(getattr(engine, "url", "") or "")
        url = urlsplit(raw)
        if (not raw.lower().startswith(url.scheme.lower() + "://")
                or url.scheme.split("+", 1)[0].lower() != "sqlite"
                or url.netloc or url.query or url.fragment):
            raise AssertionError(message)
        database = unquote(url.path[1:] if url.path.startswith("/") else url.path)
        if database in ("", ":memory:"):
            return
        path = Path(database)
        temporary_root = Path(tempfile.gettempdir()).resolve()
        if not path.is_absolute() or temporary_root not in path.resolve().parents:
            raise AssertionError(message)
    except (OSError, ValueError) as exc:
        raise AssertionError(message) from exc
