"""上游自行结算的平台，不能再扣一次本地账号余额。

`record_usage()` 原来只有一个账本：任何平台的用量都会扣 `account.balance_remain`。
星驰这类站点是**按 key 在服务端结算**的，本地余额只是同步过来的展示值；
再扣一次会让本地余额和站点越差越多。

但网关 Key 的预算（`credit_used`）是本地独立账本，仍要累计。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="miraihub-billing-"))
os.environ.setdefault("ADMIN_DATABASE_URL", "sqlite:///" + (_TMP / "billing.db").as_posix())
os.environ.setdefault("ADMIN_JWT_SECRET", "billing-test-secret-at-least-32-bytes")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from admin.config import settings  # noqa: E402
from admin.db import Base  # noqa: E402
from admin.models import Account, ApiKey  # noqa: E402
from admin.platform import shared  # noqa: E402

_USAGE = {"total_tokens": 1000, "credits": 40}


def _setup():
    engine = create_engine(settings.DATABASE_URL, future=True)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    acc = Account(platform="xingchi", uid="u-1", name="acc", auth_json="{}",
                  status="active", balance_remain=1000)
    db.add(acc)
    db.commit()
    db.refresh(acc)
    key = ApiKey(name="k", key_hash="hash-1", account_id=acc.id, credit_used=0)
    db.add(key)
    db.commit()
    db.refresh(key)
    return db, engine, acc.id, key.id


def _record(db, account_id, key_id, **kwargs):
    return shared.record_usage(
        db, key_id=key_id, account_id=account_id, model="gpt-6.1-sol",
        usage=dict(_USAGE), public_platform="xingchi", storage="xingchi", **kwargs)


def test_external_settlement_keeps_account_balance_but_charges_key():
    db, engine, account_id, key_id = _setup()
    try:
        assert _record(db, account_id, key_id, deduct=False, charge_key=True)
        db.expire_all()
        assert db.get(Account, account_id).balance_remain == 1000
        assert float(db.get(ApiKey, key_id).credit_used) == 40
    finally:
        db.close()
        Base.metadata.drop_all(engine)


def test_default_still_deducts_account_balance():
    db, engine, account_id, key_id = _setup()
    try:
        assert _record(db, account_id, key_id)
        db.expire_all()
        assert db.get(Account, account_id).balance_remain == 960
        assert float(db.get(ApiKey, key_id).credit_used) == 40
    finally:
        db.close()
        Base.metadata.drop_all(engine)
