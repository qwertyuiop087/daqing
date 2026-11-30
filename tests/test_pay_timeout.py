"""支付订单有效期的回归：默认 24 小时，可改，且有上下限。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
_DB = os.path.join(tempfile.mkdtemp(), "pt.db")
os.environ.setdefault("DATABASE_URL", "sqlite:///" + _DB)

import main as m  # noqa: E402
from database import SessionLocal, init_db, set_config  # noqa: E402


class TestPayTimeout(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            set_config(s, "pay_timeout_hours", "24")

    def test_default_is_24h(self):
        self.assertEqual(m._order_timeout_hours(), 24.0)
        self.assertEqual(m._order_timeout_seconds(), 24 * 3600)

    def test_configurable(self):
        with SessionLocal() as s:
            set_config(s, "pay_timeout_hours", "48")
        self.assertEqual(m._order_timeout_hours(), 48.0)

    def test_clamped_to_range(self):
        with SessionLocal() as s:
            set_config(s, "pay_timeout_hours", "0")
        self.assertEqual(m._order_timeout_hours(), m.ORDER_TIMEOUT_MIN_HOURS)
        with SessionLocal() as s:
            set_config(s, "pay_timeout_hours", "9999")
        self.assertEqual(m._order_timeout_hours(), m.ORDER_TIMEOUT_MAX_HOURS)

    def test_garbage_falls_back(self):
        with SessionLocal() as s:
            set_config(s, "pay_timeout_hours", "abc")
        self.assertEqual(m._order_timeout_hours(), 24.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
