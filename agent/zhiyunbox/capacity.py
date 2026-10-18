"""取证线程的并发容量：按剩余名额原子预留，线程真正结束后才释放。

只判断"是否已经满了"再一次性开满一批，会在已有部分占用时突破上限
（上限 3、已占 1，又开 3 → 实际 4）。这里把"读占用 + 预留"放进同一
把锁：预留多少就只能启动多少；调用方在该批 future 全部完成（线程
退出）后释放预留，超时未退出的工作继续占位。
"""
from __future__ import annotations

import threading


class CapacityGate:
    """进程内共享的取证容量门（挂在 AppContext 上）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_use = 0

    def reserve(self, limit: int, wanted: int) -> int:
        """原子预留：返回实际获批的名额（0..min(wanted, 剩余名额)）。"""
        wanted = max(0, int(wanted))
        if wanted == 0:
            return 0
        with self._lock:
            free = max(0, int(limit) - self._in_use)
            granted = min(wanted, free)
            self._in_use += granted
            return granted

    def release(self, count: int) -> None:
        with self._lock:
            self._in_use = max(0, self._in_use - max(0, int(count)))

    @property
    def in_use(self) -> int:
        with self._lock:
            return self._in_use
