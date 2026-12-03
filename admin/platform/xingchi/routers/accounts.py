"""/api/xingchi/* —— 星驰平台的控制台接口。

    GET  /api/xingchi/status            平台 + 浏览器 + 并发配置状态
    GET  /api/xingchi/concurrency       读并发配置
    PUT  /api/xingchi/concurrency       改并发配置（改完立刻生效，不用重启）
    POST /api/xingchi/batch-register    批量注册（走通用 jobrunner，前端有进度条）
    POST /api/xingchi/checkin-all       全部签到领额度
    POST /api/xingchi/refresh-all       全部刷新（token + 余额）
    POST /api/xingchi/provision-all     全部补建 key
    POST /api/xingchi/reset-rounds      清零本轮轮次计数

## 为什么用 `jobrunner.RUNNER` 而不是自己开线程

控制台已经有 `/api/accounts/job/{id}` + `JobProgress` 进度条 + 详情抽屉这一整套。
复用它的好处是**前端一行新 UI 都不用写**：提交后拿到 `job_id`，调
`job.start(job_id)` 就有进度条、有逐条明细、有结束回调。

自己开线程就得再写一套进度展示，等于重复造轮子。

## 新建账号的固定动作

一个号建出来之后必须按顺序做完三件事，否则它在池子里是「有号但没用」：

    1. refresh  → 换 access_token（refresh_token 一次性轮换，顺便读回余额）
    2. checkin  → 领当天额度（300），以它返回的 new_balance 为准
    3. create_key → 建上游 `sk-` key，这才是打模型的凭据

顺序不能换：checkin 内部也会 refresh，建 key 必须用最后那次的 access_token。
"""
from __future__ import annotations

import json
import logging
import random
import threading
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from admin import jobrunner
from admin.db import SessionLocal
from admin.models import Account
from admin.platform.xingchi import platform_gateway as pg
from admin.platform.xingchi.services import accounts as xaccounts
from admin.platform.xingchi.services import browser as xbrowser
from admin.security import require_admin

logger = logging.getLogger("admin.platform.xingchi.routers")

router = APIRouter(prefix="/api/xingchi", tags=["xingchi"])

#: 同一时刻只允许一个批量建号任务（共享一个浏览器实例）
_REGISTER_LOCK = threading.Lock()


class BatchRegisterBody(BaseModel):
    count: int = Field(default=1, ge=1, le=50)
    email_digits: int = Field(default=10, ge=4, le=12)
    email_suffix: str = Field(default="@qq.com")
    password: str | None = None
    provision: bool = Field(default=True, description="建号后自动签到 + 建 key")


class ConcurrencyBody(BaseModel):
    account_inflight: int = Field(ge=1, le=50)
    apply_to_all: bool = Field(
        default=True,
        description="同时清掉所有单号覆盖，让全部账号（含以后新建的）都跟这个统一值",
    )


class AccountConcurrencyBody(BaseModel):
    account_inflight: int | None = Field(
        default=None, ge=1, le=50,
        description="单号覆盖值；null = 跟随统一设置",
    )


# ---------------------------------------------------------------------------
# 状态 / 配置
# ---------------------------------------------------------------------------
@router.get("/status")
def status(_=Depends(require_admin)):
    db = SessionLocal()
    try:
        accounts = xaccounts.list_accounts(db)
        return {
            "platform": xaccounts.PLATFORM,
            "round_limit": xaccounts.round_limit(),
            "account_inflight": xaccounts.configured_inflight(),
            "accounts": len(accounts),
            "usable": len(xaccounts.usable(db)),
            "sticky_sessions": xaccounts.sticky_count(),
            "browser": xbrowser.BrowserHost().status(),
        }
    finally:
        db.close()


@router.get("/concurrency")
def concurrency_get(_=Depends(require_admin)):
    import os

    db = SessionLocal()
    try:
        accounts = xaccounts.list_accounts(db)
        overrides = [
            {"id": a.id, "email": a.uid, "max_in_flight": a.max_in_flight}
            for a in accounts if a.max_in_flight is not None
        ]
        return {
            "account_inflight": xaccounts.configured_inflight(),
            "env_override": bool((os.environ.get(xaccounts.XINGCHI_ACCOUNT_INFLIGHT) or "").strip()),
            "accounts": len(accounts),
            "overrides": overrides,
            "note": "统一值对所有账号生效（包括以后新注册的）；overrides 里的号用各自的值。",
        }
    finally:
        db.close()


@router.put("/concurrency")
def concurrency_put(body: ConcurrencyBody, _=Depends(require_admin)):
    """改**统一并发设置**。默认顺带清掉所有单号覆盖 —— 也就是「全部按这个值来」。"""
    value = xaccounts.set_configured_inflight(body.account_inflight)
    cleared = 0
    if body.apply_to_all:
        db = SessionLocal()
        try:
            cleared = xaccounts.clear_all_overrides(db)
        finally:
            db.close()
    return {"ok": True, "account_inflight": value, "cleared_overrides": cleared}


