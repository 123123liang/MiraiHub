"""AStudio 计费端点（客户端 `turnBillingApi` 直连的两条）。

    POST /v1/billing/turns/complete   回合结算（客户端消息下那行「N 积分」）
    POST /v1/billing/usage/query      用量查询 / 预估（`{payload: ClientTurnUsageReport}`）
    GET  /api/astudio/usage           控制台「用量查询」：结算流水 + 合计

## 鉴权

客户端只带自己的 `Authorization: Bearer <modelBearerToken>` 与 `uid` 头，
不是本平台的 API Key —— 这里不做 Key 鉴权，只把 `uid` 当账号归属线索
（用于把回合对到 `usage_logs.account_id`）。控制台接口走 `require_admin`。

## 响应外壳（客户端 `Schema.decodeUnknownSync` 强校验，字段一个不能少）

    {"flag": true, "code": 0, "data": {...}, "traceId": "..."}

`data.billing_state`：`settled` | `no_charge` | `waiting_data`；
`deductions` 的 `amount` 之和必须等于 `charged_points`。
"""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from admin.db import get_db
from admin.platform.astudio.services import billing
from admin.security import require_admin

logger = logging.getLogger("admin.platform.astudio.billing_router")

router = APIRouter(tags=["astudio-billing"])

#: 客户端 `request()` 只认 {flag:true, code:0}，其余一律按错误处理。
_OK_CODE = 0


def _trace(request: Request) -> str:
    return str(request.headers.get("x-trace-id") or "").strip()


def _envelope(data: dict, request: Request) -> JSONResponse:
    body = {"flag": True, "code": _OK_CODE, "data": data}
    trace = _trace(request)
    if trace:
        body["traceId"] = trace
    return JSONResponse(body)


def _error(request: Request, code: str, message: str, status: int) -> JSONResponse:
    """错误外壳：客户端按 `code` 字符串 / HTTP 状态判定 retry 还是 review。"""
    body = {"flag": False, "code": code, "desc": message}
    trace = _trace(request)
    if trace:
        body["traceId"] = trace
    return JSONResponse(body, status_code=status)


async def _json_body(request: Request) -> dict:
    try:
        raw = await request.body()
        data = json.loads(raw or b"{}")
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


@router.post("/v1/billing/turns/complete")
async def complete(request: Request, db=Depends(get_db)):
    body = await _json_body(request)
    turn_id = str(body.get("billing_turn_id") or "").strip()
    state = str(body.get("state") or "").strip()
    uid = str(body.get("uid") or request.headers.get("uid") or "").strip()
    if not turn_id:
        return _error(request, "INVALID_REQUEST", "billing_turn_id 缺失", 400)
    if state not in ("success", "interrupt", "failed"):
        return _error(request, "INVALID_REQUEST", "state 只能是 success/interrupt/failed", 400)
    if len(turn_id) > 64:
        return _error(request, "INVALID_REQUEST", "billing_turn_id 过长", 400)
    try:
        data = billing.settle(db, uid=uid, billing_turn_id=turn_id,
                              state=state,
                              user_query=str(body.get("user_query") or ""))
    except Exception:  # noqa: BLE001 - 结算失败不能让客户端把回合卡住
        logger.exception("AStudio 回合结算失败 turn=%s", turn_id)
        return _error(request, "INTERNAL_ERROR", "回合结算失败", 500)
    return _envelope(data, request)


@router.post("/v1/billing/usage/query")
async def usage_query(request: Request, db=Depends(get_db)):
    body = await _json_body(request)
    report = body.get("payload") if isinstance(body.get("payload"), dict) else None
    turn_id = str(body.get("billing_turn_id") or "").strip()
    if report is None and not turn_id:
        return _error(request, "INVALID_REQUEST", "缺少 payload / billing_turn_id", 400)
    try:
        if report is not None:
            data = billing.preview(db, report)
        else:
            data = billing.query(db, turn_id)
            if data is None:
                # 还没结算：客户端按 retry 处理，稍后再查
                data = {"billing_turn_id": turn_id, "settlement_id": None,
                        "billing_state": "waiting_data", "rated_points": 0,
                        "charged_points": 0, "deductions": [],
                        "balance_before": None, "balance_after": None}
    except Exception:  # noqa: BLE001
        logger.exception("AStudio 用量查询失败 turn=%s", turn_id)
        return _error(request, "INTERNAL_ERROR", "用量查询失败", 500)
    return _envelope(data, request)


@router.get("/api/astudio/usage")
def usage_list(uid: str = "", days: int = 7, limit: int = 200,
               _: bool = Depends(require_admin), db=Depends(get_db)):
    """控制台用量查询：按回合列结算流水（积分 / token / 模型分布）。"""
    return billing.summary(db, uid=uid, days=days, limit=limit)
