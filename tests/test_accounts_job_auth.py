"""账号后台任务的进度端点必须要求管理员鉴权。

`/api/accounts/job/{job_id}` 返回 `jobrunner` 的快照（账号名、平台、导入结果
等）。同一文件里相邻的 `/export/download` 与 `/probe` 都带 `Depends(require_admin)`，
只有这个端点漏了 —— 未登录即可凭 job id 读到任务内容。

这里用一条结构断言锁住它：参数上必须挂着 `Depends`。
"""
from __future__ import annotations

import inspect

from fastapi.params import Depends

from admin.routers import accounts as accounts_router


def test_account_job_requires_admin_dependency():
    signature = inspect.signature(accounts_router.account_job)
    dependencies = [param.default for param in signature.parameters.values()
                    if isinstance(param.default, Depends)]
    assert dependencies, "account_job 缺少鉴权依赖：未登录也能读任务快照"


def test_neighbouring_job_related_endpoints_are_protected():
    """对照：同一文件里的导出下载端点带鉴权，说明这是遗漏而不是约定。"""
    signature = inspect.signature(accounts_router.export_download)
    assert any(isinstance(param.default, Depends)
               for param in signature.parameters.values())
