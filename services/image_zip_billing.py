"""Shared credits, packages and transactional reservations for image tools."""
import json
import re
import time
from uuid import uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from database import (
    AppConfig, SessionLocal, User, WashOrder, _lock_membership_user, beijing_str,
    get_config, get_or_create_user, set_config, utcnow,
)


PRICE_KEY = "image_zip_packages"
USE_PREFIX = "image_zip_use:"
RESERVATION_SECONDS = 2 * 60 * 60
RECORD_TYPES = {"buy": "image_zip", "use": "image_zip_use", "adjust": "image_zip_adj"}
DIRECT_PURCHASE = "image_zip_usdt"
USAGE_NAMES = {"split": "图片拆包", "extract": "提取姓名和手机号", "batch": "图片 ZIP 分包",
               "letter": "定制图", "zip_merge": "ZIP 合并"}
_ACTIVE_LONG_USES = set()
MAX_ADJUSTMENT = 100_000


def parse_user_id(value):
    raw = str(value or "").strip()
    if not re.fullmatch(r"[1-9][0-9]{0,18}", raw) or int(raw) >= 2**63:
        raise ValueError("请输入有效的 Telegram 用户 ID。")
    return int(raw)


def parse_adjustment(value):
    raw = str(value or "").strip()
    if not re.fullmatch(r"[+-]?[0-9]{1,6}", raw) or not 1 <= abs(int(raw)) <= MAX_ADJUSTMENT:
        raise ValueError("请输入非零整数，单次最多调整 100,000 次。")
    return int(raw)


def parse_packages(text):
    if text.strip() == "关闭":
        return {}
    packages = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([1-9][0-9]{0,3})\s+([0-9]{1,5})(?:\.([0-9]{1,2}))?", line.strip())
        if match is None:
            raise ValueError("每行写「次数 金额」，例如 5 10.50。金额最多两位小数。")
        count = int(match[1])
        cents = int(match[2]) * 100 + int((match[3] or "").ljust(2, "0"))
        if not cents or count in packages:
            raise ValueError("金额必须大于 0，套餐次数不能重复。")
        packages[count] = cents
    if not 1 <= len(packages) <= 12:
        raise ValueError("请设置 1 到 12 个套餐，或发送「关闭」。")
    return packages


def _packages(session):
    return {int(count): int(cents) for count, cents in json.loads(get_config(session, PRICE_KEY, "{}")).items()}


def get_packages():
    with SessionLocal() as session:
        return _packages(session)


def save_packages(packages):
    with SessionLocal() as session:
        set_config(session, PRICE_KEY, json.dumps(packages))


def account(user_id, username=None, first_name=None):
    with SessionLocal() as session:
        user = (get_or_create_user(session, user_id, username or "", first_name or "")
                if username is not None else session.get(User, user_id))
        return (user.image_zip_credits, user.wash_balance) if user else (0, 0.0)


def access(user_id, username=None, first_name=None):
    from services.vip_membership import image_expiry

    with SessionLocal() as session:
        user = (get_or_create_user(session, user_id, username or "", first_name or "")
                if username is not None else session.get(User, user_id))
        return (user.image_zip_credits, image_expiry(session, user_id)) if user else (0, None)


def buy_package(user_id, count, cents, quote):
    try:
        with SessionLocal.begin() as session:
            if _packages(session).get(count) != cents:
                raise ValueError("套餐价格已更新，请重新选择。")
            session.add(AppConfig(key=f"image_zip_buy:{quote}", value=str(user_id)))
            session.flush()
            amount = cents / 100
            changed = session.execute(update(User).where(
                User.id == user_id, User.wash_balance >= amount, User.image_zip_credits <= 2_000_000_000 - count,
            ).values(wash_balance=User.wash_balance - amount, image_zip_credits=User.image_zip_credits + count))
            if changed.rowcount != 1:
                raise ValueError("洗数据余额不足，或次数余额已达到上限。")
            session.add(WashOrder(user_id=user_id, filename=f"图片处理套餐（{count} 次）",
                                  row_count=count, cost=amount, type=RECORD_TYPES["buy"]))
            return session.execute(select(User.image_zip_credits, User.wash_balance).where(User.id == user_id)).one()
    except IntegrityError as exc:
        raise ValueError("该购买请求已处理，请查看剩余次数。") from exc


def reserve_use(user_id, action="image"):
    with SessionLocal.begin() as session:
        return _reserve_use(session, user_id, action)


def reserve_processing(user_id, action):
    from services.vip_membership import image_expiry

    with SessionLocal.begin() as session:
        _lock_membership_user(session, user_id)
        expiry = image_expiry(session, user_id)
        if expiry and expiry > utcnow():
            return None
        return _reserve_use(session, user_id, action)


def _reserve_use(session, user_id, action):
    deadline = int(time.time()) + RESERVATION_SECONDS
    key = f"{USE_PREFIX}{deadline:010d}:{uuid4().hex}"
    changed = session.execute(update(User).where(User.id == user_id, User.image_zip_credits > 0)
                              .values(image_zip_credits=User.image_zip_credits - 1))
    if changed.rowcount != 1:
        raise ValueError("图片会员未生效且无剩余次数。请开通 VIP 月卡。")
    session.add(AppConfig(key=key, value=f"{user_id}:{action}"))
    return key


