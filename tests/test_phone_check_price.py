"""空号检测计费：12 元/万号，余额不足拒单，提交失败退款。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "pc.db"
)

from database import (  # noqa: E402
    SessionLocal,
    User,
    calc_wash_service_cost,
    get_wash_balance,
    get_wash_svc_prices,
    init_db,
    set_config,
)

UID = 8253614014


class TestPhoneCheckPricing(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            s.query(User).delete()
            s.commit()
            s.add(User(id=UID, wash_balance=100.0))
            s.commit()

    def test_default_is_twelve_per_ten_thousand(self):
        with SessionLocal() as s:
            self.assertEqual(get_wash_svc_prices(s)["PC"], 12.0)
            self.assertEqual(calc_wash_service_cost(s, "PC", 10_000), 12.0)
            self.assertAlmostEqual(calc_wash_service_cost(s, "PC", 11_437), 13.7244)
            self.assertAlmostEqual(calc_wash_service_cost(s, "PC", 2_500), 3.0)

    def test_admin_can_override_price(self):
        with SessionLocal() as s:
            set_config(s, "wash_svc_prices", "PC:8")
            self.assertEqual(calc_wash_service_cost(s, "PC", 10_000), 8.0)
            set_config(s, "wash_svc_prices", "PC:12")

    def test_balance_deduct_and_refund(self):
        """扣费/退款都用真实余额接口，确保金额对得上。"""
        from database import WashOrder, add_wash_balance, deduct_wash_balance

        with SessionLocal() as s:
            cost = calc_wash_service_cost(s, "PC", 20_000)   # 24 元
            self.assertAlmostEqual(cost, 24.0)
            self.assertTrue(deduct_wash_balance(s, UID, cost))
            s.add(WashOrder(user_id=UID, filename="空号检测 20000个号码",
                            row_count=20_000, cost=cost, type="deduct"))
            s.commit()
        with SessionLocal() as s:
            self.assertAlmostEqual(get_wash_balance(s, UID), 76.0)
        with SessionLocal() as s:
            add_wash_balance(s, UID, cost)
            s.commit()
        with SessionLocal() as s:
            self.assertAlmostEqual(get_wash_balance(s, UID), 100.0)


class TestHandlerWiring(unittest.TestCase):
    def setUp(self):
        self.src = open(
            os.path.join(os.path.dirname(__file__), "..", "handlers", "phone_check.py"),
            encoding="utf-8",
        ).read()

    def test_charges_before_submit(self):
        self.assertIn('get("PC", 12.0)', self.src)
        self.assertIn("deduct_wash_balance", self.src)
        self.assertIn("余额不足", self.src)

    def test_refunds_on_failure(self):
        self.assertIn("空号检测提交失败退款", self.src)
        self.assertIn("add_wash_balance", self.src)
        self.assertIn("费用已原路退回", self.src)

    def test_submit_message_shows_cost(self):
        self.assertIn("费用 ¥{cost:.4f}", self.src)

    def test_submit_message_shows_balance_after(self):
        """扣完余额要回显，否则用户会怀疑「到底扣没扣」。"""
        self.assertIn("扣后余额", self.src)
        self.assertIn("after_balance", self.src)
        self.assertIn("[phonecheck]", self.src)

    def test_menu_shows_price_before_upload(self):
        """进页面就要说清价格和余额，别等提交才知道扣钱。"""
        self.assertIn("元 / 1 万个号", self.src)
        self.assertIn("当前余额", self.src)
        self.assertIn("最多可检测约", self.src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
