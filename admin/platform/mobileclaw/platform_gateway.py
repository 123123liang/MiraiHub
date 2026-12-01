"""MobileClaw Gateway 契约实现（账号池 / 任务 / 探测 / 概览卡片）。

## 这个平台的特殊性

* **凭证能真续期**：refreshToken + deviceId 就能一直换 accessToken，
  所以「保活」不是空话 —— 它能把 1 小时的 accessToken 一直续下去，
  并把新凭证**写回客户端**（两边不会互踢）。
* **额度是 token 池**，由三档活动发放（注册礼 / 每月登录礼 / 每日打卡礼），
  所以概览卡片把「剩余 token」和「今天有没有签到」放一起更有用。
* **有三档可领取的活动**，其中 `1003` 每日打卡礼就是「每日签到」；
  另外两档是「一次性 / 每月」，不该每天去撞。
"""
from __future__ import annotations

import json
import logging

from admin.platform.gateway import AccountOps, ClientProbe, Gateway
from admin.platform.mobileclaw.core import client, endpoints
from admin.platform.mobileclaw.services import accounts as acc
from admin.platform.mobileclaw.services import scan as ma_scan
from admin.platform.mobileclaw.services import welfare

logger = logging.getLogger("admin.platform.mobileclaw.platform_gateway")

#: 一次后台刷新同步几个号（见 shared.kick_background_refresh）
_QUOTA_SYNC = 8
#: 后台刷新的最小间隔（秒）：翻页很频繁，不能每页都排一批上游请求
_QUOTA_GAP = 10.0


def _kick_quota_refresh(account_ids: list[int]) -> bool:
    from admin.platform import shared

    return shared.kick_background_refresh(
        endpoints.PLATFORM, account_ids,
        lambda session, account: acc.sync_quota(session, account, with_models=False),
        max_items=_QUOTA_SYNC, min_gap=_QUOTA_GAP)


