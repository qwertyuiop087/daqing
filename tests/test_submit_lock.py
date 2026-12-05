"""机器人和网页同时提交洗数据：不能扣两次钱、跑两批。

机器人单进程单事件循环，用进程内锁就够；这里验证锁本身、以及两条入口都接上了。
"""
import asyncio
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "lock.db")
)

from utils import submit_guard as guard  # noqa: E402

UID = 8253614014


class TestSubmitGuard(unittest.TestCase):
    def setUp(self):
        guard.end(UID)

    def tearDown(self):
        guard.end(UID)

    def test_second_begin_is_blocked(self):
        self.assertEqual(guard.try_begin(UID), 0.0)
        left = guard.try_begin(UID)
        self.assertGreater(left, 0, "第二次必须被挡住")
        self.assertLessEqual(left, guard.BUSY_SECONDS)

    def test_end_frees_it(self):
        guard.try_begin(UID)
        guard.end(UID)
        self.assertEqual(guard.try_begin(UID), 0.0)

    def test_expires_automatically(self):
        guard.try_begin(UID)
        guard._busy[UID] -= guard.BUSY_SECONDS + 1   # 假装过了很久
        self.assertEqual(guard.try_begin(UID), 0.0)

    def test_busy_text_mentions_seconds(self):
        guard.try_begin(UID)
        text = guard.busy_text(97, "网页那边")
        self.assertIn("97", text)
        self.assertIn("网页那边", text)

    def test_different_users_do_not_block_each_other(self):
        self.assertEqual(guard.try_begin(UID), 0.0)
        self.assertEqual(guard.try_begin(999), 0.0)
        guard.end(999)


class TestWiring(unittest.TestCase):
    """两只入口都要用同一把锁。"""

    def setUp(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        self.wash = open(os.path.join(root, "handlers", "wash.py"), encoding="utf-8").read()
        self.web = open(os.path.join(root, "webapp.py"), encoding="utf-8").read()

    def test_bot_uses_guard(self):
        self.assertIn("submit_guard as _guard", self.wash)
        self.assertIn("_guard.try_begin(cq.from_user.id)", self.wash)
        self.assertIn("_guard.end(cq.from_user.id)", self.wash)
        self.assertIn("async def _wash_submit_locked", self.wash)

    def test_portal_uses_guard(self):
        self.assertIn("submit_guard as _guard", self.web)
        self.assertIn("_guard.try_begin(int(uid))", self.web)
        self.assertIn("_guard.end(int(uid))", self.web)
        self.assertIn("async def _portal_wash_locked", self.web)
        self.assertIn("上一次提交还在处理中", self.web)


if __name__ == "__main__":
    unittest.main(verbosity=2)
