"""旧版会员和充值订单不会在轮询中继续入账。"""
import asyncio
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

_TMP = tempfile.mkdtemp(prefix="autocredit_")
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_TMP, 'test.db')}"
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")

from sqlalchemy import select  # noqa: E402

from database import (  # noqa: E402
    PaymentOrder,
    SessionLocal,
    User,
    WashOrder,
    get_or_create_user,
    init_db,
    utcnow,
)
import main as payments  # noqa: E402  （自动到账逻辑内联在 main.py）


def test_old_pending_orders_are_ignored():
    init_db()
    with SessionLocal() as session:
        get_or_create_user(session, 111, "u1", "U")
        session.add(PaymentOrder(order_id="buy_1", user_id=111, days=30, amount="3", status="pending"))
        session.add(PaymentOrder(order_id="wash_1", user_id=111, days=0, amount="10", status="pending"))
        session.commit()
    bot = mock.Mock(send_message=mock.AsyncMock())
    with mock.patch.object(payments.image_zip_payment, "query_payment") as query:
        assert asyncio.run(payments._sweep_payments(bot)) == 0
        query.assert_not_called()
    with SessionLocal() as session:
        user = session.get(User, 111)
        assert user.membership_expires_at is None
        assert user.wash_balance == 0
        statuses = session.scalars(
            select(PaymentOrder.status).where(PaymentOrder.order_id.in_(("buy_1", "wash_1")))
        ).all()
        assert statuses == ["pending", "pending"]
