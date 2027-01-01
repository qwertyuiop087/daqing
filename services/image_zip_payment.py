"""Image package orders paid directly through the configured USDT wallets."""
import json
from decimal import Decimal, InvalidOperation, ROUND_UP
from urllib.parse import urlsplit

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from database import AppConfig, PaymentOrder, SessionLocal, User, WashOrder, get_usdt_rate, utcnow
from services import image_zip_billing as billing
from utils import okaypay_client as okpay
from utils.dali_client import get_client


ORDER_PREFIX = "imgpay_"
CHANNEL_NAMES = {"dali": "dali", "okpay": "OK 钱包"}


def is_image_order(order_id):
    return order_id.startswith(ORDER_PREFIX)


def channels():
    return {name for name, enabled in (("dali", get_client() is not None), ("okpay", okpay.is_configured())) if enabled}


def find_order(user_id, order_id):
    with SessionLocal() as session:
        return session.scalar(select(PaymentOrder).where(
            PaymentOrder.order_id == order_id, PaymentOrder.user_id == user_id,
        ))


def wallet_pay_url(channel, amount, order_id, order_name):
    if channel == "okpay":
        shop_id, token, callback = okpay.get_config_values()
        data = okpay.pay_link(shop_id, token, str(amount), "USDT", order_id, order_name, callback)
    else:
        result = get_client().call("/merchant/payLink", {
            "amount": float(amount), "coin": "usdt", "userOrder": order_id, "name": order_name,
        })
        data = (result.get("data") or {}) if result.get("ok") else {}
    pay_url = str(data.get("pay_url") or "")
    parsed = urlsplit(pay_url)
    if parsed.scheme not in {"https", "http", "tg"} or not parsed.netloc:
        raise RuntimeError("支付渠道没有返回有效链接")
    return pay_url


def start_order(user_id, count, cents, quote, channel):
    order_id = ORDER_PREFIX + quote
    existing = find_order(user_id, order_id)
    if existing is not None:
        return existing
    if channel not in channels():
        raise ValueError("该收款渠道暂未开放，请选择其他支付方式。")
    with SessionLocal() as session:
        rate = Decimal(str(get_usdt_rate(session)))
    if not rate.is_finite() or rate <= 0:
        raise ValueError("暂时无法获取有效汇率，请稍后再试。")
    amount = (Decimal(cents) / 100 / rate).quantize(Decimal("0.01"), rounding=ROUND_UP)
    try:
        with SessionLocal.begin() as session:
            if billing._packages(session).get(count) != cents:
                raise ValueError("套餐价格已更新，请重新选择。")
            session.add_all([
                AppConfig(key=f"image_zip_buy:{quote}", value=str(user_id)),
                AppConfig(key=f"image_zip_order:{order_id}", value=json.dumps([count, cents, str(rate)])),
                PaymentOrder(order_id=order_id, user_id=user_id, days=0, amount=str(amount),
                             coin="okpay" if channel == "okpay" else "usdt", status="pending"),
            ])
    except IntegrityError:
        existing = find_order(user_id, order_id)
        if existing is None:
            raise ValueError("该购买请求已处理，请查看剩余次数。") from None
        return existing

    try:
        pay_url = wallet_pay_url(channel, amount, order_id, f"图片处理套餐（{count} 次）")
        with SessionLocal.begin() as session:
            session.execute(update(PaymentOrder).where(PaymentOrder.order_id == order_id).values(pay_url=pay_url))
    except Exception:
        with SessionLocal.begin() as session:
            session.execute(update(PaymentOrder).where(
                PaymentOrder.order_id == order_id, PaymentOrder.status == "pending",
            ).values(status="link_failed"))
        raise
    return find_order(user_id, order_id)


def order_package(session, order_id):
    record = session.get(AppConfig, f"image_zip_order:{order_id}")
    if record is None:
        raise RuntimeError("Missing image package for payment order")
    return json.loads(record.value)


def query_payment(order):
    if order.coin == "okpay":
        shop_id, token, _ = okpay.get_config_values()
        if not (shop_id and token):
            raise RuntimeError("OK 钱包未配置")
        data = okpay.check_deposit(shop_id, token, order.order_id)
        return (str(data.get("status")) == "1" and str(data.get("coin", "USDT")).upper() == "USDT",
                data.get("amount"), str(data.get("order_id") or ""))

    client = get_client()
    if client is None:
        raise RuntimeError("dali 未配置")
    response = client.call("/merchant/checkDeposit", {"userOrder": order.order_id})
    if not response.get("ok"):
        raise RuntimeError("支付渠道查单失败")
    data = response.get("data") or {}
    return (data.get("statusText") == "paid" and str(data.get("coin", "USDT")).upper() == "USDT",
            data.get("amount"), str(data.get("txid") or ""))


def received_amount(amount_usdt):
    try:
        amount = Decimal(str(amount_usdt))
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def credit_payment(session, order, amount_usdt, txid=""):
    received = received_amount(amount_usdt)
    if received is None:
        return None
    expected = Decimal(order.amount)
    if received < expected:
        changed = session.execute(update(PaymentOrder).where(
            PaymentOrder.id == order.id, PaymentOrder.status.in_(("pending", "timeout", "link_failed")),
        ).values(status="underpaid"))
        if changed.rowcount != 1:
            return None
        return (f"⚠️ 图片次数订单实付不足。应付 {expected} USDT，"
                f"实付 {received} USDT，请联系客服核对。")

    count, cents, _ = order_package(session, order.order_id)
    was_in_review = order.status == "review"
    claimed = session.execute(update(PaymentOrder).where(
        PaymentOrder.id == order.id, PaymentOrder.status != "paid",
    ).values(status="paid", paid_at=utcnow(), txid=(txid[:64] if txid else order.txid)))
    if claimed.rowcount != 1:
        return None
    balance_updated = session.execute(update(User).where(
        User.id == order.user_id, User.image_zip_credits <= 2_000_000_000 - count,
    ).values(image_zip_credits=User.image_zip_credits + count))
    if balance_updated.rowcount != 1:
        session.execute(update(PaymentOrder).where(PaymentOrder.id == order.id).values(status="review", paid_at=None))
        return None if was_in_review else "⚠️ 已确认收款，暂时无法发放图片次数，请联系客服核对。"
    wallet = CHANNEL_NAMES["okpay" if order.coin == "okpay" else "dali"]
    session.add(WashOrder(user_id=order.user_id, filename=f"图片处理套餐（{count} 次） · {wallet} · {received} USDT",
                          row_count=count, cost=cents / 100, type=billing.DIRECT_PURCHASE))
    remaining = session.scalar(select(User.image_zip_credits).where(User.id == order.user_id))
    return f"✅ 图片次数已到账\n购买：{count:,} 次｜剩余：{remaining:,} 次\n实付：{received} USDT（{wallet}）"
