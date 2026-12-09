"""没接号的平台是「跳过」，不是「同步失败」。

`_catalog_for_platform()` 对没有 active 账号的平台返回空目录 + 原因。
它原来被 `_fetch_catalog()` 一并塞进 `problems`，而 `model_sync` 的判据是
`if fetched <= 0 or problems:` —— 于是只要装了第二个平台却没接号，
每次同步都会报「同步失败」，把真正的凭证/网络失败淹掉。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

import admin.routers.models as models


def _wire(monkeypatch, catalogs: dict) -> None:
    monkeypatch.setattr(models, "_catalog_platforms", lambda _db: list(catalogs))
    monkeypatch.setattr(models, "_catalog_for_platform",
                        lambda _db, storage: dict(catalogs[storage]))


def test_platform_without_accounts_is_skipped_not_a_problem(monkeypatch):
    _wire(monkeypatch, {
        "workbuddy": {"models": [{"id": "m-1"}], "platform": "workbuddy"},
        "qoder": {"models": [], "platform": "qoder", "no_accounts": True,
                  "reason": "该平台没有可用（active）账号"},
    })
    got = models._fetch_catalog(None)
    assert [b["platform"] for b in got["bundles"]] == ["workbuddy"]
    assert got["problems"] == {}
    assert got["skipped"] == {"qoder": "该平台没有可用（active）账号"}


def test_real_failures_still_land_in_problems(monkeypatch):
    _wire(monkeypatch, {
        "workbuddy": {"models": [{"id": "m-1"}], "platform": "workbuddy"},
        "trae": {"models": [], "platform": "trae", "reason": "URLError: 不可达"},
    })
    got = models._fetch_catalog(None)
    assert got["problems"] == {"trae": "URLError: 不可达"}
    assert got["skipped"] == {}


def test_all_platforms_skipped_still_reports_the_reason(monkeypatch):
    _wire(monkeypatch, {
        "qoder": {"models": [], "platform": "qoder", "no_accounts": True,
                  "reason": "该平台没有可用（active）账号"},
    })
    got = models._fetch_catalog(None)
    assert got["bundles"] == got["models"] == got["official"] == []
    assert got["problems"] == {}
    assert got["skipped"] == {"qoder": "该平台没有可用（active）账号"}


def test_all_empty_with_real_problem_still_fails(monkeypatch):
    _wire(monkeypatch, {
        "qoder": {"models": [], "platform": "qoder", "no_accounts": True,
                  "reason": "该平台没有可用（active）账号"},
        "trae": {"models": [], "platform": "trae", "reason": "URLError: 不可达"},
    })
    with pytest.raises(HTTPException) as raised:
        models._fetch_catalog(None)
    assert raised.value.status_code == 502
    assert "trae=URLError: 不可达" in raised.value.detail
