"""QuWork Gateway 契约实现（账号池 / 任务 / 客户端探测 / 卡片）。

## 三个必须照做的点（漏了就过不了 verify_platform.py）

1. `platform_id` **类属性**必须声明 —— Protocol 的一部分，缺了
   `isinstance(gw, Gateway)` 判 False
2. 方法签名与 `admin/platform/gateway.py` 的 Protocol 一致
3. `install()` 幂等（重复调用要安静返回）

## 列表接口不许同步打上游

额度是**展示数据**。`list()` 只读 `credits_snapshot` 立刻返回，过期号交给
`shared.kick_background_refresh()` 在后台刷（单飞 + 限频 + 绝不冒泡）。
在请求线程里串行拉 50 个号的上游额度，实测把接口拖到 2.8 秒。
"""
from __future__ import annotations

import logging

from admin.platform.gateway import AccountOps, ClientProbe, Gateway
from admin.platform.quwork.core import client, endpoints
from admin.platform.quwork.services import accounts as qa
from admin.platform.quwork.services import checkin as qw_checkin
from admin.platform.quwork.services import inject as qw_inject
from admin.platform.quwork.services import scan as qw_scan

logger = logging.getLogger("admin.platform.quwork.platform_gateway")

#: 本平台声明的定时任务（任务名 → 执行函数，签名 `(db, schedule)`）
TASKS = {
    # 每日签到：走 /api/user/daily-reward/*，需要账号令牌的号才会真的领
    "quwork_checkin": qw_checkin.task_runner,
    # 保活：续账号令牌 + 刷一次额度（sk-… 本身不会过期，所以它兼任探针）
    "quwork_keepalive": None,
    # 刷新额度写回列（账号池显示真实美元余额）
    "quwork_refresh_quota": None,
}


def _task_keepalive(db, schedule=None) -> dict:
    refreshed = failed = 0
    problems: list[dict] = []
    for account in qa.accounts_for(db):
        if (getattr(account, "status", "") or "") != "active":
            continue
        data = qa.credentials_of(account)
        try:
            qa.ensure_token(db, account)
        except client.UpstreamError as exc:
            failed += 1
            problems.append({"account_id": account.id, "error": exc.message[:120]})
            continue
        if qa.access_token_of(data):
            token = qa.ensure_access_token(db, account, force=True)
            if not token:
                problems.append({"account_id": account.id,
                                 "error": "账号令牌续期失败"})
            else:
                refreshed += 1
        else:
            refreshed += 1
    return {"ok": failed == 0, "platform": endpoints.PLATFORM,
            "refreshed": refreshed, "failed": failed,
            "problems": problems[:20],
            "summary": "保活 %d 个号，失败 %d" % (refreshed + failed, failed)}


def _task_refresh_quota(db, schedule=None) -> dict:
    ok = failed = 0
    errors: list[dict] = []
    for account in qa.accounts_for(db):
        if (getattr(account, "status", "") or "") != "active":
            continue
        result = qa.sync_quota(db, account)
        if result.get("ok"):
            ok += 1
        else:
            failed += 1
            errors.append({"account_id": account.id,
                           "error": (result.get("error") or {}).get("message", "")[:120]})
    return {"ok": failed == 0, "platform": endpoints.PLATFORM,
            "refreshed": ok, "failed": failed, "errors": errors[:20],
            "summary": "刷新额度 %d 个号，失败 %d" % (ok + failed, failed)}


TASKS["quwork_keepalive"] = _task_keepalive
TASKS["quwork_refresh_quota"] = _task_refresh_quota


