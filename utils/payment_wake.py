"""支付扫描的「叫醒信号」。

原来支付扫描是纯定时轮询：没有待支付订单时也每 3 秒（后来改成 20 秒）查一次库，
一天上万次空查询。现在改成事件驱动：

- 订单落库时调 `wake_payment_loop()`，扫描循环立刻醒过来处理；
- 没有待支付订单时，循环就睡在 Event 上，不再定时查询；
- 只保留一个很长的兜底超时（多实例部署 / 回调漏推时兜一下）。
"""
from __future__ import annotations

import asyncio

_wake: asyncio.Event | None = None


def _event() -> asyncio.Event:
    global _wake
    if _wake is None:
        _wake = asyncio.Event()
    return _wake


def wake_payment_loop() -> None:
    """有新的待支付订单：叫醒支付扫描（线程/协程里都能安全调用）。"""
    try:
        _event().set()
    except Exception:
        pass


async def wait_for_order(timeout: float) -> bool:
    """等一个叫醒信号；超时返回 False（调用方据此做兜底轮询）。"""
    ev = _event()
    try:
        await asyncio.wait_for(ev.wait(), timeout=timeout)
        return True
    except asyncio.TimeoutError:
        return False


def clear() -> None:
    """每轮开始前清信号，避免上一轮遗留的 set 让这一轮立刻醒来。"""
    try:
        _event().clear()
    except Exception:
        pass
