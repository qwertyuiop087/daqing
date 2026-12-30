"""管理端数据库函数测试：加/扣天数、删除卡密、按用户名查找。

运行：python tests/test_membership_db.py
"""
import asyncio
import itertools
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch
from concurrent.futures import ThreadPoolExecutor

tmpdir = tempfile.mkdtemp(prefix="mdb_")
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tmpdir, 'm.db')}"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

_uid_counter = itertools.count(1)

from database import (  # noqa: E402
    PaymentOrder,
    SessionLocal,
    add_user_days,
    create_cards,
    deduct_user_days,
    delete_card,
    find_user,
    get_or_create_user,
    init_db,
    is_member,
    redeem_card,
)
from handlers import buy
from utils.pay_credit import credit_order


class TestAdminDb(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def setUp(self):
        self.session = SessionLocal()
        self.uid = 123456789 + next(_uid_counter)  # 每个测试用独立用户，避免状态串扰
        self.uname = f"user{self.uid}"
        self.user = get_or_create_user(self.session, self.uid, self.uname, "张三")

    def tearDown(self):
        self.session.close()

    def test_add_days_activates_membership(self):
        text = add_user_days(self.session, self.user, 30)
        self.assertIn("30 天", text)
        self.session.refresh(self.user)
        self.assertTrue(is_member(self.user))

    def test_add_days_extends_from_current_expiry(self):
        add_user_days(self.session, self.user, 10)
        self.session.refresh(self.user)
        first_exp = self.user.membership_expires_at
        add_user_days(self.session, self.user, 10)
        self.session.refresh(self.user)
        self.assertGreater(self.user.membership_expires_at, first_exp)

    def test_deduct_days(self):
        add_user_days(self.session, self.user, 30)
        self.session.refresh(self.user)
        text = deduct_user_days(self.session, self.user, 10)
        self.assertIn("扣除 10 天", text)
        self.session.refresh(self.user)
        self.assertTrue(is_member(self.user))

    def test_deduct_beyond_remaining_expires(self):
        add_user_days(self.session, self.user, 3)
        text = deduct_user_days(self.session, self.user, 10)
        self.assertIn("已到期失效", text)
        self.session.refresh(self.user)
        self.assertIsNone(self.user.membership_expires_at)
        self.assertFalse(is_member(self.user))

    def test_deduct_without_membership(self):
        text = deduct_user_days(self.session, self.user, 5)
        self.assertIn("没有会员时长", text)

    def test_find_user_by_id_and_username(self):
        self.assertIs(find_user(self.session, str(self.uid)), self.user)
        self.assertIs(find_user(self.session, f"@{self.uname}"), self.user)
        self.assertIs(find_user(self.session, self.uname.upper()), self.user)
        self.assertIsNone(find_user(self.session, "nobody"))

    def test_delete_card(self):
        codes = create_cards(self.session, 1, 30, 1)
        ok, text = delete_card(self.session, codes[0].lower())
        self.assertTrue(ok)
        self.assertIn("未使用卡密", text)
        ok2, _ = delete_card(self.session, codes[0])
        self.assertFalse(ok2)

    def test_delete_used_card(self):
        codes = create_cards(self.session, 1, 30, 1)
        redeem_card(self.session, self.uid, codes[0])
        ok, text = delete_card(self.session, codes[0])
        self.assertTrue(ok)
        self.assertIn("已被使用", text)

    def test_card_invite_is_only_for_first_activation(self):
        first, renewal, renewal_after_removal = create_cards(self.session, 3, 5, 1)
        self.assertIn("@sechou", redeem_card(self.session, self.uid, first)[1])
        self.assertNotIn("@sechou", redeem_card(self.session, self.uid, renewal)[1])
        deduct_user_days(self.session, self.user, 99)
        self.assertNotIn("@sechou", redeem_card(self.session, self.uid, renewal_after_removal)[1])

    def test_dali_manual_payment_invites_once_then_card_is_renewal(self):
        order = PaymentOrder(order_id=f"order_{self.uid}", user_id=self.uid, days=5, amount="2", coin="usdt")
        self.session.add(order)
        self.session.commit()
        cq = Mock(data=f"buy:check:{order.order_id}", answer=AsyncMock())
        cq.from_user.id = self.uid
        cq.message.edit_text = AsyncMock()
        gateway = Mock()
        gateway.call.return_value = {"ok": True, "data": {"statusText": "paid", "amount": "2"}}
        with patch.object(buy, "get_client", return_value=gateway):
            asyncio.run(buy.check_order(cq, Mock()))
            asyncio.run(buy.check_order(cq, Mock()))
        self.assertEqual(cq.message.edit_text.await_count, 1)
        self.assertIn("@sechou", cq.message.edit_text.await_args.args[0])
        code, = create_cards(self.session, 1, 5, 1)
        self.assertNotIn("@sechou", redeem_card(self.session, self.uid, code)[1])

    def test_legacy_paid_order_prevents_repeat_invite_when_expiry_is_empty(self):
        self.session.add(PaymentOrder(order_id=f"old_{self.uid}", user_id=self.uid, days=5, amount="2",
                                      status="paid", coin="usdt"))
        self.session.commit()
        code, = create_cards(self.session, 1, 5, 1)
        self.assertNotIn("@sechou", redeem_card(self.session, self.uid, code)[1])

    def test_concurrent_card_and_payment_invite_only_once(self):
        code, = create_cards(self.session, 1, 5, 1)
        order = PaymentOrder(order_id=f"order_{self.uid}", user_id=self.uid, days=5, amount="2", coin="okpay")
        self.session.add(order)
        self.session.commit()

        def redeem():
            with SessionLocal() as session:
                return redeem_card(session, self.uid, code)[1]

        def pay():
            with SessionLocal.begin() as session:
                return credit_order(session, session.get(PaymentOrder, order.id), 2, 7)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(action) for action in (redeem, pay)]
            self.assertEqual(sum("@sechou" in result.result() for result in results), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