@router.put("/accounts/{account_id}/concurrency")
def account_concurrency_put(account_id: int, body: AccountConcurrencyBody,
                            _=Depends(require_admin)):
    """单号覆盖（传 null 恢复跟随统一设置）。"""
    db = SessionLocal()
    try:
        acc = db.get(Account, account_id)
        if not acc or acc.platform != xaccounts.PLATFORM:
            raise HTTPException(404, "账号不存在")
        xaccounts.set_account_inflight(db, acc, body.account_inflight)
        return {
            "ok": True,
            "id": acc.id,
            "email": acc.uid,
            "max_in_flight": acc.max_in_flight,
            "effective": xaccounts.effective_inflight(acc),
        }
    finally:
        db.close()


@router.get("/jobs/running")
def jobs_running(_=Depends(require_admin)):
    """当前还在跑的星驰任务 —— 页面刷新后靠它把进度条接回来。"""
    out = []
    try:
        for job in list(jobrunner.RUNNER._jobs.values()):  # noqa: SLF001 - 只读枚举，无需改核心
            if getattr(job, "status", "") != "running":
                continue
            if not str(getattr(job, "key", "")).startswith("xingchi-"):
                continue
            out.append({
                "job_id": job.id,
                "key": job.key,
                "title": job.title,
                "done": job.done,
                "total": job.total,
                "phase": job.phase,
            })
    except Exception:  # noqa: BLE001
        pass
    out.sort(key=lambda j: j.get("done", 0))
    return {"jobs": out}


@router.post("/browser/start")
def browser_start(_=Depends(require_admin)):
    """预热浏览器（第一次批量建号前点一下，省掉首号 30 秒冷启动）。"""
    try:
        return {"ok": True, **xbrowser.BrowserHost().ensure()}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"浏览器启动失败：{exc}") from exc


# ---------------------------------------------------------------------------
# 批量注册
# ---------------------------------------------------------------------------
def _provision_account(db, acc: Account, item: dict) -> None:
    """新号的三件套：refresh → checkin → create_key（走 provision_fast，少一次往返）。"""
    packed = pg.provision_fast(acc)
    patch = packed["patch"]
    result = packed["result"]

    info = json.loads(acc.auth_json or "{}")
    info.update({k: v for k, v in patch.items() if v is not None})
    info["token_updated_at"] = int(time.time() * 1000)
    acc.auth_json = json.dumps(info, ensure_ascii=False)
    if patch.get("balance") is not None:
        acc.balance_remain = int(round(float(patch["balance"])))
        acc.balance_total = acc.balance_remain
    db.add(acc)
    db.commit()

    item.update(result)
    item["balance"] = acc.balance_remain


def _register_worker(job: jobrunner.Job, body: BatchRegisterBody) -> dict:
    """jobrunner 的 worker：建 count 个号，逐个上报进度。

    浏览器侧全部走 `core/cdp.py`（标准库实现的 CDP 客户端），
    不依赖 playwright —— 一个标签页一个 `CDPPage`，用完就关。
    """
    if not _REGISTER_LOCK.acquire(blocking=False):
        raise RuntimeError("已有批量建号任务在跑，等它结束再试")
    page = None
    ok = failed = 0
    try:
        from admin.platform.xingchi.core.cdp import CDPPage

        host = xbrowser.BrowserHost()
        job.set_phase("启动浏览器")
        host.ensure()

        # 每个任务开**独立标签页**：不带上次残留的 cookie / localStorage，
        # 也不会撞上别的任务正在用的那个页面。
        page = CDPPage(host.port)
        for index in range(body.count):
            job.set_phase(f"注册第 {index + 1}/{body.count} 个")
            job.beat("正在过 Turnstile")
            item: dict = {}
            try:
                reg = xbrowser.register_one(page, password=body.password)
                item.update({"email": reg["email"], "state": "ok", "user_id": reg.get("user_id")})
                db = SessionLocal()
                try:
                    acc, _created = xaccounts.upsert(db, {
                        "email": reg["email"],
                        "password": reg["password"],
                        "refresh_token": reg["refresh_token"],
                        "access_token": reg["auth_token"],
                        "token_updated_at": int(time.time() * 1000),
                        "user_id": reg.get("user_id"),
                        "balance": reg.get("balance"),
                    })
                    if body.provision:
                        job.set_phase(f"{reg['email']} 签到 + 建 key")
                        _provision_account(db, acc, item)
                finally:
                    db.close()
                ok += 1
            except Exception as exc:  # noqa: BLE001
                msg = str(exc)[:200]
                state = "skipped" if ("已存在" in msg or "already" in msg.lower()) else "error"
                item.update({"state": state, "error": msg})
                if state != "skipped":
                    failed += 1
                logger.info("星驰建号单条结果：%s %s", state, msg)
            job.add_item(item)
    finally:
        try:
            if page is not None:
                page.close()
        except Exception:  # noqa: BLE001
            pass
        _REGISTER_LOCK.release()
    return {"ok": ok, "failed": failed, "total": body.count}


