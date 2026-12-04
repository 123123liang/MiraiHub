"""星驰「浏览器登录抓取」切片：纯逻辑回归（不启浏览器、不连网、不连库）。

覆盖四件事：

* 站点 localStorage 快照 → 入库记录的归一（含 `auth_user` 缺失、坏 JSON、
  `balance` 缺失等容错）；
* 入库记录字段齐全，且 refresh/access token 不会被空串写成有效值；
* 对外结果 / 脱敏视图里**没有** `refresh_token` / `access_token` 原文；
* 失败路径给的是结构化错误（`parse_storage` 返回 ok:False / `CaptureError`
  带 code），而不是 KeyError / JSONDecodeError 这种裸异常。

这些用例只碰模块里的纯函数，**不建立数据库会话、不发任何 HTTP、不拉浏览器**。
"""
from __future__ import annotations

import json

import pytest

from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.services import login_capture as L

ACCESS = "at-4f9c2b-secret"
REFRESH = "rt-8d1e7a-secret"


def test_parse_storage_normalizes_site_payload() -> None:
    """站点给 dict / JSON 字符串两种 auth_user 都要归一成同一份字段。"""
    as_dict = L.parse_storage({
        "auth_token": ACCESS,
        "refresh_token": REFRESH,
        "auth_user": {"email": "  u@example.com ", "balance": 300, "id": 42},
    })
    assert as_dict["ok"] is True
    assert as_dict["access_token"] == ACCESS
    assert as_dict["refresh_token"] == REFRESH
    assert as_dict["email"] == "u@example.com"      # 去空白
    assert as_dict["balance"] == 300
    assert as_dict["user"]["id"] == 42

    as_text = L.parse_storage({
        "auth_token": "  " + ACCESS + "  ",           # token 也去空白
        "auth_user": json.dumps({"email": "t@example.com", "balance": "12.5"}),
    })
    assert as_text["ok"] is True
    assert as_text["access_token"] == ACCESS
    assert as_text["email"] == "t@example.com"
    assert as_text["balance"] == "12.5"              # 原样透传，转换留给 upsert
    assert as_text["refresh_token"] == ""            # 缺字段 → 空串，不是 KeyError


def test_parse_storage_tolerates_missing_and_broken_fields() -> None:
    """只有 token 是硬要求；其余字段缺/坏都退化成默认值，不抛异常。"""
    only_token = L.parse_storage({"auth_token": ACCESS})
    assert only_token["ok"] is True
    assert only_token["email"] == ""
    assert only_token["balance"] is None
    assert only_token["user"] == {}

    for broken in ("not-json{", "[1,2,3]", 12345, None, object()):
        parsed = L.parse_storage({"auth_token": ACCESS, "auth_user": broken})
        assert parsed["ok"] is True, broken
        assert parsed["user"] == {}, broken
        assert parsed["email"] == "", broken

    # 空 payload / 非 dict 输入：结构化失败，不是 TypeError。
    for empty in ({}, None, "", "garbage", []):
        parsed = L.parse_storage(empty)
        assert parsed["ok"] is False, empty
        assert parsed["error"]["code"] == "missing_auth_token"
        assert isinstance(parsed["error"]["message"], str)


def test_build_record_maps_to_upsert_fields_and_tolerates_gaps() -> None:
    """入库记录按 upsert 约定归一：没有 key / 密码时不硬塞这些键。"""
    parsed = L.parse_storage({
        "auth_token": ACCESS,
        "refresh_token": REFRESH,
        "auth_user": {"email": "u@example.com", "balance": 300},
    })
    record = L.build_record(parsed, email="uid-1@example.com")
    assert record == {
        "email": "uid-1@example.com",   # 用调用方给的 uid，不用站点邮箱
        "refresh_token": REFRESH,
        "access_token": ACCESS,
        "balance": 300,
        "status": "active",
    }
    assert "password" not in record and "key" not in record

    keyed = L.build_record(
        parsed, email="u@example.com", password="Pw-123456",
        key_info={"key": "sk-new", "id": 7, "group": {"name": "default"},
                  "group_id": 3})
    assert keyed["password"] == "Pw-123456"
    assert (keyed["key"], keyed["key_id"], keyed["group"], keyed["group_id"]) == (
        "sk-new", 7, "default", 3)

    # 缺 refresh / 缺 balance / 完全没有 key_info：全部容错，不抛 KeyError。
    bare = L.build_record({"access_token": ACCESS}, email="  u2@example.com  ")
    assert bare["email"] == "u2@example.com"
    assert bare["refresh_token"] is None
    assert bare["balance"] is None
    assert bare["status"] == "active"


def test_public_result_never_leaks_tokens() -> None:
    """任务结果与对外视图只回摘要，token 原文一个都不能出现。"""
    parsed = L.parse_storage({
        "auth_token": ACCESS,
        "refresh_token": REFRESH,
        "auth_user": {"email": "u@example.com"},
    })
    record = L.build_record(parsed, email="u@example.com", password="Pw-123456")

    result = L.public_result(
        email="u@example.com", created=True,
        key_info={"key": "sk-new", "id": 7}, key_error="",
        reward={"ok": True, "checkin": "done", "amount": 300, "balance": 300,
                "queued": False, "error": "", "refresh_token": REFRESH})
    assert set(result) == {"email", "created", "key_created", "error", "reward"}
    assert result["key_created"] is True
    assert result["reward"] == {"ok": True, "checkin": "done", "amount": 300,
                                "balance": 300, "queued": False, "error": ""}
    dumped = json.dumps(result, ensure_ascii=False)
    for secret in (ACCESS, REFRESH, "Pw-123456"):
        assert secret not in dumped

    # 落库记录本身要留凭据（否则抓取没意义），但对外脱敏视图必须剔掉。
    assert record["access_token"] == ACCESS
    cleaned = pg.redact(record)
    assert "access_token" not in cleaned
    assert "refresh_token" not in cleaned
    assert "password" not in cleaned
    assert ACCESS not in json.dumps(cleaned) and REFRESH not in json.dumps(cleaned)


def test_failure_paths_are_structured_not_raised() -> None:
    """失败给 code 而不是裸异常；`capture` 的预检也走同一套结构。"""
    parsed = L.parse_storage({"auth_user": {"email": "u@example.com"}})
    assert parsed == {"ok": False, "error": {
        "code": "missing_auth_token", "message": "浏览器里没有发现 auth_token"}}

    err = L.CaptureError("email_unresolved", "登录成功但无法从登录态确认邮箱；账号未写入")
    assert isinstance(err, RuntimeError)         # jobrunner 的失败路径不用改
    assert err.code == "email_unresolved"
    assert err.payload() == {"ok": False, "error": {
        "code": "email_unresolved", "message": str(err)}}
    assert str(err) == "登录成功但无法从登录态确认邮箱；账号未写入"

    # 预检失败（非法 mode）在任何浏览器/DB 动作之前就停住。
    with pytest.raises(ValueError):
        L.capture(mode="bogus")
    with pytest.raises(ValueError):
        L.capture(mode="register", account_id=1)
