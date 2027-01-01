"""VIP checkout, independent terms and the normal monthly upgrade window."""
import asyncio
import atexit
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TEMP = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TEMP.name) / 'vip.db').as_posix()}"
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault("ADMIN_PASSWORD", "test-password")

from aiohttp.test_utils import TestClient, TestServer
from database import AppConfig, PaymentOrder, SessionLocal, User, engine, init_db, utcnow
from handlers import buy
from services import image_zip_billing as billing, vip_membership as vip
from utils.pay_credit import credit_order
import main
import webapp

atexit.register(engine.dispose)


class VipMembershipTests(unittest.TestCase):
    counter = 60001

    def setUp(self):
        init_db()
        self.uid = VipMembershipTests.counter
        VipMembershipTests.counter += 1
        billing.account(self.uid, "tester", "Test")
        vip.save_price("8.50")

    def normal_order(self, age, days=30):
        now = utcnow()
        with SessionLocal.begin() as session:
            session.get(User, self.uid).membership_expires_at = now + timedelta(days=22)
            order = PaymentOrder(order_id=f"order_{self.uid}_{days}", user_id=self.uid, days=days, amount="3.50",
                                 status="paid", paid_at=now - age, created_at=now - age - timedelta(days=1))
            session.add(order)
            session.flush()
        return order.id

    def order(self, kind, channel, amount, source=None):
        with patch.object(vip.wallet, "channels", return_value={"dali", "okpay"}), \
             patch.object(vip.wallet, "wallet_pay_url", return_value="https://example.com/pay") as link:
            order = vip.start_order(self.uid, kind, channel, Decimal(amount), source)
            repeat = vip.start_order(self.uid, kind, channel, Decimal(amount), source)
            self.assertEqual(order.id, repeat.id)
            link.assert_called_once()
        return order

    def test_full_vip_autocredit_and_legacy_credits(self):
        with SessionLocal.begin() as session:
            session.get(User, self.uid).image_zip_credits = 2
        order = self.order("full", "dali", "8.50")
        bot = Mock(send_message=AsyncMock())
        with patch.object(vip.wallet, "query_payment", side_effect=lambda item: (
            (True, "8.50", "tx") if item.id == order.id else (False, None, "")
        )):
            asyncio.run(main._sweep_payments(bot))
        self.assertIn("@sechou", bot.send_message.await_args.args[1])
        with SessionLocal() as session:
            normal = session.get(User, self.uid).membership_expires_at
            self.assertGreater(normal, utcnow() + timedelta(days=29))
            self.assertLess(abs((vip.image_expiry(session, self.uid) - normal).total_seconds()), 2)
        for tool in ("batch", "extract", "split"):
            self.assertIsNone(billing.reserve_processing(self.uid, tool))
        self.assertEqual(billing.access(self.uid)[0], 2)
        with SessionLocal.begin() as session:
            session.get(AppConfig, f"image_member_until:{self.uid}").value = (utcnow() - timedelta(days=1)).isoformat()
        reservation = billing.reserve_processing(self.uid, "batch")
        self.assertTrue(billing.settle_use(reservation, True))
        self.assertEqual(billing.access(self.uid)[0], 1)

    def test_upgrade_uses_paid_time_and_leaves_ordinary_expiry_intact(self):
        source = self.normal_order(timedelta(hours=71))
        with SessionLocal() as session:
            old_normal = session.get(User, self.uid).membership_expires_at
        with self.assertRaisesRegex(ValueError, "变化"):
            self.order("upgrade", "okpay", "4.00", source)
        order = self.order("upgrade", "okpay", "5.00", source)
        async def callback():
            async with TestClient(TestServer(webapp.build_app())) as client:
                body = {"id": 5, "data": {"unique_id": order.order_id, "order_id": "tx",
                        "amount": "5.00", "coin": "USDT", "status": 1, "type": "deposit"}}
                body["sign"] = vip.wallet.okpay.sign(body, "test-token")
                for _ in range(2):
                    async with client.post("/okpay/callback", json=body) as response:
                        self.assertEqual(response.status, 200)
        bot = Mock(send_message=AsyncMock())
        with patch.object(vip.wallet.okpay, "get_config_values", return_value=("5", "test-token", "")), \
             patch.object(webapp, "_bot", bot):
            asyncio.run(callback())
        bot.send_message.assert_awaited_once()
        self.assertNotIn("@sechou", bot.send_message.await_args.args[1])
        with SessionLocal() as session:
            self.assertEqual(session.get(User, self.uid).membership_expires_at, old_normal)
            self.assertGreater(vip.image_expiry(session, self.uid), utcnow() + timedelta(days=29))
            with self.assertRaisesRegex(ValueError, "72"):
                vip.quote(session, self.uid, "upgrade")

    def test_expired_or_non_monthly_orders_and_regular_membership(self):
        self.normal_order(timedelta(hours=73))
        self.normal_order(timedelta(hours=2), days=90)
        with SessionLocal() as session:
            with self.assertRaisesRegex(ValueError, "72"):
                vip.quote(session, self.uid, "upgrade")
            self.assertIsNone(vip.image_expiry(session, self.uid))
        with self.assertRaisesRegex(ValueError, "VIP"):
            billing.reserve_processing(self.uid, "split")

    def test_manual_quote_and_underpayment(self):
        async def run():
            cq = Mock(data="vip:quote:full", answer=AsyncMock())
            cq.from_user.id = self.uid
            cq.from_user.username = "tester"
            cq.from_user.first_name = "Test"
            cq.message.answer = AsyncMock()
            with patch.object(vip.wallet, "channels", return_value={"dali", "okpay"}), \
                 patch.object(vip.wallet, "wallet_pay_url", return_value="https://example.com/pay"):
                await buy.vip_quote(cq)
                keyboard = cq.message.answer.call_args.kwargs["reply_markup"].inline_keyboard
                self.assertEqual([row[0].text for row in keyboard][:2], ["dali支付 · USDT", "OK 钱包支付 · USDT"])
                cq.data = keyboard[0][0].callback_data
                await buy.vip_buy(cq)
                cq.data = cq.message.answer.call_args.kwargs["reply_markup"].inline_keyboard[1][0].callback_data
            with patch.object(vip.wallet, "query_payment", return_value=(True, "8.49", "tx")):
                await buy.vip_check(cq)
            self.assertIn("应付", cq.message.answer.call_args.args[0])
            self.assertIsNone(billing.access(self.uid)[1])
            with patch.object(vip.wallet, "query_payment", return_value=(True, "8.50", "tx")):
                await buy.vip_check(cq)
            self.assertIn("VIP 月卡已到账", cq.message.answer.call_args.args[0])
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