class MobileclawAccountOps:
    """账号池 11 项操作。"""

    def __init__(self, realm: str = ""):
        self.realm = realm

    # ---- 列表 ----
    def list(self, db, *, page: int | None = None, page_size: int = 50,
             search: str = "", status: str = "", sort: str = "id_desc",
             min_credits=None, max_credits=None):
        """账号列表。

        **只读 DB 快照，绝不在请求线程里打上游**：过期的额度快照交给
        后台线程刷（单飞 + 限频 + 限量）。在请求线程里同步拉上游会让
        列表接口从 40ms 涨到秒级（这个坑已在 codearts/loomy 各踩一次）。
        """
        from sqlalchemy import func as _func

        from admin.models import Account
        from admin.platform.shared import (account_order, apply_account_filters,
                                           summarize_accounts_sql)

        query = db.query(Account).filter(Account.platform == endpoints.PLATFORM)
        if self.realm:
            query = query.filter(Account.domain == self.realm)
        query = apply_account_filters(
            query, Account, search=search, status=status,
            min_credits=min_credits, max_credits=max_credits)
        query = account_order(query, Account, sort)

        if page is None:
            views = self._views_of(query.all())
            return {"items": views, "summary": acc.summarize(views)}

        total = int(query.with_entities(_func.count(Account.id)).scalar() or 0)
        rows = (query.offset((max(1, page) - 1) * page_size)
                .limit(page_size).all())
        views = self._views_of(rows)

        agg = db.query(Account).filter(Account.platform == endpoints.PLATFORM)
        if self.realm:
            agg = agg.filter(Account.domain == self.realm)
        agg = apply_account_filters(
            agg, Account, search=search, status="",
            min_credits=min_credits, max_credits=max_credits)
        return {"items": views, "summary": summarize_accounts_sql(agg, Account),
                "paginated": True, "total": total,
                "page": max(1, page), "page_size": page_size}

    def _views_of(self, accounts) -> list[dict]:
        views: list[dict] = []
        stale: list[int] = []
        for account in accounts:
            if not acc.quota_is_fresh(account):
                stale.append(int(account.id or 0))
            views.append(acc.public_view(account, quota=None))
        try:
            _kick_quota_refresh(stale)
        except Exception:  # noqa: BLE001 - 后台调度失败不影响列表
            logger.debug("后台额度刷新调度失败", exc_info=True)
        return views

    # ---- 扫描 / 导入 ----
    def scan(self):
        return ma_scan.discover()

    def import_local(self, db, uids: list[str] | None = None):
        """本机导入。`uids` 传了就校验一下，避免导错号。"""
        result = acc.import_local(db)
        if uids and result.get("account"):
            got = str(result["account"].get("uid") or "")
            if got and got not in {str(item) for item in uids}:
                return {"ok": False, "imported": 0,
                        "error": "本机登录态与所选账号不一致，请重新扫描"}
        return result

    def import_record(self, db, record):
        return acc.import_record(db, record)

    def import_batch(self, db, text: str, *, probe: bool = True, on_progress=None):
        return acc.import_batch(db, text, probe=probe, on_progress=on_progress)

    # ---- 刷新 / 保活 ----
    def refresh(self, db, account_id, *, force: bool = False):
        from admin.models import Account

        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == endpoints.PLATFORM).first()
        if account is None:
            raise ValueError("账号不存在")
        if force:
            try:
                acc.ensure_token(db, account, force=True)
            except client.UpstreamError as exc:
                if exc.kind == "auth":
                    raise ValueError(exc.message) from exc
                # 网络抖动不算刷新失败：下面还会再试一次额度
                logger.warning("强制续期失败（继续尝试拉额度）：%s", exc.message)
        result = acc.sync_quota(db, account, with_models=True)
        if not result.get("ok"):
            error = result.get("error") or {}
            raise ValueError(error.get("message") or "刷新失败")
        return {**result, "account_id": account.id, "account": account.name}

    def keepalive(self, db):
        """保活：续期 accessToken + 刷额度。

        accessToken 只有 1 小时，但**有 refreshToken 就能一直续**；
        续期成功后会把新凭证写回客户端（`ensure_token` 内），
        所以「网关长期在线」不会把客户端挤掉线。
        """
        ok = refreshed = 0
        failed: list[dict] = []
        for account in acc.accounts_for(db, self.realm):
            try:
                acc.ensure_token(db, account)
                result = acc.sync_quota(db, account)
                if result.get("ok"):
                    ok += 1
                    refreshed += 1
                else:
                    error = result.get("error") or {}
                    failed.append({"account_id": account.id,
                                   "account": account.name,
                                   "error": str(error.get("message") or "")[:120]})
            except client.UpstreamError as exc:
                failed.append({"account_id": account.id, "account": account.name,
                               "error": exc.message[:120]})
            except Exception as exc:  # noqa: BLE001 - 单号失败不影响整批
                failed.append({"account_id": account.id, "account": account.name,
                               "error": str(exc)[:120]})
        return {"ok": not failed, "probed": ok, "refreshed": refreshed,
                "failed": failed,
                "note": "MobileClaw 支持 refreshToken 续期并写回客户端；"
                        "续期失败的号需重新登录客户端"}

    # ---- 签到 / 活动 ----
    def checkin(self, db):
        """每日签到 = 领「每日打卡礼（1003）」。"""
        return welfare.run_daily_checkin(db)

    def activity(self, db):
        """三档活动奖励全领（注册礼 / 每月登录礼 / 每日打卡礼）。"""
        return welfare.run_claim_activities(db)

    def checkin_account(self, db, account):
        return welfare.checkin_account(db, account)

    def claim_account(self, db, account, codes=None):
        return welfare.claim_account(db, account, codes or endpoints.ACTIVITY_CODES)

    # ---- 额度 / 用量 ----
    def credits(self, db):
        items = []
        for account in acc.accounts_for(db, self.realm):
            snapshot = acc.snapshot_of(account)
            items.append({
                "id": account.id,
                "name": account.name,
                "available": int(account.balance_remain or 0),
                "total": int(account.balance_total or 0),
                "used": int(snapshot.get("used") or 0),
                "expire_time": str(snapshot.get("expire_time") or ""),
                "unit": "token",
            })
        return {"items": items, "unit": "token",
                "summary": {"available": sum(i["available"] for i in items),
                            "accounts": len(items)},
                "note": "可用 token = credits/v2/exp-credit 的 remainTokens"
                        "（totalTokens 是已用量，不是总额）"}

    def usage(self, db, **filters):
        days = int(filters.get("days") or 30)
        return {"realm": self.realm, "days": days, "source": "both",
                "local": _local_ledger(db, self.realm, days),
                "note": "上游不提供调用明细接口；本地账本来自本网关的 usage_logs"}

    def health(self, db, account_id):
        from admin.models import Account

        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == endpoints.PLATFORM).first()
        if account is None:
            raise ValueError("账号不存在")
        data = acc.credentials_of(account)
        stages: dict[str, dict] = {}
        expires = acc.expires_at_of(data)
        stages["token"] = {
            "ok": bool(acc.token_of(data)) and (
                not expires or expires > __import__("time").time()),
            "detail": "有效" if acc.token_of(data) else "缺少 token（仅有 refreshToken）",
        }
        try:
            token = acc.token_of(acc.ensure_token(db, account))
            stages["token"] = {"ok": True,
                               "detail": "已续期，有效期至 %s" % _expire_text(expires)}
        except client.UpstreamError as exc:
            stages["token"] = {"ok": False, "detail": exc.message[:120]}
            token = ""
        if not token:
            return {"account_id": account.id, "account": account.name,
                    "ok": False, "stages": stages}
        try:
            rows = client.fetch_model_list(token, realm=acc.realm_of(account),
                                           account_id=int(account.id or 0))
            callable_n = len([row for row in rows
                              if str(row.get("modelName") or "")
                              in endpoints.FREE_MODELS])
            stages["models"] = {"ok": bool(rows),
                                "detail": "%d 个模型（当前档位可调 %d 个）"
                                          % (len(rows), callable_n)}
        except client.UpstreamError as exc:
            stages["models"] = {"ok": False, "detail": exc.message[:120]}
        try:
            quota = client.fetch_credits(token, realm=acc.realm_of(account),
                                         account_id=int(account.id or 0))
            stages["quota"] = {"ok": True,
                               "detail": "剩余 %s token" % "{:,}".format(
                                   int(quota.get("remain") or 0))}
        except client.UpstreamError as exc:
            stages["quota"] = {"ok": False, "detail": exc.message[:120]}
        try:
            result = client.chat_completions(
                token, {"model": "glm-5.3",
                        "messages": [{"role": "user", "content": "ping"}],
                        "max_tokens": 4},
                pkg=acc.pkg_of(data), realm=acc.realm_of(account),
                account_id=int(account.id or 0))
            stages["chat"] = {"ok": bool(result.get("choices")),
                              "detail": "上游回包 %s" % str(
                                  result.get("model") or "-")}
        except client.UpstreamError as exc:
            stages["chat"] = {"ok": False, "detail": exc.message[:120]}
        try:
            status = client.welfare_status(
                token, endpoints.ACTIVITY_CODES, realm=acc.realm_of(account),
                account_id=int(account.id or 0))
            claimed = {str(row.get("activityCode") or "")
                       for row in status
                       if str(row.get("claimStatus") or "").upper() == "CLAIMED"}
            pending = [code for code in endpoints.ACTIVITY_CODES
                       if code not in claimed]
            stages["activities"] = {
                "ok": True,
                "detail": ("三档全领" if not pending
                           else "待领 %s" % "、".join(
                               endpoints.ACTIVITY_LABELS.get(code, code)
                               for code in pending))}
        except client.UpstreamError as exc:
            stages["activities"] = {"ok": False, "detail": exc.message[:120]}
        return {"account_id": account.id, "account": account.name,
                "ok": all(stage["ok"] for stage in stages.values()),
                "stages": stages}

    def inject(self, db, account_id):
        """把当前凭证写回客户端（备份后覆盖 token / refreshToken）。"""
        from admin.models import Account

        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == endpoints.PLATFORM).first()
        if account is None:
            raise ValueError("账号不存在")
        if not acc.refresh_of(acc.credentials_of(account)):
            raise ValueError("该账号没有 refreshToken，写回客户端会让它立刻掉线，已拒绝")
        data = acc.ensure_token(db, account, force=True, sync_client=False)
        return acc.write_back_client(data, account_id=int(account.id or 0))

    def export(self, db, ids=None):
        return acc.export_accounts(db, ids)


