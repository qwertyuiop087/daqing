"""撞库进度条 + 重复点击拦截的回归。

背景：撞库数据多时（上百万行）原来在事件循环里同步跑，整个机器人卡住、
没有反馈，用户就反复点。现在：丢线程池 + 进度条 + 同用户并发拦截。
"""
import asyncio
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "coll.db")
)

import handlers.wash as w  # noqa: E402


class TestProgressBar(unittest.TestCase):
    def test_bar_edges(self):
        self.assertEqual(w._progress_bar(0), "░" * 12)
        self.assertEqual(w._progress_bar(100), "█" * 12)
        self.assertEqual(w._progress_bar(50).count("█"), 6)

    def test_bar_clamps(self):
        self.assertEqual(w._progress_bar(-10), "░" * 12)
        self.assertEqual(w._progress_bar(999), "█" * 12)

    def test_text_has_bar_percent_and_warning(self):
        prog = {"start": time.time() - 12, "stage": "查询本地号码库", "done": 500, "total": 1000}
        text = w._collision_progress_text(prog)
        self.assertIn("50%", text)
        self.assertIn("查询本地号码库", text)
        self.assertIn("500", text)
        self.assertIn("请不要重复点击", text)

    def test_text_without_total(self):
        prog = {"start": time.time(), "stage": "准备中", "done": 0, "total": 0}
        text = w._collision_progress_text(prog)
        self.assertIn("准备中", text)
        self.assertNotIn("已处理", text)


class _Cq:
    def __init__(self, user_id):
        self.from_user = type("U", (), {"id": user_id})()
        self.answers = []
        self.message = None

    async def answer(self, text=None, **kw):
        self.answers.append(text)


class TestBusyGuard(unittest.TestCase):
    def setUp(self):
        w._COLLISION_BUSY.clear()

    def test_second_click_is_rejected(self):
        uid = 424242
        w._COLLISION_BUSY[uid] = {"done": 300, "total": 1000, "stage": "查库"}

        async def flow():
            cq = _Cq(uid)
            # files 为空也无所谓：并发保护在函数最前面就返回了
            await w._run_collision(cq, state=None, bot=None, files=[])
            return cq

        cq = asyncio.run(flow())
        self.assertTrue(cq.answers, "必须有回应，不能静默")
        self.assertIn("正在撞库中", cq.answers[0])
        self.assertIn("30%", cq.answers[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
