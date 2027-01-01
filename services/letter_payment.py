"""Single-use payments and price settings for the custom letter tool."""
from decimal import Decimal, InvalidOperation

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from database import PaymentOrder, SessionLocal, get_config, set_config, utcnow
from services import image_zip_payment as wallet


ORDER_PREFIX = "letterpay_"
PRICE_KEY = "letter_price_usdt"
DEFAULT_PRICE = Decimal("25.00")
MAX_PRICE = Decimal("1000000.00")
CHANNEL_NAMES = wallet.CHANNEL_NAMES


def parse_price(value):
    raw = str(value if value is not None else "").strip()
    if not raw:
        raise ValueError("请输入定制图单次价格，发送 0 表示免费。")
    try:
        price = Decimal(raw)
    except InvalidOperation:
        raise ValueError("价格格式不正确，请输入 0 或 25 这样的数字。") from None
    if not price.is_finite() or price < 0 or price > MAX_PRICE:
        raise ValueError("价格须为 0 到 1,000,000 之间，0 表示免费。")
    rounded = price.quantize(Decimal("0.01"))
    if rounded != price:
        raise ValueError("价格最多保留两位小数。")
    return rounded


def format_price(price):
    price = Decimal(price)
    if not price:
        return "0"
    return format(price.normalize(), "f")


def _read_price(session):
    raw = get_config(session, PRICE_KEY, "")
    if not str(raw or "").strip():
        return DEFAULT_PRICE
    try:
        return parse_price(raw)
    except ValueError:
        return DEFAULT_PRICE


def get_price(session=None):
    if session is not None:
        return _read_price(session)
    with SessionLocal() as db:
        return _read_price(db)


def save_price(value):
    price = parse_price(value)
    with SessionLocal.begin() as session:
        set_config(session, PRICE_KEY, f"{price:.2f}")
    return price


def is_letter_order(order_id):
    return str(order_id or "").startswith(ORDER_PREFIX)


def find_order(user_id, order_id):
    with SessionLocal() as session:
        return session.scalar(select(PaymentOrder).where(
            PaymentOrder.order_id == order_id, PaymentOrder.user_id == user_id,
        ))


def channels():
    return wallet.channels()


def query_payment(order):
    return wallet.query_payment(order)


def start_order(user_id, channel, quote):
    order_id = ORDER_PREFIX + str(quote or "")
    with SessionLocal() as session:
        existing = session.scalar(select(PaymentOrder).where(PaymentOrder.order_id == order_id))
        if existing is not None:
            return existing
    price = get_price()
    if price <= 0:
        raise ValueError("定制图当前免费，无需支付。")
    if channel not in channels():
        raise ValueError("该收款渠道暂未开放，请选择其他支付方式。")
    try:
        with SessionLocal.begin() as session:
            session.add(PaymentOrder(
                order_id=order_id, user_id=int(user_id), days=0, amount=f"{price:.2f}",
                coin="okpay" if channel == "okpay" else "usdt", status="pending",
            ))
    except IntegrityError:
        existing = find_order(user_id, order_id)
        if existing is not None:
            return existing
        raise ValueError("支付订单已存在，请重新下单。") from None
    try:
        pay_url = wallet.wallet_pay_url(channel, price, order_id, f"定制图单次 {format_price(price)} USDT")
        with SessionLocal.begin() as session:
            session.execute(update(PaymentOrder).where(PaymentOrder.order_id == order_id).values(pay_url=pay_url))
    except Exception:
        with SessionLocal.begin() as session:
            session.execute(update(PaymentOrder).where(
                PaymentOrder.order_id == order_id, PaymentOrder.status == "pending",
            ).values(status="link_failed"))
        raise
    return find_order(user_id, order_id)


def _received_amount(value):
    if value is None or str(value).strip() == "":
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def credit_order(session, order, amount_usdt, txid=""):
    if order is None or order.status in ("paid", "used", "consumed"):
        return None
    received = _received_amount(amount_usdt)
    if received is None:
        return None
    try:
        expected = Decimal(str(order.amount))
    except (InvalidOperation, ValueError):
        return None
    if received + Decimal("0.000001") < expected:
        session.execute(update(PaymentOrder).where(
            PaymentOrder.id == order.id, PaymentOrder.status.notin_(("paid", "used", "consumed")),
        ).values(status="underpaid"))
        return (f"⚠️ 定制图订单实付不足。应付 {format_price(expected)} USDT，"
                f"实付 {format_price(received)} USDT，请联系客服核对。")
    claimed = session.execute(update(PaymentOrder).where(
        PaymentOrder.id == order.id, PaymentOrder.status.notin_(("paid", "used", "consumed")),
    ).values(status="paid", paid_at=utcnow(), txid=(str(txid)[:64] if txid else order.txid)))
    if claimed.rowcount != 1:
        return None
    return ("✅ <b>定制图支付成功</b>\n\n"
            f"金额：{format_price(expected)} USDT\n"
            f"订单号：<code>{order.order_id}</code>\n\n"
            "返回图片工具 → 定制图，即可使用本次次数。")


def confirm_order(order_id, amount_usdt, txid=""):
    with SessionLocal.begin() as session:
        order = session.scalar(
            select(PaymentOrder).where(PaymentOrder.order_id == order_id).with_for_update()
        )
        return credit_order(session, order, amount_usdt, txid)


def has_ticket(user_id):
    with SessionLocal() as session:
        return session.scalar(select(PaymentOrder.id).where(
            PaymentOrder.user_id == user_id,
            PaymentOrder.status == "paid",
            PaymentOrder.order_id.startswith(ORDER_PREFIX, autoescape=True),
        ).limit(1)) is not None


def reserve_ticket(user_id):
    with SessionLocal.begin() as session:
        for _ in range(3):
            order = session.scalar(
                select(PaymentOrder)
                .where(PaymentOrder.user_id == user_id, PaymentOrder.status == "paid",
                       PaymentOrder.order_id.startswith(ORDER_PREFIX, autoescape=True))
                .order_by(PaymentOrder.id.asc())
                .limit(1)
                .with_for_update()
            )
            if order is None:
                raise ValueError("没有可用的定制图次数，请先支付。")
            changed = session.execute(update(PaymentOrder).where(
                PaymentOrder.id == order.id, PaymentOrder.status == "paid",
            ).values(status="used"))
            if changed.rowcount == 1:
                return order.order_id
    raise ValueError("定制图次数正在使用，请稍后重试。")


def settle_ticket(order_id, delivered):
    if delivered:
        return True
    with SessionLocal.begin() as session:
        changed = session.execute(update(PaymentOrder).where(
            PaymentOrder.order_id == order_id, PaymentOrder.status == "used",
        ).values(status="paid"))
        return changed.rowcount == 1