def settle_use(key, delivered):
    with SessionLocal.begin() as session:
        return _settle(session, key, delivered)


def record_unlimited_use(user_id, action):
    with SessionLocal.begin() as session:
        session.add(WashOrder(user_id=user_id, filename=USAGE_NAMES[action], row_count=0,
                              cost=0, type=RECORD_TYPES["use"]))


def _settle(session, key, delivered):
    reservation = session.scalar(select(AppConfig.value).where(AppConfig.key == key))
    if not reservation or session.execute(delete(AppConfig).where(AppConfig.key == key)).rowcount != 1:
        return False
    owner, _, action = reservation.partition(":")
    if not delivered:
        session.execute(update(User).where(User.id == int(owner)).values(image_zip_credits=User.image_zip_credits + 1))
    else:
        name = USAGE_NAMES.get(action, "图片处理")
        session.add(WashOrder(user_id=int(owner), filename=name, row_count=-1, cost=0, type=RECORD_TYPES["use"]))
    return True


def adjust_credits(user_id, delta, operator, note, request_id):
    user_id = parse_user_id(user_id)
    delta = parse_adjustment(delta)
    if not re.fullmatch(r"[a-f0-9]{24,32}", request_id):
        raise ValueError("调整请求已过期，请重新提交。")
    details = f"管理员 {operator[:64]}" + (f" · {note.strip()[:100]}" if note.strip() else "")
    try:
        with SessionLocal.begin() as session:
            session.add(AppConfig(key=f"image_zip_adjust:{request_id}", value=str(user_id)))
            session.flush()
            next_credits = User.image_zip_credits + delta
            changed = session.execute(update(User).where(
                User.id == user_id, next_credits.between(0, 2_000_000_000),
            ).values(image_zip_credits=next_credits))
            if changed.rowcount != 1:
                if session.get(User, user_id) is None:
                    raise ValueError("没有找到该用户。")
                raise ValueError("扣减不能超过当前剩余次数，或增加后超过次数上限。")
            session.add(WashOrder(user_id=user_id, filename=details, row_count=delta, cost=0,
                                  type=RECORD_TYPES["adjust"]))
            return session.scalar(select(User.image_zip_credits).where(User.id == user_id))
    except IntegrityError as exc:
        raise ValueError("这次调整已经处理，请刷新记录。") from exc


def credit_history(user_id, kind="", before=None, limit=20, *, include_adjustments=True):
    from services.vip_membership import image_membership_status

    user_id = parse_user_id(user_id)
    available = RECORD_TYPES if include_adjustments else {key: RECORD_TYPES[key] for key in ("buy", "use")}
    if kind and kind not in available:
        raise ValueError("记录类型不正确。")
    with SessionLocal() as session:
        user = session.get(User, user_id)
        if user is None:
            raise ValueError("没有找到该用户。")
        types = (available[kind],) if kind else tuple(available.values())
        if not kind or kind == "buy":
            types += (DIRECT_PURCHASE,)
        stmt = select(WashOrder).where(WashOrder.user_id == user_id, WashOrder.type.in_(types))
        if before is not None:
            stmt = stmt.where(WashOrder.id < before)
        rows = list(session.scalars(stmt.order_by(WashOrder.id.desc()).limit(limit + 1)))
        records = []
        labels = {RECORD_TYPES["buy"]: "购买", DIRECT_PURCHASE: "购买",
                  RECORD_TYPES["use"]: "使用", RECORD_TYPES["adjust"]: "手动调整"}
        for row in rows[:limit]:
            delta = row.row_count
            if row.type == RECORD_TYPES["buy"] and not delta:
                legacy = re.search(r"（([0-9]+) 次）", row.filename or "")
                delta = int(legacy[1]) if legacy else None
            records.append({"id": str(row.id), "time": beijing_str(row.created_at), "type": labels[row.type],
                            "delta": delta, "amount": row.cost if row.type in (RECORD_TYPES["buy"], DIRECT_PURCHASE) else None,
                            "detail": row.filename})
        return {"user_id": str(user_id), "username": user.username, "name": user.first_name,
                "credits": user.image_zip_credits, "records": records,
                **image_membership_status(session, user_id),
                "next_before": str(rows[limit - 1].id) if len(rows) > limit else None}


def track_active_use(key):
    if key:
        _ACTIVE_LONG_USES.add(key)


def release_active_use(key):
    _ACTIVE_LONG_USES.discard(key)


def refund_abandoned_uses():
    cutoff = f"{USE_PREFIX}{int(time.time()):010d}:"
    with SessionLocal.begin() as session:
        keys = list(session.scalars(select(AppConfig.key).where(
            AppConfig.key.startswith(USE_PREFIX, autoescape=True), AppConfig.key < cutoff,
        )))
        return sum(_settle(session, key, False) for key in keys if key not in _ACTIVE_LONG_USES)
