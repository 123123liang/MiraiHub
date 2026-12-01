"""QuWork 凭证注入：把网关里的 API Key 写回客户端。

## 为什么这个平台能「注入」

QuWork 客户端启动时读 `<data>/.dsh/.credentials.yaml` 的 `refs`，把
`QURIVS_LLM_API_KEY` 直接当 provider 密钥用。所以改这个文件 = 让客户端
以该账号身份跑，**不需要**改二进制、不需要逆向。

写之前必须备份（同名 `.wb2api.bak`，只备份一次，避免把好备份覆盖成坏数据）。
"""
from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from admin.models import Account
from admin.platform.quwork.services import accounts as qa
from admin.platform.quwork.services import scan

logger = logging.getLogger("admin.platform.quwork.inject")


def inject_account(db: Session, account: Account, *, data_dir: str = "") -> dict:
    data = qa.credentials_of(account)
    key = qa.token_of(data)
    if not key:
        return {"ok": False, "supported": False,
                "reason": "该账号没有 API Key，无法注入"}
    target = data_dir or str(data.get("source") or "")
    result = scan.write_api_key(key, data_dir=target)
    if result.get("ok"):
        logger.info("QuWork 已注入账号 %s -> %s", account.id, result.get("path"))
    return result
