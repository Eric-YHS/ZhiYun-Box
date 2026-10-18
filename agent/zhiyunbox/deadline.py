"""剩余预算约束下的外部调用。

执行链上的每一次外部 I/O（模型规划、资料取数、单份文档读取）都必须
真正受剩余预算约束，而不是调用返回后再记账：

1. 调用前查剩余预算：剩余不足就不发起调用，不先把调用发出去再事后解释；
2. 实际 I/O 拿剩余截止时间：接受 timeout 参数的客户端（httpx 等）直接把
   剩余秒数传进去，真实请求可以自行中断；
3. 只等到截止时间：调用放进守护工作线程，主线程只等到截止时间。超时未返回
   的结果直接丢弃——调用方根本拿不到它，因而不具任何写入权，也不可能
   在晚回时被当成本轮结论。

"已超时"与"调用失败"都不是"没有新材料"：调用方必须把这两种情况显式
记成未完成/失败，不能显示成 no_material 或 committed。
"""
from __future__ import annotations

import inspect
import math
import threading
import time
from typing import Any, Callable


class DeadlineExceeded(Exception):
    """调用未在剩余预算内完成：结果作废，不得当作成功，也不得晚回后使用。"""


# 调用已超时不意味着底层 I/O 已退出。为不接受 timeout 的实现保留进程级
# 安全上限；占位只由工作线程退出时释放，重试不能绕过仍在运行的慢调用。
_IO_CAPACITY = threading.BoundedSemaphore(16)


def accepts_timeout(fn: Callable[..., Any]) -> bool:
    """fn 是否显式接受 timeout 关键字。

    只有显式命名参数才传入截止时间；只带 **kwargs 的替身不传（线程等待
    兜底约束），避免把意外关键字塞给不理解它的实现。
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.name == "timeout" and p.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY):
            return True
    return False


def call_within_budget(fn: Callable[..., Any], *args: Any,
                       timeout: float, **kwargs: Any) -> Any:
    """在 timeout 秒内调用 fn 并取回结果；超时则放弃，结果不具写入权。

    - fn 显式接受 timeout 时，把剩余截止时间直接传给它；
    - 不论是否原生支持，调用都跑在守护工作线程里，主线程只等到截止时间；
    - 超时未返回：raise DeadlineExceeded，晚回的结果被丢弃；
    - 调用方异常：原样转交主线程，由既有失败路径记账。
    """
    if timeout <= 0:
        raise DeadlineExceeded("剩余预算不足，未发起调用")
    started = time.monotonic()
    deadline = started + timeout
    has_timeout = accepts_timeout(fn)
    if time.monotonic() >= deadline:
        raise DeadlineExceeded("调用准备已耗尽预算，未发起调用")
    gate = _IO_CAPACITY
    if not gate.acquire(blocking=False):
        raise DeadlineExceeded("外部调用在途容量已满，未发起调用")
    box: dict[str, Any] = {}
    ownership = threading.Lock()
    running = cancelled = released = False

    def release_once() -> None:
        nonlocal released
        with ownership:
            if not released:
                released = True
                gate.release()

    def runner() -> None:
        nonlocal running
        try:
            with ownership:
                if cancelled:
                    return
                running = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DeadlineExceeded("工作线程开始时预算已耗尽，未发起调用")
            if has_timeout:
                kwargs.setdefault("timeout", remaining)
            box["value"] = fn(*args, **kwargs)
        except BaseException as exc:  # 原样转交主线程，不在线程里吞掉
            box["error"] = exc
        finally:
            box["completed_at"] = time.monotonic()
            release_once()

    worker = threading.Thread(target=runner, daemon=True, name="zhiyunbox-io")
    try:
        worker.start()
    except BaseException:
        # start() can be interrupted after the OS thread has begun. An active
        # runner keeps its slot; a runner not yet admitted must skip the IO.
        with ownership:
            cancelled = True
            release_here = not running
        if release_here:
            release_once()
        raise
    worker.join(max(0.0, timeout - (time.monotonic() - started)))
    if worker.is_alive() or box.get("completed_at", float("inf")) > started + timeout:
        raise DeadlineExceeded(f"调用未在 {timeout:.3f}s 预算内完成，结果作废")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def io_timeout(budget: Any, per_tool_seconds: float) -> float:
    """一次外部调用的截止时间 = min(单次时限, 剩余总时限)。

    budget 为 None 时只受单次时限约束（离线测试替身场景）。
    返回 <= 0 表示预算已经用尽，调用方不得发起调用。
    """
    remaining = float(per_tool_seconds)
    if not math.isfinite(remaining) or remaining <= 0:
        return 0.0
    getter = getattr(budget, "remaining", None)
    if callable(getter):
        remaining = min(remaining, max(0.0, float(getter())))
    return remaining