class QuworkAccountOps:
    """账号池 11 项操作（外加两条平台专有的签到入口）。"""

    def __init__(self, realm: str = ""):
        self.realm = realm

    # --- 读 ---------------------------------------------------------------
    def list(self, db):
        views = []
        stale = []
        for account in qa.accounts_for(db, self.realm):
            if not qa.quota_is_fresh(account):
                stale.append(int(account.id or 0))
            views.append(qa.public_view(account, quota=qa.snapshot_of(account)))
        if stale:
            from admin.platform import shared

            shared.kick_background_refresh(
                "quwork", stale,
                lambda session, account: qa.sync_quota(session, account),
                max_items=8, min_gap=10.0)
        return {"items": views, "summary": qa.summarize(views)}

    def scan(self):
        return qw_scan.discover()

    def credits(self, db):
        data = self.list(db)
        summary = data["summary"]
        return {"items": data["items"], "summary": {
            "total": summary["total"],
            "active": summary["active"],
            "points": summary["points"],
            "balance_remain": summary["balance_remain"],
            "balance_total": summary["balance_total"],
            "unit": "usd_cents",
            "remain_usd": round(summary["balance_remain"] / 100.0, 2),
            "total_usd": round(summary["balance_total"] / 100.0, 2),
            "checkin_ready": summary["checkin_ready"],
        }}

    def usage(self, db, **filters):
        days = int(filters.get("days") or 30)
        return {"platform": endpoints.PLATFORM, "days": days,
                "source": "gateway_ledger",
                "local": _local_ledger(db, self.realm, days),
                "note": "上游没有按 key 的用量明细接口，以下为本网关记录"}

    def health(self, db, account_id):
        """分段健康检查：key / 模型 / 账单 / 账号令牌。"""
        from admin.models import Account

        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == endpoints.PLATFORM).first()
        if account is None:
            raise ValueError("账号不存在")
        stages: dict = {}
        data = qa.credentials_of(account)
        token = qa.token_of(data)
        stages["credential"] = {"ok": bool(token),
                                "detail": "API Key %s" % qa.mask_key(token)
                                if token else "缺少 API Key"}
        if token:
            try:
                models = client.fetch_models(token, account_id=int(account.id or 0))
                stages["models"] = {"ok": bool(models),
                                    "detail": "%d 个模型" % len(models)}
            except client.UpstreamError as exc:
                stages["models"] = {"ok": False, "detail": exc.message[:100]}
            try:
                billing = client.fetch_billing(token,
                                               account_id=int(account.id or 0))
                stages["billing"] = {
                    "ok": True,
                    "detail": "剩 $%.2f / 共 $%.2f" % (
                        billing.get("remain_usd") or 0,
                        billing.get("total_usd") or 0)}
            except client.UpstreamError as exc:
                stages["billing"] = {"ok": False, "detail": exc.message[:100]}
        else:
            stages["models"] = {"ok": False, "detail": "跳过：没有可用 Key"}
            stages["billing"] = {"ok": False, "detail": "跳过：没有可用 Key"}

        if qa.access_token_of(data):
            try:
                access = qa.ensure_access_token(db, account)
                me = client.fetch_self(access, account_id=int(account.id or 0))
                stages["account"] = {"ok": True,
                                     "detail": "积分 %s" % (me.get("points") or 0)}
            except client.UpstreamError as exc:
                stages["account"] = {"ok": False, "detail": exc.message[:100]}
        else:
            stages["account"] = {"ok": True,
                                 "detail": "未绑定账号令牌（签到不可用，转发不受影响）"}
        return {"account_id": account.id, "account": account.name,
                "ok": all(bool(s.get("ok")) for s in stages.values()),
                "stages": stages}

    # --- 写 ---------------------------------------------------------------
    def import_local(self, db):
        return qa.import_local(db)

    def import_record(self, db, record):
        account, created = qa.import_record(db, record)
        return account, created

    def refresh(self, db, account_id, *, force=False):
        from admin.models import Account

        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == endpoints.PLATFORM).first()
        if account is None:
            raise ValueError("账号不存在")
        result = qa.sync_quota(db, account)
        if force:
            result["checked"] = True
        return result

    def keepalive(self, db):
        return _task_keepalive(db)

    def checkin(self, db):
        """全池签到（平台卡片 / 定时任务入口）。"""
        return qw_checkin.run_daily_checkin(db, None, self.realm)

    def inject(self, db, account_id):
        from admin.models import Account

        account = db.query(Account).filter(
            Account.id == int(account_id),
            Account.platform == endpoints.PLATFORM).first()
        if account is None:
            raise ValueError("账号不存在")
        return qw_inject.inject_account(db, account)

    def export(self, db, ids=None):
        return qa.export_accounts(db, ids)

    # --- 平台专有（供 /api/accounts/{id}/task 通用分派）-------------------
    def checkin_account(self, db, account):
        return qw_checkin.checkin_account(db, account)

    def checkin_status(self, db, account):
        return qw_checkin.checkin_status(db, account)


class QuworkClientProbe:
    """客户端探测：安装目录 / 版本 / 是否运行。可改项为空（如实返回）。"""

    def __init__(self, realm: str = ""):
        self.realm = realm

    def dirs(self) -> list[str]:
        from admin.platform.quwork.core import paths

        out = list(paths.install_dirs())
        for raw in paths.data_dir_candidates(all_matches=True):
            if raw not in out:
                out.append(raw)
        return out

    def probe(self) -> dict:
        from admin.platform.probe import enrich
        from admin.platform.quwork.core import paths

        return enrich(qw_scan.discover(),
                      exe_candidates=paths.app_exe_candidates(),
                      data_dirs=paths.data_dir_candidates(),
                      product=paths.UA_PRODUCT)

    def schema(self) -> list[dict]:
        # QuWork 的客户端没有值得在网关侧改的开关（密钥走 inject，
        # 模型表走客户端自己的远程配置）。空列表 = 界面显示「没有可修改项」
        return []

    def read(self, key: str):
        return None

    def write(self, key: str, value) -> dict:
        return {"supported": False,
                "summary": "QuWork 客户端参数由客户端远程配置控制，网关侧不写入"}


