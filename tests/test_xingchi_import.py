# -*- coding: utf-8 -*-
"""星驰公益站「导入账号」链路（issue #155）。

用户报的现象：控制台在星驰平台下点「添加账号 → 导入账号」，拿到的是
400「不支持的导入平台：xingchi」。原因是通用导入端只认
`<平台>.services.accounts.import_batch`，而星驰模块根本没有这个函数，
`admin/routers/accounts.py::_platform_import_module` 的映射表里也没有
`xingchi` —— 入口画了出来、后端没接。

这里钉住四件事（全部离线，内存 SQLite，不连上游）：

  1. 映射表认得 `xingchi`，且模块暴露 `import_batch`；
  2. `import_batch` 能解析控制台会遇到的三种粘贴形态（JSONL / JSON 数组 / 单对象）；
  3. `upsert` 把 `email` 写进 `auth_json` —— 不写的话「导出 → 再导入」
     拿到的记录没有幂等键，整批报 `email required`（同一个 issue 的另一半）；
  4. `POST /api/accounts/import-async {storage:'xingchi'}` 真的把号存进池子。
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from admin.db import get_db  # noqa: E402
from admin.models import Account, Base  # noqa: E402
from admin.platform.xingchi.services import accounts as xaccounts  # noqa: E402
from admin.security import require_admin  # noqa: E402


def _make_engine():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class ImportBatchParsingTests(unittest.TestCase):
    """`import_batch` 的解析与幂等（不经过 HTTP）。"""

    @classmethod
    def setUpClass(cls):
        cls.engine, cls.Session = _make_engine()

    def setUp(self):
        db = self.Session()
        db.query(Account).filter(Account.platform == "xingchi").delete()
        db.commit()
        db.close()
        self.db = self.Session()

    def tearDown(self):
        self.db.close()

    # ------------------------------------------------------------------ 工具

    def _rows(self):
        return (self.db.query(Account)
                .filter(Account.platform == "xingchi")
                .order_by(Account.id).all())

    # ------------------------------------------------------------------ 用例

    def test_mapping_accepts_xingchi(self):
        """`storage=xingchi` 不能落到「不支持的导入平台」。"""
        from admin.routers import accounts as accounts_router

        module = accounts_router._platform_import_module("xingchi")
        self.assertIs(module, xaccounts)
        self.assertTrue(callable(getattr(module, "import_batch", None)),
                        "星驰模块必须暴露 import_batch，否则 import-async 不认它")

    def test_jsonl_records_are_imported(self):
        text = "\n".join(json.dumps(r) for r in (
            {"email": "a@qq.com", "refresh_token": "rt-a", "key": "sk-a", "key_id": 11},
            {"email": "b@qq.com", "refresh_token": "rt-b", "key": "sk-b", "key_id": 12},
        ))
        result = xaccounts.import_batch(self.db, text)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["added"], 2, result)
        self.assertEqual(result["failed"], 0, result)

        rows = self._rows()
        self.assertEqual([r.uid for r in rows], ["a@qq.com", "b@qq.com"])
        info = json.loads(rows[0].auth_json)
        self.assertEqual(info["refresh_token"], "rt-a")
        self.assertEqual(info["key"], "sk-a")

    def test_json_array_and_single_object_are_accepted(self):
        array = json.dumps([{"email": "c@qq.com", "key": "sk-c"}])
        self.assertEqual(xaccounts.import_batch(self.db, array)["added"], 1)

        single = json.dumps({"email": "d@qq.com", "key": "sk-d"})
        self.assertEqual(xaccounts.import_batch(self.db, single)["added"], 1)
        self.assertEqual(len(self._rows()), 2)

    def test_wrapped_accounts_key_is_unwrapped(self):
        """站点备份有时是 `{"accounts":[...]}`，不能当成「一条没有 email 的记录」。"""
        wrapped = json.dumps({"accounts": [{"email": "e@qq.com", "key": "sk-e"}]})
        result = xaccounts.import_batch(self.db, wrapped)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["added"], 1, result)

    def test_reimport_updates_instead_of_duplicating(self):
        record = {"email": "a@qq.com", "refresh_token": "rt-old", "key": "sk-old"}
        self.assertEqual(xaccounts.import_batch(self.db, json.dumps(record))["added"], 1)

        changed = {"email": "a@qq.com", "refresh_token": "rt-new", "key": "sk-new"}
        result = xaccounts.import_batch(self.db, json.dumps(changed))
        self.assertEqual(result["updated"], 1, result)
        self.assertEqual(result["added"], 0, result)

        rows = self._rows()
        self.assertEqual(len(rows), 1, "同 email 只能有一行")
        info = json.loads(rows[0].auth_json)
        self.assertEqual(info["refresh_token"], "rt-new")

    def test_bare_key_row_becomes_an_account(self):
        """控制台里复制到的常常只有一段 `sk-…`，不能报「缺少 email」直接丢。"""
        result = xaccounts.import_batch(self.db, json.dumps({"key": "sk-only"}))
        self.assertTrue(result["ok"], result)
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertIn("sk-only", rows[0].uid)

    def test_email_lands_in_auth_json_so_export_can_be_reimported(self):
        """`email` 必须进 auth_json：导出走的是 auth_json 原文，幂等键在 uid 里。

        这是 issue #155 的另一半 —— 只补 import_batch 而不同步写 email 时，
        用户「导出一次、再导入」会整批 `email required`。
        """
        xaccounts.import_batch(self.db, json.dumps(
            {"email": "a@qq.com", "refresh_token": "rt-a", "key": "sk-a"}))
        acc = self._rows()[0]
        self.assertEqual(json.loads(acc.auth_json).get("email"), "a@qq.com")

        # 走真实导出的那条路：export_record 里带上 email，原样再导入
        exported = xaccounts.export_record(acc)
        self.assertEqual(exported["email"], "a@qq.com")
        result = xaccounts.import_batch(self.db, json.dumps(exported))
        self.assertEqual(result["failed"], 0, result)
        self.assertEqual(result["updated"], 1, result)
        self.assertEqual(len(self._rows()), 1)

    def test_broken_line_is_reported_not_fatal(self):
        text = json.dumps({"email": "a@qq.com", "key": "sk-a"}) + "\n{not json"
        result = xaccounts.import_batch(self.db, text)
        self.assertEqual(result["added"], 1, result)
        self.assertEqual(result["failed"], 1, result)
        self.assertFalse(result["ok"], "有失败条目时 ok 必须是 False")
        self.assertTrue(result["errors"], result)


class ImportAsyncEndpointTests(unittest.TestCase):
    """`POST /api/accounts/import-async {storage:'xingchi'}` 的端到端行为。"""

    @classmethod
    def setUpClass(cls):
        from admin.routers import accounts as accounts_router

        cls.module = accounts_router
        cls.engine, cls.Session = _make_engine()
        app = FastAPI()
        app.include_router(accounts_router.router)

        def _override():
            db = cls.Session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[require_admin] = lambda: True
        app.dependency_overrides[get_db] = _override
        cls.client = TestClient(app)

    def setUp(self):
        db = self.Session()
        db.query(Account).filter(Account.platform == "xingchi").delete()
        db.commit()
        db.close()

    def _import(self, text, verify=False):
        from unittest.mock import patch

        with patch.object(self.module, "SessionLocal", self.Session):
            response = self.client.post(
                "/api/accounts/import-async",
                json={"storage": "xingchi", "text": text, "verify": verify})
            self.assertEqual(response.status_code, 200, response.text)
            job_id = response.json().get("job_id")
            deadline = time.time() + 15
            status = {}
            while time.time() < deadline:
                status = self.client.get("/api/accounts/job/%s" % job_id).json()
                if status.get("status") in ("finished", "failed"):
                    break
                time.sleep(0.05)
        return status

    def test_import_async_puts_account_into_pool(self):
        status = self._import(json.dumps(
            {"email": "a@qq.com", "refresh_token": "rt-a", "key": "sk-a"}))
        self.assertEqual(status.get("status"), "finished", status)
        result = status.get("result") or {}
        self.assertEqual(result.get("added"), 1, result)

        db = self.Session()
        try:
            rows = (db.query(Account)
                    .filter(Account.platform == "xingchi").all())
        finally:
            db.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].uid, "a@qq.com")

    def test_manual_add_uses_the_platform_validator(self):
        """「手动添加」粘贴星驰记录不能走 WorkBuddy 的 validate_credential。

        那条校验器只认 `auth` / `account` 结构，拿它校验
        `{"email","refresh_token","key"}` 必然 400 —— 星驰下这个按钮一直是死的。
        """
        from admin.platform import loader

        loader.load_platforms()  # 与 main.py 启动时一致；缺了它 registry 里只有 workbuddy

        record = {"email": "m@qq.com", "refresh_token": "rt-m", "key": "sk-m",
                  "key_id": 7, "group": "GPT公益", "group_id": 3}
        response = self.client.post(
            "/api/accounts",
            json={"name": "", "auth_json": json.dumps(record)},
            headers={"X-Platform": "xingchi"})
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertTrue(payload["ok"], payload)
        self.assertFalse(payload["duplicated"], payload)

        # 同一个 email 再来一次 = 覆盖更新，不新增行
        again = self.client.post(
            "/api/accounts",
            json={"name": "", "auth_json": json.dumps(record)},
            headers={"X-Platform": "xingchi"})
        self.assertEqual(again.status_code, 200, again.text)
        self.assertTrue(again.json()["duplicated"], again.text)
        self.assertEqual(again.json()["id"], payload["id"])

    def test_manual_add_without_platform_header_keeps_legacy_validation(self):
        """不带 X-Platform 时仍然是 WorkBuddy 那条路，不能被平台分支顺手放行。"""
        response = self.client.post(
            "/api/accounts", json={"name": "", "auth_json": json.dumps({"foo": 1})})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("validate", response.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