@router.post("/batch-register")
def batch_register(body: BatchRegisterBody, _=Depends(require_admin)):
    key = f"xingchi-register-{uuid.uuid4().hex[:8]}"

    def worker(job: jobrunner.Job) -> dict:
        return _register_worker(job, body)

    job = jobrunner.RUNNER.start(key, body.count, worker, title="批量注册账号（星驰公益站）")
    return {"ok": True, "job_id": job.id, "total": body.count}


# ---------------------------------------------------------------------------
# 批量动作（同样走 jobrunner，前端复用同一套进度条）
# ---------------------------------------------------------------------------
def _bulk_job(title: str, fn) -> dict:
    db = SessionLocal()
    try:
        ids = [a.id for a in xaccounts.list_accounts(db)]
    finally:
        db.close()
    key = f"xingchi-bulk-{uuid.uuid4().hex[:8]}"

    def worker(job: jobrunner.Job) -> dict:
        ok = failed = 0
        wdb = SessionLocal()
        try:
            for aid in ids:
                item = {"id": aid}
                try:
                    acc = wdb.get(Account, aid)
                    item["email"] = acc.uid if acc else ""
                    job.beat(item["email"])
                    fn(wdb, aid, item)
                    ok += 1
                except Exception as exc:  # noqa: BLE001
                    item.update({"state": "error", "error": str(exc)[:200]})
                    failed += 1
                job.add_item(item)
        finally:
            wdb.close()
        return {"ok": ok, "failed": failed, "total": len(ids)}

    job = jobrunner.RUNNER.start(key, len(ids), worker, title=title)
    return {"ok": True, "job_id": job.id, "total": len(ids)}


@router.post("/checkin-all")
def checkin_all(_=Depends(require_admin)):
    # 号间隔：定时任务那边已经限速（`_Ops.checkin`），但控制台这个按钮是直接
    # 连打整个号池，同样会撞站点出口 IP 频控（39 个号 → 尾部全是 refresh 429）。
    # 两条入口共用 `pg.checkin_with_retry` + 同一个 `XINGCHI_CHECKIN_GAP`。
    paced = {"first": True}

    def one(db, aid, item):
        if not paced["first"]:
            time.sleep(pg.checkin_gap() + random.random())
        paced["first"] = False
        acc = db.get(Account, aid)
        r = pg.checkin_with_retry(acc, db)
        if r.get("new_refresh"):
            info = json.loads(acc.auth_json or "{}")
            info["refresh_token"] = r["new_refresh"]
            info["token_updated_at"] = int(time.time() * 1000)
            acc.auth_json = json.dumps(info, ensure_ascii=False)
        if r.get("balance") is not None:
            acc.balance_remain = int(round(float(r["balance"])))
            acc.balance_total = acc.balance_remain
        db.add(acc)
        db.commit()
        item.update({"state": "ok" if r.get("ok") else "error",
                     "amount": r.get("amount"), "balance": acc.balance_remain,
                     "already": bool(r.get("already")), "error": r.get("error", "")})

    return _bulk_job("全部签到（星驰公益站）", one)


@router.post("/refresh-all")
def refresh_all(_=Depends(require_admin)):
    def one(db, aid, item):
        r = pg.XingchiGateway().account_ops().refresh(db, aid)
        item.update({"state": "ok", "balance": r.get("balance"),
                     "degraded": r.get("degraded", "")})

    return _bulk_job("刷新全部账号（星驰公益站）", one)


@router.post("/provision-all")
def provision_all(_=Depends(require_admin)):
    """给缺 key 的账号补建 key（并顺手签到）。"""

    def one(db, aid, item):
        acc = db.get(Account, aid)
        info = json.loads(acc.auth_json or "{}")
        if info.get("key"):
            item.update({"state": "skipped"})
            return
        _provision_account(db, acc, item)
        item["state"] = "ok"

    return _bulk_job("补建 API Key（星驰公益站）", one)


@router.post("/reset-rounds")
def reset_rounds(_=Depends(require_admin)):
    db = SessionLocal()
    try:
        n = xaccounts.reset_all_rounds(db)
        return {"ok": True, "reset": n}
    finally:
        db.close()


@router.post("/diagnose-bans")
def diagnose_bans(_=Depends(require_admin)):
    """一键诊断：逐个号打 /auth/me，把站点回 `USER_INACTIVE` 的标成 disabled。

    refresh 失败只会给一个 401，和「token 被轮换掉」长得一样；只有 /auth/me 能
    区分出「账号被站点禁用」。标记后 `usable()` 会把它们排除在调度之外。
    """
    db = SessionLocal()
    try:
        ops = pg.XingchiGateway().account_ops()
        return {"ok": True, **ops.diagnose_bans(db)}
    finally:
        db.close()


@router.post("/purge-banned")
def purge_banned(_=Depends(require_admin)):
    """一键清理：删掉所有「站点明确回 USER_INACTIVE」的号（只认这个信号）。"""
    db = SessionLocal()
    try:
        ops = pg.XingchiGateway().account_ops()
        return {"ok": True, **ops.purge_banned(db)}
    finally:
        db.close()
