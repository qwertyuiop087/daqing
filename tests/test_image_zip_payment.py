"""Image-tool payment paths tested without a live merchant account."""
import asyncio
import atexit
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TEMP = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TEMP.name) / 'payments.db').as_posix()}"
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault("ADMIN_PASSWORD", "test-password")

from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

import main
import webapp
from database import SessionLocal, User, WashOrder, engine, init_db
from handlers import image_zip_split as handler
from services import image_zip_billing as billing, image_zip_payment as payment
from utils.config_api import get_wash_orders
from utils.pay_credit import credit_order

atexit.register(engine.dispose)


class ImagePaymentTests(unittest.TestCase):
    def setUp(self):
        init_db()
        self.owner = uuid4().int % 1_000_000_000 + 1
        self.quote = uuid4().hex[:24]
        billing.save_packages({5: 1000})
        billing.account(self.owner, "test", "Test")
        with SessionLocal.begin() as session:
            session.get(User, self.owner).wash_balance = 50

    def make_order(self, channel):
        merchant = Mock()
        merchant.call.return_value = {"ok": True, "data": {"pay_url": "https://example.com/dali"}}
        with patch.object(payment, "get_client", return_value=merchant), \
             patch.object(payment.okpay, "get_config_values", return_value=("10001", "test-token", "")), \
             patch.object(payment.okpay, "pay_link", return_value={"pay_url": "https://example.com/okpay"}) as ok_link, \
             patch.object(payment, "get_usdt_rate", return_value=7):
            order = payment.start_order(self.owner, 5, 1000, self.quote, channel)
            self.assertEqual(order.amount, "1.43")
            self.assertEqual(payment.start_order(self.owner, 5, 1000, self.quote, channel).id, order.id)
            if channel == "okpay":
                self.assertEqual(ok_link.call_count, 1)
                self.assertEqual(ok_link.call_args.args[2:5], ("1.43", "USDT", order.order_id))
            else:
                self.assertEqual(merchant.call.call_count, 1)
                self.assertEqual(merchant.call.call_args.args[1]["amount"], 1.43)
        return order

    def test_dali_settlement_and_idempotence(self):
        order = self.make_order("dali")
        self.assertIsNone(payment.find_order(self.owner + 1, order.order_id))
        with self.assertRaises(ValueError):
            billing.buy_package(self.owner, 5, 1000, self.quote)
        with SessionLocal.begin() as session:
            self.assertIsNone(payment.credit_payment(session, order, None))
            self.assertIsNone(payment.credit_payment(session, order, "NaN"))
            self.assertIn("实付不足", payment.credit_payment(session, order, "1.42"))
        self.assertEqual(billing.account(self.owner), (0, 50.0))
        billing.save_packages({5: 1999})

        def settle():
            with SessionLocal.begin() as session:
                return credit_order(session, order, "1.43", 99.0, "tx")

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: settle(), range(2)))
        self.assertEqual(sum(value is not None for value in results), 1)
        self.assertEqual(billing.account(self.owner), (5, 50.0))
        records = billing.credit_history(self.owner, "buy")["records"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["amount"], 10)
        self.assertIn("大力钱包 · 1.43 USDT", records[0]["detail"])
        with SessionLocal() as session:
            rows = session.scalars(select(WashOrder).where(WashOrder.user_id == self.owner)).all()
            self.assertEqual([row.type for row in rows], [billing.DIRECT_PURCHASE])
            self.assertEqual(get_wash_orders(session, q=str(self.owner))["items"], [])

    def test_okpay_callback_and_duplicate_delivery(self):
        order = self.make_order("okpay")
        config = ("10001", "test-token", "")
        async def run():
            async with TestClient(TestServer(webapp.build_app())) as client:
                body = {"id": 10001, "data": {"unique_id": order.order_id, "order_id": "ok-tx",
                        "amount": "1.43", "coin": "TRX", "status": 1, "type": "deposit"}}
                with patch.object(payment.okpay, "get_config_values", return_value=config):
                    for coin in ("TRX", "USDT", "USDT"):
                        body["data"]["coin"] = coin
                        body.pop("sign", None)
                        body["sign"] = payment.okpay.sign(body, config[1])
                        async with client.post("/okpay/callback", json=body) as reply:
                            self.assertEqual(reply.status, 200)
                        self.assertEqual(billing.account(self.owner), (0 if coin == "TRX" else 5, 50.0))
        asyncio.run(run())
        self.assertEqual(len(billing.credit_history(self.owner, "buy")["records"]), 1)
        self.assertEqual(payment.find_order(self.owner, order.order_id).status, "paid")

    def test_dali_polling_and_balance_purchase(self):
        self.assertEqual(billing.buy_package(self.owner, 5, 1000, uuid4().hex[:24]), (5, 40))
        order = self.make_order("dali")
        bot = Mock(send_message=AsyncMock())
        gateway = Mock()
        gateway.call.return_value = {
            "ok": True, "data": {"statusText": "paid", "amount": "1.43", "coin": "USDT", "txid": "dali-tx"},
        }
        with patch.object(payment, "get_client", return_value=gateway):
            asyncio.run(main._sweep_payments(bot))
        self.assertEqual(billing.account(self.owner), (10, 40.0))
        self.assertEqual(payment.find_order(self.owner, order.order_id).status, "paid")
        bot.send_message.assert_awaited_once()
        self.assertIn("图片次数已到账", bot.send_message.call_args.args[1])
        self.assertEqual(len(billing.credit_history(self.owner, "buy")["records"]), 2)

    def test_telegram_selects_wallet_and_displays_locked_quote(self):
        async def run():
            cq = Mock(data="imgzip:plan:5:1000", answer=AsyncMock())
            cq.from_user.id = cq.message.chat.id = self.owner
            cq.message.chat.type = "private"
            cq.message.answer = AsyncMock()
            state = Mock(get_state=AsyncMock(return_value=None), update_data=AsyncMock())
            config = ("10001", "test-token", "")
            with patch.object(payment, "get_client", return_value=Mock()), \
                 patch.object(payment.okpay, "get_config_values", return_value=config), \
                 patch.object(payment.okpay, "pay_link", return_value={"pay_url": "https://example.com/okpay"}), \
                 patch.object(payment, "get_usdt_rate", return_value=7):
                await handler.quote_image_package(cq, state)
                quote = state.update_data.call_args.kwargs["image_quote"]
                state.get_data = AsyncMock(return_value={"image_quote": quote})
                keyboard = cq.message.answer.call_args.kwargs["reply_markup"].inline_keyboard
                self.assertEqual([row[0].text for row in keyboard][:3],
                                 ["大力钱包支付 · USDT", "OK 钱包支付 · USDT", "洗数据余额支付"])
                cq.data = keyboard[1][0].callback_data
                await handler.pay_image_package(cq, state)
                self.assertIn("应付：1.43 USDT", cq.message.answer.call_args.args[0])
                wallet_buttons = cq.message.answer.call_args.kwargs["reply_markup"].inline_keyboard
                self.assertEqual(wallet_buttons[0][0].url, "https://example.com/okpay")
                cq.data = wallet_buttons[1][0].callback_data
                with patch.object(payment.okpay, "check_deposit", return_value={"status": 1, "amount": "1.43"}):
                    await handler.check_image_payment(cq)
                self.assertIn("图片次数已到账", cq.message.answer.call_args.args[0])
                self.assertEqual(billing.account(self.owner), (5, 50.0))
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
