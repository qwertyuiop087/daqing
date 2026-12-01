"""支付订单有效期的回归：默认 5 分钟，可改，且有上下限。"""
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
            set_config(s, "pay_timeout_minutes", "5")

    def test_default_is_5_minutes(self):
        self.assertEqual(m._order_timeout_minutes(), 5.0)
        self.assertEqual(m._order_timeout_seconds(), 300)

    def test_configurable_in_minutes(self):
        with SessionLocal() as s:
            set_config(s, "pay_timeout_minutes", "15")
        self.assertEqual(m._order_timeout_minutes(), 15.0)

    def test_legacy_hours_key_is_converted(self):
        with SessionLocal() as s:
            set_config(s, "pay_timeout_minutes", "")
            set_config(s, "pay_timeout_hours", "2")
        self.assertEqual(m._order_timeout_minutes(), 120.0)

    def test_clamped_to_range(self):
        with SessionLocal() as s:
            set_config(s, "pay_timeout_minutes", "0")
        self.assertEqual(m._order_timeout_minutes(), m.ORDER_TIMEOUT_MIN_MINUTES)
        with SessionLocal() as s:
            set_config(s, "pay_timeout_minutes", "999999")
        self.assertEqual(m._order_timeout_minutes(), m.ORDER_TIMEOUT_MAX_MINUTES)

    def test_garbage_falls_back_to_default(self):
        with SessionLocal() as s:
            set_config(s, "pay_timeout_minutes", "abc")
        self.assertEqual(m._order_timeout_minutes(), 5.0)

    def test_parse_accepts_minutes_and_hours(self):
        self.assertEqual(m.parse_pay_term("5"), 5.0)
        self.assertEqual(m.parse_pay_term("5m"), 5.0)
        self.assertEqual(m.parse_pay_term("5分钟"), 5.0)
        self.assertEqual(m.parse_pay_term("2h"), 120.0)
        self.assertEqual(m.parse_pay_term("2小时"), 120.0)
        self.assertEqual(m.parse_pay_term("1.5h"), 90.0)
        self.assertIsNone(m.parse_pay_term("0"))
        self.assertIsNone(m.parse_pay_term("abc"))
        self.assertIsNone(m.parse_pay_term(""))

    def test_format(self):
        self.assertEqual(m._fmt_duration(5), "5 分钟")
        self.assertEqual(m._fmt_duration(120), "2 小时")
        self.assertEqual(m._fmt_duration(90), "1 小时 30 分钟")


if __name__ == "__main__":
    unittest.main(verbosity=2)
