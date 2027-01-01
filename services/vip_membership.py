"""VIP month pricing, upgrade eligibility and atomic payment settlement."""
import json
import re
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_UP
from secrets import token_hex

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from database import (
    MEMBERSHIP_GROUP_INVITE, AppConfig, PaymentOrder, SessionLocal, _lock_membership_user,
    beijing_str, get_config, get_plans, grant_membership, utcnow,
)
from services import image_zip_payment as wallet


DAYS = 30
UPGRADE_WINDOW = timedelta(days=3)
PRICE_KEY = "vip_month_price_usdt"
VIP_PREFIX = "vipmonth_"
UPGRADE_PREFIX = "vipup_"


def is_vip_order(order_id):
    return order_id.startswith((VIP_PREFIX, UPGRADE_PREFIX))


def image_expiry(session, user_id):
    value = get_config(session, f"image_member_until:{user_id}", "")
    return datetime.fromisoformat(value) if value else None


def image_membership_status(session, user_id):
    expiry = image_expiry(session, user_id)
    return {
        "image_membership_expires_at": beijing_str(expiry) if expiry else None,
        "image_membership_active": bool(expiry and expiry > utcnow()),
    }


def parse_image_days(value):
    raw = str(value).strip()
    if not re.fullmatch(r"[0-9]{1,4}", raw) or not 1 <= int(raw) <= 3650:
        raise ValueError("请输入 1–3650 之间的整数天数。")
    return int(raw)


def _save_image_expiry(session, user_id, expiry):
    key = f"image_member_until:{user_id}"
    record = session.get(AppConfig, key)
    if record is None:
        session.add(AppConfig(key=key, value=expiry.isoformat()))
    else:
        record.value = expiry.isoformat()


def add_image_membership_days(user_id, days, operator, request_id):
    from services.image_zip_billing import parse_user_id

    user_id = parse_user_id(user_id)
    days = parse_image_days(days)
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{24,32}", request_id):
        raise ValueError("增加请求格式错误，请重新提交。")
    marker = f"image_member_grant:{request_id}"
    try:
        with SessionLocal.begin() as session:
            if _lock_membership_user(session, user_id) is None:
                raise ValueError("没有找到该用户。")
            previous = session.get(AppConfig, marker)
            if previous is not None:
                recorded = json.loads(previous.value)
                if (recorded["user_id"], recorded["days"]) != (str(user_id), days):
                    raise ValueError("该确认请求已用于另一笔操作，请重新提交。")
                return {"user_id": str(user_id), "days": days, **image_membership_status(session, user_id)}
            now = utcnow()
            expiry = max(now, image_expiry(session, user_id) or now) + timedelta(days=days)
            _save_image_expiry(session, user_id, expiry)
            session.add(AppConfig(key=marker, value=json.dumps({
                "user_id": str(user_id), "days": days, "operator": str(operator)[:100],
                "granted_at": now.isoformat(), "expires_at": expiry.isoformat(),
            }, ensure_ascii=False)))
            return {"user_id": str(user_id), "days": days, "image_membership_expires_at": beijing_str(expiry),
                    "image_membership_active": True}
    except IntegrityError as exc:
        raise ValueError("该确认请求已处理，请刷新用户状态。") from exc


def _validate_price(raw):
    amount = wallet.received_amount(raw)
    if amount is None or not Decimal("0.01") <= amount <= Decimal("100000") or amount != amount.quantize(Decimal("0.01")):
        raise ValueError("请输入 0.01–100000 USDT，最多两位小数。")
    return amount


def price(session):
    raw = get_config(session, PRICE_KEY)
    return _validate_price(raw) if raw else None


def save_price(raw):
    from database import set_config

    amount = None if raw.strip() == "关闭" else _validate_price(raw.strip())
    with SessionLocal() as session:
        if amount is not None:
            normal_prices = [Decimal(str(plan["price"])) for plan in get_plans(session) if plan["days"] == DAYS]
            if normal_prices and amount <= max(normal_prices):
                raise ValueError("VIP 月卡价格需要高于普通月卡价格。")
        set_config(session, PRICE_KEY, str(amount) if amount is not None else "")
    return amount


def _upgrade_used(source_id):
    return f"vip_upgrade_used:{source_id}"


