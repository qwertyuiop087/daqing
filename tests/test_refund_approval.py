"""超时退款改成「管理员审批后才退」。"""
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "refund.db"
)


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw.get("reply_markup")))


class TestRefundApproval(unittest.TestCase):
    def setUp(self):
        from database import AppConfig, SessionLocal, User, init_db, set_config

        init_db()
        with SessionLocal() as s:
            s.query(AppConfig).delete()
            s.query(User).delete()
            s.commit()
            s.add(User(id=777, wash_balance=50.0))
            s.commit()
            set_config(
                s,
                "wash_refund_req:Abc1234",
                json.dumps(
                    {
                        "uid": 777,
                        "lines": 1000,
                        "amount": 5.0,
                        "code": "Abc1234",
                        "ts": 0,
                        "notified": 0,
                    }
                ),
            )

    def test_list_requests(self):
        from database import SessionLocal, list_refund_requests

        with SessionLocal() as s:
            items = list_refund_requests(s)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["code"], "Abc1234")

    def test_approve_refunds_and_clears(self):
        from database import (
            SessionLocal,
            WashOrder,
            approve_refund,
            get_wash_balance,
            list_refund_requests,
        )

        res = approve_refund("Abc1234")
        self.assertTrue(res["ok"])
        self.assertAlmostEqual(res["amount"], 5.0)
        with SessionLocal() as s:
            self.assertAlmostEqual(get_wash_balance(s, 777), 55.0)
            self.assertEqual(list_refund_requests(s), [])
            rows = s.query(WashOrder).filter(WashOrder.type == "refund").all()
            self.assertEqual(len(rows), 1)
            self.assertLess(rows[0].cost, 0, "退款流水必须记负数")

    def test_reject_keeps_money(self):
        from database import SessionLocal, get_wash_balance, reject_refund

        self.assertTrue(reject_refund("Abc1234"))
        with SessionLocal() as s:
            self.assertAlmostEqual(get_wash_balance(s, 777), 50.0)

    def test_approve_twice_is_safe(self):
        from database import SessionLocal, approve_refund, get_wash_balance

        approve_refund("Abc1234")
        second = approve_refund("Abc1234")
        self.assertFalse(second["ok"])
        with SessionLocal() as s:
            self.assertAlmostEqual(get_wash_balance(s, 777), 55.0)


class TestWiring(unittest.TestCase):
    def setUp(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        self.db = open(os.path.join(root, "database.py"), encoding="utf-8").read()
        self.wash = open(os.path.join(root, "handlers", "wash.py"), encoding="utf-8").read()
        self.main = open(os.path.join(root, "main.py"), encoding="utf-8").read()

    def test_timeout_does_not_auto_refund(self):
        """超时只登记请求，不能自己退钱。"""
        idx = self.db.index("wash_refund_req:")
        window = self.db[idx : idx + 2000]
        self.assertNotIn("_add_wash_balance_stmt(session, uid, refund_amount)", window)

    def test_admin_buttons_and_command(self):
        self.assertIn("wash:refund:ok:", self.wash)
        self.assertIn("wash:refund:no:", self.wash)
        self.assertIn('Command("退款待审"', self.wash)

    def test_worker_pushes_once(self):
        self.assertIn("_refund_watch", self.main)
        self.assertIn("mark_refund_notified", self.main)


if __name__ == "__main__":
    unittest.main(verbosity=2)