class QuworkGateway:
    """网关主体。"""

    platform_id = endpoints.PLATFORM

    def __init__(self, realm: str = ""):
        self.realm = realm or ""

    # --- 转发 -------------------------------------------------------------
    def chat_completions(self, request, body):
        from admin.platform.quwork import gateway as impl

        return impl.chat_completions(request)

    def responses(self, request, body):
        from admin.platform.quwork import gateway as impl

        return impl.responses(request)

    def messages(self, request, body):
        from admin.platform.quwork import gateway as impl

        return impl.messages(request)

    def count_tokens(self, request, body):
        from admin.platform.quwork import gateway as impl

        return impl.count_tokens(request)

    def list_models(self, request):
        from admin.platform.quwork import gateway as impl

        return impl.list_models(request)

    def balance(self, request):
        from admin.platform.quwork import gateway as impl

        return impl.balance(request)

    # --- 管理 -------------------------------------------------------------
    def account_ops(self) -> AccountOps:
        return QuworkAccountOps(self.realm)

    def task_runners(self) -> dict:
        return dict(TASKS)

    def client_probe(self) -> ClientProbe:
        return QuworkClientProbe(self.realm)

    def overview_cards(self, db) -> list[dict]:
        """概览卡片：账号 / 美元余额 / 积分 / 签到就绪度。"""
        rows = qa.accounts_for(db, self.realm)
        views = [qa.public_view(row) for row in rows]
        total = len(views)
        active = sum(1 for v in views if v.get("status") == "active")
        remain = sum(int(v.get("balance_remain") or 0) for v in views) / 100.0
        limit = sum(int(v.get("balance_total") or 0) for v in views) / 100.0
        points = sum(int(v.get("points") or 0) for v in views)
        ready = sum(1 for v in views if v.get("checkin_ready"))
        return [
            {"key": "accounts", "label": "账号总数", "value": total,
             "sub": "启用 %d · 停用 %d" % (active, total - active),
             "icon": "fa-users", "tone": ""},
            {"key": "balance", "label": "剩余额度",
             "value": "$%.2f" % remain,
             "sub": "总额度 $%.2f" % limit,
             "icon": "fa-wallet", "tone": "brand" if remain > 0 else "warn"},
            {"key": "points", "label": "账号积分", "value": points,
             "sub": "来自 QuWork 账号（每日签到 +100）",
             "icon": "fa-coins", "tone": ""},
            {"key": "checkin", "label": "可签到账号", "value": ready,
             "sub": "共 %d 个号已绑定账号令牌" % total if total else "尚未导入账号",
             "icon": "fa-calendar-check",
             "tone": "warn" if total and ready < total else ""},
        ]


def _local_ledger(db, realm: str, days: int) -> dict:
    """本网关账本（查 usage_logs，不依赖路由函数签名）。"""
    from datetime import datetime, timedelta

    from sqlalchemy import func

    from admin.models import Account, UsageLog

    since = datetime.utcnow() - timedelta(days=max(1, int(days)))
    query = db.query(
        UsageLog.model.label("model"),
        func.count(UsageLog.id).label("requests"),
        func.coalesce(func.sum(UsageLog.total_tokens), 0).label("total"),
    ).filter(UsageLog.platform == endpoints.PLATFORM,
             UsageLog.created_at >= since)
    if realm:
        ids = [row[0] for row in db.query(Account.id).filter(
            Account.platform == endpoints.PLATFORM,
            Account.domain == realm).all()]
        if not ids:
            return {"days": days, "items": [], "totals": {}}
        query = query.filter(UsageLog.account_id.in_(ids))
    items = [{"model": r.model or "-", "requests": int(r.requests or 0),
              "total_tokens": int(r.total or 0)}
             for r in query.group_by(UsageLog.model).all()]
    return {"days": days, "items": items,
            "totals": {"requests": sum(i["requests"] for i in items),
                       "total_tokens": sum(i["total_tokens"] for i in items)}}


#: 无固定区域的实例（registry 按 `obj(realm)` 或 `obj()` 取用）
gateway = QuworkGateway("")