class MobileclawClientProbe:
    """本机探测：安装目录、版本、数据目录。只读（可改项为空）。"""

    def __init__(self, realm: str = ""):
        self.realm = realm

    def dirs(self) -> list[str]:
        return ma_scan.installed_dirs()

    def probe(self) -> dict:
        from admin.platform import probe as probe_mod
        from admin.platform.mobileclaw.core import paths

        result = ma_scan.discover()
        return probe_mod.enrich(result,
                                exe_candidates=paths.app_exe_candidates(),
                                data_dirs=paths.data_dir_candidates(all_matches=True),
                                product=paths.UA_PRODUCT)

    def schema(self) -> list[dict]:
        # 客户端没有值得从网关改的参数：改它的 config.json 只会破坏登录态
        return []

    def read(self, key: str):
        return None

    def write(self, key: str, value) -> dict:
        return {"supported": False, "summary": "MobileClaw 客户端参数只读"}


class MobileclawGateway:
    """网关主体。"""

    #: ★ Protocol 要求
    platform_id = endpoints.PLATFORM

    def __init__(self, realm: str = ""):
        self.realm = realm or "cn"

    # ---- 转发（实现在 gateway.py）----
    def chat_completions(self, request, body):
        from admin.platform.mobileclaw import gateway as impl

        return impl.chat_completions(request)

    def responses(self, request, body):
        from admin.platform.mobileclaw import gateway as impl

        return impl.responses(request)

    def messages(self, request, body):
        from admin.platform.mobileclaw import gateway as impl

        return impl.messages(request)

    def count_tokens(self, request, body):
        from admin.platform.mobileclaw import gateway as impl

        return impl.count_tokens(request)

    def list_models(self, request):
        from admin.platform.mobileclaw import gateway as impl

        return impl.list_models(request)

    def balance(self, request):
        from admin.platform.mobileclaw import gateway as impl

        return impl.balance(request)

    # ---- 契约 ----
    def account_ops(self) -> AccountOps:
        return MobileclawAccountOps(self.realm)

    def credential_expiry(self, auth_json) -> dict:
        """accessToken 1 小时到期，但 refreshToken 能一直续。"""
        from admin.platform import shared

        data = shared.parse_auth_json(auth_json)
        if not data:
            return shared.credential_window()
        expires = shared.seconds_from(acc.expires_at_of(data))
        has_refresh = bool(acc.refresh_of(data))
        return shared.credential_window(expires_at=expires,
                                        has_refresh=has_refresh)

    def renewal_guard_days(self) -> int:
        return 3

    def task_runners(self) -> dict:
        from admin.platform.mobileclaw import _task_runners as declared

        runners = dict(declared())
        ops = self.account_ops()
        runners.setdefault("mobileclaw_checkin", ops.checkin)
        runners.setdefault("mobileclaw_claim_activities", ops.activity)
        runners.setdefault("mobileclaw_keepalive", ops.keepalive)
        return {name: fn for name, fn in runners.items() if callable(fn)}

    def client_probe(self) -> ClientProbe:
        return MobileclawClientProbe(self.realm)

    def overview_cards(self, db) -> list[dict]:
        rows = acc.accounts_for(db, self.realm)
        total = len(rows)
        active = sum(1 for row in rows if (row.status or "") == "active")
        remain = sum(int(row.balance_remain or 0) for row in rows)
        full = sum(int(row.balance_total or 0) for row in rows)
        pending = 0
        signed = 0
        for row in rows:
            snapshot = acc.snapshot_of(row)
            pending += int(snapshot.get("pending_activities") or 0)
            if snapshot.get("daily_claimed"):
                signed += 1
        cards = [
            {"key": "accounts", "label": "账号总数", "value": total,
             "sub": "启用 %d · 已禁用 %d" % (active, total - active),
             "icon": "fa-users", "tone": ""},
            {"key": "credits", "label": "剩余 token",
             "value": "{:,}".format(remain),
             "sub": "累计发放 {:,}".format(full),
             "icon": "fa-wallet", "tone": "brand"},
            {"key": "checkin", "label": "今日签到",
             "value": "%d / %d" % (signed, total) if total else "—",
             "sub": "每日打卡礼 1,000,000 token",
             "icon": "fa-calendar-check",
             "tone": "warn" if total and signed < total else ""},
            {"key": "mode", "label": "接入方式",
             "value": "Bearer + pkg-types",
             "sub": "移动云呼和浩特 · OpenAI 兼容 · 真流式",
             "icon": "fa-key", "tone": ""},
        ]
        if pending:
            cards.insert(2, {"key": "activities", "label": "待领活动",
                             "value": pending,
                             "sub": "注册礼 / 每月登录礼 / 每日打卡礼",
                             "icon": "fa-gift", "tone": "warn"})
        return cards


