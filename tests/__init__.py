"""测试包的公共守卫。

`tests/test_local_shell_cookie_ttl.py` 与 `tests/test_multiplatform_triage.py`
开头都写着：:

    from tests import assert_test_database

它们会在 `setUp()` 里 `Base.metadata.drop_all(engine)` / 清表数据，
所以必须先确认 `admin.db.engine` 指向的是**测试库**。

本文件此前只存在于开发机本地：`.gitignore` 的 `tests/*` 会把所有未显式
白名单的文件挡在版本库外，包初始化文件也被一起漏掉。干净检出后这两条用例
在收集阶段直接失败：:

    ImportError: cannot import name 'assert_test_database'
                 from 'tests' (unknown location)

补齐方式：本文件入库，并在 `.gitignore` 的 `tests/*` 之后加一行
`!tests/__init__.py`。
"""
from __future__ import annotations

#: URL 里出现这些片段才认为「可以安全清库」。
_TEST_DB_MARKERS = ("test", "temp", "tmp", "memory", "pytest")


def assert_test_database(engine) -> None:
    """确认 ``engine`` 指向测试库，否则抛 ``AssertionError``。

    只看 URL 字符串，**不连接数据库** —— 守卫本身不该有副作用。
    接受 SQLAlchemy 的 ``Engine``，也接受任何带 ``url`` 属性的替身对象。

    默认配置会被拒绝，这是刻意的：`ADMIN_DATABASE_URL` 缺省指向
    ``workbuddy_admin``，而那两条用例会 `drop_all` / 清表，跑在部署库上
    等于清库。要跑它们，请先把 ``ADMIN_DATABASE_URL`` 指向名字里带
    test / tmp 的库（或 ``sqlite:///:memory:``）。
    """
    url = str(getattr(engine, "url", "") or "").lower()
    if not url:
        raise AssertionError("无法确认测试数据库：engine 没有 url 属性")
    if not any(marker in url for marker in _TEST_DB_MARKERS):
        raise AssertionError(
            "拒绝在非测试数据库上运行会 drop_all 的用例：%s\n"
            "请把 ADMIN_DATABASE_URL 指向名字里带 test / tmp 的库再跑。" % (url,)
        )
