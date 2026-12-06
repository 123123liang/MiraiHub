"""Xingchi single-record chunks must preserve nested wrapper fields."""
import json
from types import SimpleNamespace

import pytest

from admin.models import Account
from admin.platform.xingchi.services import accounts as xa
from admin.routers import accounts as route
from tests.test_xingchi_import_contract_p27 import world, record, run_route


@pytest.mark.parametrize("wrapper", ["accounts", "items"])
@pytest.mark.parametrize("nested", ["accounts", "items"])
def test_one_nested_record_is_imported_once_by_real_http_job(world, wrapper, nested):
    outer = record("outer", **{nested: [record("inner1"), record("inner2")]})
    source = json.dumps({wrapper: [outer]}, ensure_ascii=False)
    direct = xa.import_batch(world.db, source)
    assert (direct["total"], direct["added"], direct["failed"]) == (1, 1, 0)
    job = run_route(world, source)
    result = job["result"]
    assert job["total"] == job["done"] == result["total"] == 1
    assert (result["added"], result["updated"], result["failed"]) == (0, 1, 0)
    assert [a.uid for a in world.db.query(Account).all()] == [outer["email"]]
    assert len(world.closed) == len(world.scheduled) == 1


@pytest.mark.parametrize("nested", ["accounts", "items"])
def test_nested_single_tail_after_five_keeps_original_identity(world, nested):
    outer = record("outer-tail", **{nested: [record("inner1"), record("inner2")]})
    rows = [record(n) for n in range(5)] + [outer]
    source = json.dumps({"accounts": rows})
    direct = xa.import_batch(world.db, source)
    assert (direct["total"], direct["added"]) == (6, 6)
    job = run_route(world, source)
    result = job["result"]
    assert job["total"] == job["done"] == result["total"] == 6
    assert (result["added"], result["updated"], result["failed"]) == (0, 6, 0)
    assert world.db.query(Account).count() == 6
    assert world.db.query(Account).filter(Account.uid == outer["email"]).one()
    assert [done for done, _ in world.runner.job.progress][-1] == 6


def test_placeholder_and_offset_survive_nested_single_tail(world):
    outer = record("outer-eleven", items=[record("inner1"), record("inner2")])
    rows = [record(n) for n in range(5)] + [None] + [record(n) for n in range(6, 10)] + [outer]
    source = json.dumps({"items": rows})
    direct = xa.import_batch(world.db, source)
    assert (direct["total"], direct["added"], direct["failed"]) == (11, 10, 1)
    job = run_route(world, source)
    result = job["result"]
    assert job["total"] == job["done"] == result["total"] == 11
    assert (result["added"], result["updated"], result["failed"]) == (0, 10, 1)
    assert len(result["errors"]) == 1 and result["errors"][0].startswith("第 6 条")
    assert world.db.query(Account).count() == 10
    assert max(done for done, _ in world.runner.job.progress) == 11


@pytest.mark.parametrize("count", [6, 201])
def test_other_platform_chunk_bytes_stay_original_jsonl(world, monkeypatch, count):
    rows = [{"email": "synthetic-%d@example.invalid" % n, "name": "中文", "nested": [1, 2]} for n in range(count)]
    seen = []
    def importer(db, text, **kwargs):
        seen.append((text, kwargs))
        return {"ok": True, "total": len(text.splitlines())}
    monkeypatch.setattr(route, "_platform_import_module", lambda storage: SimpleNamespace(import_batch=importer))
    job = run_route(world, json.dumps(rows), storage="qoder")
    size = 5 if count <= 50 else 200
    expected = [("\n".join(json.dumps(row, ensure_ascii=False) for row in rows[start:start + size]), {}) for start in range(0, count, size)]
    assert seen == expected
    assert job["total"] == job["done"] == job["result"]["total"] == count


@pytest.mark.parametrize("entry", ["service", "async"])
def test_deep_json_decoder_recursion_is_one_safe_failed_record(world, entry):
    source = "[" * 2000 + "0" + "]" * 2000
    if entry == "service":
        result = xa.import_batch(world.db, source)
    else:
        job = run_route(world, source)
        result = job["result"]
        assert job["total"] == job["done"] == 1
    assert (result["total"], result["failed"], result["added"], result["updated"]) == (1, 1, 0, 0)
    assert not result["ok"]
    assert len(result["errors"]) == 1 and "invalid_json" in result["errors"][0]
    assert len(result["errors"][0]) < 100 and source not in repr(result)
