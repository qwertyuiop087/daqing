"""支付扫描改事件驱动的回归：没有订单时不该再产生空查询。"""
import asyncio
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "p.db")
)

from utils import payment_wake  # noqa: E402


class TestPaymentWake(unittest.TestCase):
    def setUp(self):
        payment_wake._wake = None

    def test_wake_returns_immediately(self):
        async def flow():
            payment_wake.clear()
            task = asyncio.create_task(payment_wake.wait_for_order(30))
            await asyncio.sleep(0.01)
            payment_wake.wake_payment_loop()
            return await asyncio.wait_for(task, timeout=2)

        self.assertTrue(asyncio.run(flow()), "叫醒后应立刻返回 True")

    def test_timeout_returns_false(self):
        async def flow():
            payment_wake.clear()
            return await payment_wake.wait_for_order(0.05)

        self.assertFalse(asyncio.run(flow()), "没人叫醒时应超时返回 False")

    def test_clear_resets_signal(self):
        async def flow():
            payment_wake.wake_payment_loop()
            payment_wake.clear()
            return await payment_wake.wait_for_order(0.05)

        self.assertFalse(asyncio.run(flow()), "清掉信号后不应立刻醒来")


class TestLoopConstants(unittest.TestCase):
    def test_idle_interval_is_long(self):
        import main as m

        self.assertGreaterEqual(m.AUTO_CREDIT_IDLE_INTERVAL, 300, "空闲兜底不能太短")
        self.assertLessEqual(m.AUTO_CREDIT_INTERVAL, 5, "有单时要快到账")


if __name__ == "__main__":
    unittest.main(verbosity=2)