def _expire_text(expires: int) -> str:
    if not expires:
        return "未知"
    from datetime import datetime

    try:
        return datetime.fromtimestamp(expires).strftime("%m-%d %H:%M")
    except (ValueError, OSError):
        return "未知"


def _local_ledger(db, realm: str, days: int) -> dict:
    """本网关账本（直接查 usage_logs）。"""
    from datetime import datetime, timedelta

    from sqlalchemy import func

    from admin.models import Account, UsageLog

    since = datetime.utcnow() - timedelta(days=max(1, int(days)))
    query = db.query(
        UsageLog.model.label("model"),
        func.count(UsageLog.id).label("requests"),
        func.coalesce(func.sum(UsageLog.total_tokens), 0).label("total"),
    ).filter(UsageLog.platform == endpoints.PLATFORM, UsageLog.created_at >= since)
    if realm:
        ids = [row[0] for row in db.query(Account.id).filter(
            Account.platform == endpoints.PLATFORM, Account.domain == realm).all()]
        if not ids:
            return {"days": days, "items": [], "totals": {}}
        query = query.filter(UsageLog.account_id.in_(ids))
    items = [{"model": row.model or "-", "requests": int(row.requests or 0),
              "total_tokens": int(row.total or 0)}
             for row in query.group_by(UsageLog.model).all()]
    items.sort(key=lambda item: item["total_tokens"], reverse=True)
    return {"days": days, "items": items,
            "totals": {"requests": sum(item["requests"] for item in items),
                       "total_tokens": sum(item["total_tokens"] for item in items)}}


#: 无固定区域的实例（供 registry 直接取）
gateway = MobileclawGateway("")
