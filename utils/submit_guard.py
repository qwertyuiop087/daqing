"""同一个用户「正在提交洗数据」的互斥锁（机器人和网页共用）。

为什么需要：机器人和网页是两条完全独立的入口，各自都有防连点
（机器人靠 FSM 的 submitting_until、网页靠按钮 disable），但**两边撞在一起**
谁也拦不住：一个人网页点一下、机器人又发一次，就会同时扣两次钱、跑两批任务。

机器人是单进程单事件循环，所以进程内字典就够了，不需要分布式锁；
这里也不做跨进程共享，重启后锁自然清空（用户重提就是了）。
"""
from __future__ import annotations

import time

BUSY_SECONDS = 180.0          # 一次提交最多占这么久
_busy: dict[int, float] = {}  # user_id -> 开始时间


def remaining(user_id: int) -> float:
    """还要等多少秒（0 表示空闲）。"""
    started = _busy.get(int(user_id))
    if not started:
        return 0.0
    left = BUSY_SECONDS - (time.time() - started)
    if left <= 0:
        _busy.pop(int(user_id), None)
        return 0.0
    return max(0.0, left)


def try_begin(user_id: int) -> float:
    """尝试占锁。成功返回 0，失败返回还要等多少秒。"""
    left = remaining(user_id)
    if left > 0:
        return left
    _busy[int(user_id)] = time.time()
    return 0.0


def end(user_id: int) -> None:
    _busy.pop(int(user_id), None)


def busy_text(left: float, where: str = "") -> str:
    secs = int(round(left))
    tail = f"（{where}刚提交过）" if where else ""
    return (
        f"⚠️ 上一次洗数据还在处理中{tail}，请等它跑完再提交。\n"
        f"大约还要 {secs} 秒。"
    )
