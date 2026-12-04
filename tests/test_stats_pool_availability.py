"""模型池「可用」判定必须和选号用同一个在途键。

`InFlight.full()` 的首行是 `if not uid: return False` —— 空键按契约永远不算满，
所以 `_model_pool_stats_agg()` 里写 `a.uid or ""` 时，空 UID 账号永远不会被判成
「并发已满」：面板把正在满负荷工作的号显示成可用，和 `POOL.available()` 的口径相反。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="miraihub-stats-"))
os.environ.setdefault("ADMIN_DATABASE_URL", "sqlite:///" + (_TMP / "stats-pool.db").as_posix())
os.environ.setdefault("ADMIN_JWT_SECRET", "stats-pool-test-secret-at-least-32-bytes")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from admin.config import settings  # noqa: E402
from admin.db import Base  # noqa: E402
from admin.models import Account  # noqa: E402
from admin.pool import POOL  # noqa: E402
from admin.routers.stats import _model_pool_stats_agg  # noqa: E402


def test_empty_uid_account_at_inflight_limit_is_not_usable():
    engine = create_engine(settings.DATABASE_URL, future=True)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    held = 0
    acc = None
    try:
        acc = Account(platform="workbuddy", name="no-uid", uid="", auth_json="{}",
                      status="active", balance_remain=10_000)
        db.add(acc)
        db.commit()
        db.refresh(acc)

        key = POOL.key_for(acc)
        limit = settings.MAX_IN_FLIGHT
        assert limit > 0, "本回归依赖存在硬并发上限"
        for _ in range(limit):
            if not POOL.acquire(key):
                break
            held += 1
        assert POOL.inflight.full(key, limit) is True

        data = _model_pool_stats_agg(db, "gpt-5-test-model")
        entry = next(item for item in data["accounts"] if item["id"] == acc.id)
        assert entry["usable"] is False, entry
        assert data["summary"]["usable_accounts"] == 0
    finally:
        if acc is not None:
            for _ in range(held):
                POOL.release(POOL.key_for(acc))
        db.close()
        Base.metadata.drop_all(engine)
