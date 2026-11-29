"""设备串单一来源回归（2026-11-29）。

锁的是 #124 之后仍然存在的缺口：legacy（非 snapshot）模式下
`uskey.qimei36()` 明明读到了真值表里**已注册**的设备串，请求链路却各自
调 `device.for_account()` 重算派生值 —— TLV 两处与 header 虽然「一致」，
但一致到了一个上游从没见过的派生串上，结果还是 4100404。

三条断言：

  1. 表里有真值 → header 与 TLV 两处都必须是表里那一串；
  2. 表里没有   → header、TLV、按 openid 派生值三者一致（兜底不能断）；
  3. 签名器自己带设备串（remote / dll 形态）→ header 跟着签出来的字节走。

测试里的账号与设备串全是占位值：不含任何真实账号或真实设备身份。
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from admin.platform.marvis.core import (  # noqa: E402
    device,
    endpoints,
    uskey,
    uskey_local,
    uskey_signer,
)

#: 账号占位：uid / openid / guid 全 test 值，且 uid != openid：
#: 真值表按账号键（uid）查，派生按 openid 走，两者不能混。
ACCT = {
    "openid": "openid-single-source-test",
    "uid": "UID-SINGLE-SOURCE",
    "guid": "guid-test",
    "access_token": "token-test",
    "login_type": "QC",
}

#: 合成「已注册」设备串：24 hex 摘要 + 格式标记 3000 + 8 hex 尾段（全占位）。
TABLE_DEVICE = "a1b2c3d4e5f60718293a4b5c" + "3000" + "deadbeef"


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    """切到 legacy 真值表模式（关掉 snapshot），签名走纯 Python mint。"""
    monkeypatch.delenv("QIMEI_SNAPSHOT_PATH", raising=False)
    monkeypatch.delenv("QIMEI_MANAGED_IDENTITY", raising=False)
    monkeypatch.delenv("MARVIS_QIMEI36", raising=False)
    monkeypatch.delenv("MARVIS_USKEY_FORCE_SIDECAR", raising=False)
    monkeypatch.setenv("MARVIS_USKEY_BACKEND", "mint")
    table = tmp_path / "qimei_table.json"
    monkeypatch.setenv("QIMEI_TABLE_PATH", str(table))
    monkeypatch.setenv("QIMEI_POOL_PATH", str(tmp_path / "qimei_pool.json"))

    def write(entries):
        table.write_text(json.dumps(entries), encoding="utf-8")
        return table

    return write


def _marvis_ext():
    """走真实请求头组装，返回 (MarvisExt, TLV 处设备串1, TLV 处设备串2)。"""
    headers = endpoints.llm_headers(ACCT)
    ext = json.loads(headers["Ual-Access-MarvisExt"])
    tlv = uskey_local.decode_uskey(ext["uskey"])["tlv"]
    start = uskey_local.OFF_QIMEI1
    return (ext,
            tlv[start:start + 18].hex(),
            tlv[uskey_local.OFF_QIMEI2:uskey_local.OFF_QIMEI2 + 18].hex())


def test_registered_table_device_reaches_signing_and_header(legacy):
    """真值表命中：签名与 header 都必须用表里那一串，不能各自派生。"""
    legacy({ACCT["uid"]: TABLE_DEVICE})
    assert uskey.table_device(ACCT["uid"]) == TABLE_DEVICE, "前置条件：表里要有真值"

    ext, qimei1, qimei2 = _marvis_ext()

    assert ext["qimei36"] == TABLE_DEVICE
    assert qimei1 == qimei2 == TABLE_DEVICE


def test_without_table_entry_derived_device_stays_consistent(legacy):
    """表里没有真值：仍然走原派生值，三处保持一致（兜底不能断）。"""
    legacy({})
    assert uskey.table_device(ACCT["uid"]) == ""

    ext, qimei1, qimei2 = _marvis_ext()
    derived = device.for_account(ACCT["openid"])[0]

    assert ext["qimei36"] == qimei1 == qimei2 == derived
    assert device.is_well_formed(ext["qimei36"]), "派生值也要是合法 qimei36"


def test_header_follows_the_device_baked_by_the_signer(legacy, monkeypatch):
    """remote / dll 用自己的设备串签 —— header 必须跟着签出来的字节走。"""
    legacy({})
    baked = "1234567890abcdef12345678" + "3000" + "0badc0de"

    def fake_sign_for(busiid, bus_info, openid, *, device_qimei="", dev18=None):
        return uskey_local.mint_uskey(baked, bus_info,
                                      uskey.dev18_for(openid, baked))

    monkeypatch.setattr(uskey_signer, "sign_for", fake_sign_for)

    ext, qimei1, qimei2 = _marvis_ext()

    assert qimei1 == qimei2 == baked
    assert ext["qimei36"] == baked, "header 不能拿本地派生值顶替签名器实际用的设备串"