def quote(session, user_id, kind, *, source_id=None, now=None):
    amount = price(session)
    if amount is None:
        raise ValueError("VIP 月卡暂未开售，请联系管理员。")
    if kind == "full":
        return amount, None

    now = now or utcnow()
    cutoff = now - UPGRADE_WINDOW
    orders = select(PaymentOrder).where(
        PaymentOrder.user_id == user_id, PaymentOrder.status == "paid", PaymentOrder.days == DAYS,
        ~PaymentOrder.order_id.startswith(VIP_PREFIX, autoescape=True),
        ~PaymentOrder.order_id.startswith(UPGRADE_PREFIX, autoescape=True),
        ((PaymentOrder.paid_at.is_not(None)) & (PaymentOrder.paid_at >= cutoff))
        | ((PaymentOrder.paid_at.is_(None)) & (PaymentOrder.created_at >= cutoff)),
    )
    if source_id is not None:
        orders = orders.where(PaymentOrder.id == source_id)
    candidates = sorted(session.scalars(orders), key=lambda item: item.paid_at or item.created_at, reverse=True)
    for order in candidates:
        if session.get(AppConfig, _upgrade_used(order.id)) is not None:
            continue
        paid = wallet.received_amount(order.amount)
        if paid is not None and paid < amount:
            return (amount - paid).quantize(Decimal("0.01"), rounding=ROUND_UP), order
    raise ValueError("暂无可补差价的订单。普通月卡付款后 72 小时内，每笔订单可升级一次。")


def _product(order):
    return "full" if order.order_id.startswith(VIP_PREFIX) else "upgrade"


def start_order(user_id, kind, channel, shown_price, source_id=None):
    if channel not in wallet.channels():
        raise ValueError("该收款渠道暂未开放。")
    prefix = VIP_PREFIX if kind == "full" else f"{UPGRADE_PREFIX}{source_id}_"
    with SessionLocal.begin() as session:
        if _lock_membership_user(session, user_id) is None:
            raise ValueError("请先发送 /start 注册。")
        amount, source = quote(session, user_id, kind, source_id=source_id)
        if amount != shown_price or (source is not None and source.id != source_id):
            raise ValueError("套餐价格或升级资格已变化，请重新选择。")
        existing = session.scalar(select(PaymentOrder).where(
            PaymentOrder.user_id == user_id, PaymentOrder.order_id.startswith(prefix, autoescape=True),
            PaymentOrder.status == "pending",
        ).order_by(PaymentOrder.id.desc()).limit(1))
        if existing is not None:
            return existing
        order = PaymentOrder(
            order_id=prefix + token_hex(10), user_id=user_id,
            days=DAYS if kind == "full" else 0, amount=f"{amount:.2f}",
            coin="okpay" if channel == "okpay" else "usdt", status="pending",
        )
        session.add(order)
    try:
        url = wallet.wallet_pay_url(channel, order.amount, order.order_id,
                                    "VIP 月卡" if kind == "full" else "普通月卡升级 VIP")
    except Exception:
        with SessionLocal.begin() as session:
            session.execute(update(PaymentOrder).where(
                PaymentOrder.id == order.id, PaymentOrder.status == "pending",
            ).values(status="link_failed"))
        raise
    with SessionLocal.begin() as session:
        session.execute(update(PaymentOrder).where(PaymentOrder.id == order.id).values(pay_url=url))
    return wallet.find_order(user_id, order.order_id)


def credit_order(session, order, raw_amount, txid=""):
    paid = wallet.received_amount(raw_amount)
    if paid is None:
        return None
    expected = Decimal(order.amount)
    if paid < expected:
        changed = session.execute(update(PaymentOrder).where(
            PaymentOrder.id == order.id, PaymentOrder.status.in_(("pending", "timeout", "link_failed")),
        ).values(status="underpaid"))
        if changed.rowcount:
            return f"⚠️ 实付 {paid} USDT，订单应付 {expected} USDT。请联系客服核对。"
        return None
    changed = session.execute(update(PaymentOrder).where(
        PaymentOrder.id == order.id, PaymentOrder.status.not_in(("paid", "review")),
    ).values(status="paid", paid_at=utcnow(), txid=txid[:64] if txid else order.txid))
    if changed.rowcount != 1:
        return None

    user = _lock_membership_user(session, order.user_id)
    if user is None:
        order.status = "review"
        return "⚠️ 已确认收款，用户权益需要人工核对，请联系客服。"
    upgrade = _product(order) == "upgrade"
    if upgrade:
        source_id = int(order.order_id.split("_")[1])
        marker = _upgrade_used(source_id)
        if session.get(AppConfig, marker) is not None:
            order.status = "review"
            return "⚠️ 这笔普通月卡已完成升级，收到的重复付款请联系客服核对。"
        session.add(AppConfig(key=marker, value=order.order_id))

    now = utcnow()
    current = image_expiry(session, user.id) or now
    image_until = max(now + timedelta(days=DAYS), current) if upgrade else max(now, current) + timedelta(days=DAYS)
    _save_image_expiry(session, user.id, image_until)

    normal_until, first = (user.membership_expires_at, False) if upgrade else grant_membership(
        session, user.id, DAYS, payment_id=order.id,
    )
    normal = beijing_str(normal_until) if normal_until else "未开通"
    heading = "VIP 月卡升级成功" if upgrade else "VIP 月卡已到账"
    return (f"✅ <b>{heading}</b>\n\n普通会员到期：{normal}\n"
            f"图片会员到期：{beijing_str(image_until)}\n"
            "图片会员有效期内可不限次数使用图片工具。"
            + (MEMBERSHIP_GROUP_INVITE if first else ""))
