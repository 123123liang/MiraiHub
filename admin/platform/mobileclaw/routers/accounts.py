"""MobileClaw 管理接口：`/api/mobileclaw/*`。

    GET  /api/mobileclaw/meta                         平台元信息
    GET  /api/mobileclaw/scan-local                   扫描本机登录态（不含 token）
    POST /api/mobileclaw/import-local                 从本机客户端登录态导入
    POST /api/mobileclaw/import                       导入单条（粘贴 / 导出文件里的一条）
    POST /api/mobileclaw/import-batch                 批量导入（JSON 数组 / JSONL / 导出文件）
    GET  /api/mobileclaw/accounts                     账号列表（服务端分页）
    POST /api/mobileclaw/accounts/{id}/refresh        刷新凭证与额度
    POST /api/mobileclaw/accounts/{id}/test           分段连通性检查
    POST /api/mobileclaw/accounts/{id}/inject         把凭证写回客户端
    POST /api/mobileclaw/accounts/{id}/checkin        单号每日签到
    POST /api/mobileclaw/accounts/{id}/claim          单号领活动（三档或指定档位）
    GET  /api/mobileclaw/accounts/{id}/activities     单号活动状态 + 明细
    GET  /api/mobileclaw/accounts/{id}/credits        活动发放明细（分页）
    GET  /api/mobileclaw/export                       导出（含完整凭证）
    GET  /api/mobileclaw/models                       模型目录（走真实账号拉一次）
    GET  /api/mobileclaw/usage                        用量（本网关账本）
    POST /api/mobileclaw/checkin                      全池每日签到
    POST /api/mobileclaw/activity                     全池领取三档活动奖励
    POST /api/mobileclaw/keepalive                    全池保活（续期 + 刷额度）
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from admin.db import get_db
from admin.models import Account
from admin.platform.mobileclaw.core import client, endpoints
from admin.platform.mobileclaw.services import accounts as acc
from admin.platform.mobileclaw.services import scan as ma_scan
from admin.platform.mobileclaw.services import welfare
from admin.security import require_admin

logger = logging.getLogger("admin.platform.mobileclaw.routers")
router = APIRouter(prefix="/api/mobileclaw", tags=["mobileclaw"])

REALM_KEYS = ("cn",)


def _realm_or_400(realm: str) -> str:
    value = (realm or "").strip().lower()
    if value and value not in REALM_KEYS:
        raise HTTPException(400, detail="realm 必须是 cn")
    return value


def _account_or_404(db: Session, acc_id: int) -> Account:
    account = db.query(Account).filter(
        Account.id == int(acc_id),
        Account.platform == endpoints.PLATFORM).first()
    if account is None:
        raise HTTPException(404, detail="账号不存在")
    return account


@router.get("/meta")
def meta(_: bool = Depends(require_admin)):
    return {
        "platform": endpoints.PLATFORM,
        "regions": [{"key": "cn", "label": "移动云（呼和浩特）",
                     "base_url": endpoints.base_of("cn")}],
        "auth": "OAuth Bearer（accessToken 1 小时）+ refreshToken 续期",
        "quota_kind": "token",
        "quota_unit": "token",
        "note": ("对话面是 OpenAI 兼容协议（真流式）；每次请求必须带 "
                 "`pkg-types`，缺了上游回 500 而不是 4xx"),
        "activities": [
            {"code": code, "label": endpoints.ACTIVITY_LABELS.get(code, code),
             "tokens": endpoints.ACTIVITY_DEFAULT_TOKENS.get(code, 0)}
            for code in endpoints.ACTIVITY_CODES
        ],
        "daily_activity": endpoints.ACTIVITY_DAILY,
        "auth_mode": "local-session-only",
        "auth_explain": ("MobileClaw 的登录态在 "
                         "%APPDATA%/com.cmss.mobileclaw-desktop/config.json，"
                         "AES-256-GCM 加密（密钥由 systemFingerprint 派生）。"
                         "请在客户端登录后用「扫描本机」导入；网关续期成功后"
                         "会把新凭证写回该文件（先备份），两边不会互踢。"),
        "task_runners": ["mobileclaw_checkin",
                         "mobileclaw_claim_activities",
                         "mobileclaw_keepalive"],
    }


@router.get("/scan-local")
def scan_local(_: bool = Depends(require_admin)):
    return ma_scan.discover()


class ImportLocalIn(BaseModel):
    uids: list[str] | None = None


@router.post("/import-local")
def import_local(body: ImportLocalIn | None = None,
                 _: bool = Depends(require_admin),
                 db: Session = Depends(get_db)):
    from admin.platform.mobileclaw.platform_gateway import MobileclawAccountOps

    return MobileclawAccountOps("").import_local(
        db, uids=body.uids if body else None)


class ImportIn(BaseModel):
    credential: dict | None = None
    name: str = ""


@router.post("/import")
def import_account(body: ImportIn, _: bool = Depends(require_admin),
                   db: Session = Depends(get_db)):
    if not body.credential:
        raise HTTPException(400, detail="需要 credential")
    record = dict(body.credential)
    if body.name:
        record.setdefault("name", body.name)
    try:
        return acc.import_record(db, record)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


class ImportBatchIn(BaseModel):
    text: str = ""


@router.post("/import-batch")
def import_batch(body: ImportBatchIn, _: bool = Depends(require_admin),
                 db: Session = Depends(get_db)):
    return acc.import_batch(db, body.text)


@router.get("/accounts")
def list_accounts(realm: str = "", _: bool = Depends(require_admin),
                  db: Session = Depends(get_db), request: Request = None):
    from admin.platform.mobileclaw.platform_gateway import MobileclawAccountOps
    from admin.platform.shared import list_page_params

    params = list_page_params(request)
    return MobileclawAccountOps(_realm_or_400(realm)).list(
        db, page=params["page"] if params["paginated"] else None,
        page_size=params["page_size"], search=params["search"],
        status=params["status"], sort=params["sort"],
        min_credits=params["min_credits"], max_credits=params["max_credits"])


@router.post("/accounts/{acc_id}/refresh")
def refresh(acc_id: int, _: bool = Depends(require_admin),
            db: Session = Depends(get_db)):
    from admin.platform.mobileclaw.platform_gateway import MobileclawAccountOps

    try:
        return MobileclawAccountOps("").refresh(db, acc_id, force=True)
    except ValueError as exc:
        raise HTTPException(404 if "不存在" in str(exc) else 502,
                            detail=str(exc)) from exc


@router.post("/accounts/{acc_id}/test")
def test(acc_id: int, _: bool = Depends(require_admin),
         db: Session = Depends(get_db)):
    from admin.platform.mobileclaw.platform_gateway import MobileclawAccountOps

    try:
        return MobileclawAccountOps("").health(db, acc_id)
    except ValueError as exc:
        raise HTTPException(404, detail=str(exc)) from exc


@router.post("/accounts/{acc_id}/inject")
def inject(acc_id: int, _: bool = Depends(require_admin),
           db: Session = Depends(get_db)):
    """把网关手里的凭证写回客户端（续期后同步，避免两边互踢）。"""
    from admin.platform.mobileclaw.platform_gateway import MobileclawAccountOps

    try:
        return MobileclawAccountOps("").inject(db, acc_id)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc


@router.post("/accounts/{acc_id}/checkin")
def checkin_one(acc_id: int, _: bool = Depends(require_admin),
                db: Session = Depends(get_db)):
    """单号每日签到（= 领「每日打卡礼」）。"""
    account = _account_or_404(db, acc_id)
    try:
        return welfare.checkin_account(db, account)
    except client.UpstreamError as exc:
        raise HTTPException(502, detail=exc.message) from exc


class ClaimIn(BaseModel):
    codes: list[str] | None = None


@router.post("/accounts/{acc_id}/claim")
def claim_one(acc_id: int, body: ClaimIn | None = None,
              _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """单号领取活动（默认三档全领）。"""
    account = _account_or_404(db, acc_id)
    codes = tuple(body.codes) if body and body.codes else endpoints.ACTIVITY_CODES
    bad = [code for code in codes if code not in endpoints.ACTIVITY_CODES]
    if bad:
        raise HTTPException(400, detail="不认识的活动码：%s" % "、".join(bad))
    try:
        return welfare.claim_account(db, account, codes)
    except client.UpstreamError as exc:
        raise HTTPException(502, detail=exc.message) from exc


@router.get("/accounts/{acc_id}/activities")
def activities(acc_id: int, _: bool = Depends(require_admin),
               db: Session = Depends(get_db)):
    account = _account_or_404(db, acc_id)
    try:
        return welfare.activity_report(db, account)
    except client.UpstreamError as exc:
        raise HTTPException(502, detail=exc.message) from exc


@router.get("/accounts/{acc_id}/credits")
def credit_details(acc_id: int, status: str = "VALID", page: int = 1,
                   page_size: int = 50, _: bool = Depends(require_admin),
                   db: Session = Depends(get_db)):
    account = _account_or_404(db, acc_id)
    try:
        return welfare.credit_details(db, account, status=status,
                                      page=page, page_size=page_size)
    except client.UpstreamError as exc:
        raise HTTPException(502, detail=exc.message) from exc


@router.get("/export")
def export(request: Request, ids: str = "", mode: str = "plain", reveal: int = 0,
           _: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """导出。默认脱敏；`mode=backup` / `reveal=1` + 二次确认才给完整凭证。"""
    from admin import export_guard

    full = export_guard.guard_secret_export(
        request, "mobileclaw export", export_guard.wants_secrets(mode == "backup", reveal))
    parsed = [int(part) for part in ids.split(",") if part.strip().isdigit()]
    result = acc.export_accounts(db, parsed or None)
    return result if full else export_guard.sanitize(result)


@router.get("/models")
def models(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """用池里第一个可用账号拉一次真实模型目录（排障用）。"""
    account = acc.select(db, "cn")
    if account is None:
        return {"models": [], "note": "号池没有可用账号"}
    try:
        credential = acc.ensure_token(db, account)
        rows = client.fetch_model_list(acc.token_of(credential), realm="cn",
                                       account_id=int(account.id or 0))
    except client.UpstreamError as exc:
        raise HTTPException(502, detail=exc.message) from exc
    pkg = acc.pkg_of(credential)
    from admin.platform.mobileclaw.gateway import _catalog_entries

    return {"models": _catalog_entries(rows, pkg), "raw_count": len(rows),
            "pkg": pkg, "account": account.name}


@router.get("/usage")
def usage(realm: str = "", days: int = 30, _: bool = Depends(require_admin),
          db: Session = Depends(get_db)):
    from admin.platform.mobileclaw.platform_gateway import MobileclawAccountOps

    return MobileclawAccountOps(_realm_or_400(realm)).usage(db, days=days)


@router.post("/checkin")
def checkin(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """全池每日签到（= 领每日打卡礼）。"""
    return welfare.run_daily_checkin(db)


@router.post("/activity")
def activity(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    """全池领取三档活动奖励（幂等：已领的回「本期已领」）。"""
    return welfare.run_claim_activities(db)


@router.post("/keepalive")
def keepalive(_: bool = Depends(require_admin), db: Session = Depends(get_db)):
    from admin.platform.mobileclaw.platform_gateway import MobileclawAccountOps

    return MobileclawAccountOps("").keepalive(db)
