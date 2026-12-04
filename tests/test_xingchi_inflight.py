"""在途计数必须抗并发：`hold` / `release` 是读-改-写。

不加锁时两个线程会读到同一个旧值、各自 +1 后写回，于是：
* 并发的 `hold` 少计 → 单号并发上限被突破；
* 并发的 `release` 少减 → 槽位泄漏，号被永久占住。

`sys.setswitchinterval(1e-6)` 让线程切换足够频繁，这个用例在无锁实现上
是可稳定复现的（未修复时 10/10 次残留非零计数）。
"""
from __future__ import annotations

import sys
import threading

from admin.platform.xingchi.services import accounts as xingchi_accounts


def _hammer(threads: int = 8, rounds: int = 8000) -> int:
    barrier = threading.Barrier(threads)

    def worker() -> None:
        barrier.wait()
        for _ in range(rounds):
            xingchi_accounts.hold(1)
            xingchi_accounts.release(1)

    workers = [threading.Thread(target=worker) for _ in range(threads)]
    for worker_thread in workers:
        worker_thread.start()
    for worker_thread in workers:
        worker_thread.join()
    return xingchi_accounts.inflight_of(1)


def test_concurrent_hold_release_returns_to_zero():
    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        residual = _hammer()
        assert residual == 0, f"槽位泄漏，残留 {residual} 个在途计数"
    finally:
        sys.setswitchinterval(previous)
        xingchi_accounts._INFLIGHT.clear()


def test_hold_then_release_tracks_exact_count():
    xingchi_accounts._INFLIGHT.clear()
    try:
        assert [xingchi_accounts.hold(7) for _ in range(3)] == [1, 2, 3]
        assert xingchi_accounts.inflight_of(7) == 3
        xingchi_accounts.release(7)
        xingchi_accounts.release(7)
        xingchi_accounts.release(7)
        assert xingchi_accounts.inflight_of(7) == 0
    finally:
        xingchi_accounts._INFLIGHT.clear()
