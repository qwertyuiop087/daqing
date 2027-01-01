"""网页后台共享核心：配置读取/校验/写入。

机器人内置 webapp（aiohttp）与独立的 webadmin（FastAPI）共用本模块，
保证两边校验规则与存取格式完全一致。
"""
import json
import math

import database
from utils.lottery import parse_prizes_input, parse_redeem_input


def parse_plans_input(text: str) -> list[dict]:
    """解析套餐输入：天数:价格,天数:价格；兼容 JSON 数组。格式错误抛 ValueError。"""
    text = (text or "").strip()
    if text.startswith("["):
        try:
            data = json.loads(text)
            plans = [
                {"days": int(p["days"]), "price": float(p["price"])}
                for p in data
            ]
        except Exception:
            raise ValueError("套餐 JSON 格式错误")
    else:
        plans = []
        for item in text.split(","):
            item = item.strip()
            if not item:
                continue
            parts = item.split(":")
            if len(parts) != 2:
                raise ValueError(f"「{item}」格式错误，应为 天数:价格")
            try:
                days = int(parts[0].strip())
                price = float(parts[1].strip())
            except ValueError:
                raise ValueError(f"「{item}」数值不是数字")
            if days < 1 or price <= 0 or not math.isfinite(price):
                raise ValueError(f"「{item}」天数需≥1、价格需>0")
            plans.append({"days": days, "price": price})
    if not plans:
        raise ValueError("至少一个套餐")
    return plans


def parse_wash_prices_input(text: str) -> list[dict]:
    """解析洗数据阶梯定价：行数:单价,行数:单价；兼容 JSON 数组。格式错误抛 ValueError。"""
    text = (text or "").strip()
    if text.startswith("["):
        try:
            data = json.loads(text)
            prices = [
                {"min_rows": int(p["min_rows"]), "price_per_row": float(p["price_per_row"])}
                for p in data
            ]
        except Exception:
            raise ValueError("阶梯定价 JSON 格式错误")
    else:
        prices = []
        for item in text.split(","):
            item = item.strip()
            if not item:
                continue
            parts = item.split(":")
            if len(parts) != 2:
                raise ValueError(f"「{item}」格式错误，应为 行数:单价")
            try:
                min_rows = int(parts[0].strip())
                price = float(parts[1].strip())
            except ValueError:
                raise ValueError(f"「{item}」数值不是数字")
            if min_rows < 0 or price <= 0 or not math.isfinite(price):
                raise ValueError(f"「{item}」行数需≥0、单价需>0")
            prices.append({"min_rows": min_rows, "price_per_row": price})
    if not prices:
        raise ValueError("至少一个档位")
    return prices


def _plans_to_text(plans: list[dict]) -> str:
    """套餐 → 「天数:价格」文本（与后台输入格式一致）。"""
    return ",".join(f"{int(p['days'])}:{float(p['price']):g}" for p in plans)


def parse_wash_svc_prices_input(text: str) -> dict:
    """解析「类型:单价」文本，例如 ZFB:50,男女:35,DZ:100。格式错误抛 ValueError。"""
    result: dict = {}
    for item in (text or "").replace("，", ",").split(","):
        item = item.strip()
        if not item:
            continue
        sep = ":" if ":" in item else ("：" if "：" in item else "")
        if not sep:
            raise ValueError(f"「{item}」格式错误，应为 类型:单价")
        k, _, v = item.partition(sep)
        k = k.strip()
        try:
            price = float(v.strip())
        except ValueError:
            raise ValueError(f"「{item}」单价不是数字")
        if not math.isfinite(price) or price < 0:
            raise ValueError(f"「{item}」单价需为 ≥ 0 的数字")
        result[k] = price
    if not result:
        raise ValueError("至少要填一个类型的单价")
    return result


def _wash_svc_prices_to_text(prices: dict) -> str:
    """类型单价 → 「类型:单价」文本（与后台输入格式一致）。"""
    return ",".join(f"{k}:{float(v):g}" for k, v in (prices or {}).items())


def _wash_prices_to_text(prices: list[dict]) -> str:
    """阶梯定价 → 「行数:单价」文本（与后台输入格式一致）。"""
    return ",".join(f"{int(p['min_rows'])}:{float(p['price_per_row']):g}" for p in prices)


_PRIZE_TYPE_LABEL = {"days": "天", "wash_balance": "余额", "ticket": "高级券"}


def _prizes_to_text(prizes: list[dict]) -> str:
    """奖品池 → 「类型:数值:概率」文本（与网页后台输入格式一致）。"""
    parts = []
    for p in prizes:
        t = _PRIZE_TYPE_LABEL.get(p["type"], p["type"])
        v = int(p["value"]) if p["type"] in ("days", "ticket") else f"{float(p['value']):g}"
        parts.append(f"{t}:{v}:{float(p['prob']):g}")
    return ",".join(parts)


def _redeem_to_text(items: list[dict]) -> str:
    """兑换价目表 → 「券数:类型:数值」文本（与网页后台输入格式一致）。"""
    parts = []
    for it in items:
        t = _PRIZE_TYPE_LABEL.get(it["type"], it["type"])
        v = int(it["value"]) if it["type"] == "days" else f"{float(it['value']):g}"
        parts.append(f"{int(it['cost'])}:{t}:{v}")
    return ",".join(parts)


def get_all_config(session) -> dict:
    return {
        "lottery_prizes": _prizes_to_text(database.get_lottery_prizes(session)),
        "lottery_premium_prizes": _prizes_to_text(database.get_lottery_premium_prizes(session)),
        "lottery_redeem": _redeem_to_text(database.get_lottery_redeem(session)),
        "plans": _plans_to_text(database.get_plans(session)),
        "wash_prices": _wash_prices_to_text(database.get_wash_prices(session)),
        "wash_svc_prices": _wash_svc_prices_to_text(
            database.get_wash_svc_prices(session)
        ),
        "wash_price_floor": database.get_wash_price_floor(session),
        "wash_quota": database.get_wash_quota(session),
        # 苹果 iMessage 预撞库总开关：1 开启（只把苹果号送群洗）/ 0 关闭（整批送群洗）
        "im_prewash": database.get_config(session, "im_prewash", "1") or "1",
        # 洗好的苹果自动入库（群里判定成苹果的号写进本地号码库）
        "im_autosave": database.get_config(session, "im_autosave", "1") or "1",
        "usdt_rate": database.get_config(session, "usdt_rate", ""),
        "welcome_text": database.get_config(session, "welcome_text", database.DEFAULT_WELCOME_TEXT),
        "lottery_notify_template": database.get_lottery_notify_template(session),
        # 邀请返佣
        "referral_enabled": database.get_config(session, "referral_enabled", "1"),
        "referral_wash_rate": database.get_config(
            session, "referral_wash_rate", str(database.DEFAULT_REFERRAL_WASH_RATE)
        ),
        "referral_member_rate": database.get_config(
            session, "referral_member_rate", str(database.DEFAULT_REFERRAL_MEMBER_RATE)
        ),
        # OKPay 收款（商户号 / 密钥 / 回调地址）
        "okpay_shop_id": database.get_config(session, "okpay_shop_id", ""),
        # 密钥只回掩码，避免明文下发到浏览器/日志；前端留空表示"不修改"
        "okpay_token": "******" if database.get_config(session, "okpay_token", "") else "",
        "okpay_callback_url": database.get_config(session, "okpay_callback_url", ""),
    }


def save_config(session, key: str, value: str) -> None:
    """写入配置项。格式错误抛 ValueError。"""
    if key in ("lottery_prizes", "lottery_premium_prizes"):
        prizes, err = parse_prizes_input(value)
        if err:
            raise ValueError(err)
        if key == "lottery_prizes":
            database.set_lottery_prizes(session, prizes)
        else:
            database.set_lottery_premium_prizes(session, prizes)
    elif key == "lottery_redeem":
        items, err = parse_redeem_input(value)
        if err:
            raise ValueError(err)
        database.set_lottery_redeem(session, items)
    elif key == "plans":
        database.set_plans(session, parse_plans_input(value))
    elif key == "wash_prices":
        database.set_wash_prices(session, parse_wash_prices_input(value))
    elif key == "wash_svc_prices":
        database.set_wash_svc_prices(session, parse_wash_svc_prices_input(value))
    elif key == "wash_price_floor":
        try:
            v = float(value)
        except ValueError:
            raise ValueError("价格下限不是数字")
        if not math.isfinite(v) or v <= 0:
            raise ValueError("价格下限需为大于 0 的有限数字")
        database.set_wash_price_floor(session, v)
    elif key == "wash_quota":
        if not value.strip().isdigit():
            raise ValueError("配额需为非负整数")
        database.set_wash_quota(session, int(value))
    elif key in ("im_prewash", "im_autosave"):
        val = value.strip()
        # 留空 = 恢复默认（开启），避免管理员清空输入框时把功能静默关掉
        if not val:
            database.set_config(session, key, "")
        else:
            database.set_config(
                session, key, "1" if val in ("1", "true", "on", "是", "开") else "0"
            )
    elif key == "usdt_rate":
        value = value.strip()
        if value:
            try:
                rate = float(value)
            except ValueError:
                raise ValueError("汇率不是数字")
            if not math.isfinite(rate) or rate <= 0:
                raise ValueError("汇率需为大于 0 的有限数字")
            database.set_usdt_rate(session, rate)
        else:
            database.set_config(session, "usdt_rate", "")
    elif key == "welcome_text":
        database.set_config(session, "welcome_text", value)
        # 网页编辑不带消息实体（emoji/加粗），清掉 entities，机器人会按 HTML 渲染
        database.set_config(session, "welcome_entities", "")
    elif key in ("referral_wash_rate", "referral_member_rate"):
        v = value.strip().rstrip("%")
        try:
            rate = float(v)
        except ValueError:
            raise ValueError("返佣比例不是数字")
        if not math.isfinite(rate) or rate < 0 or rate > 100:
            raise ValueError("返佣比例需在 0 ~ 100 之间")
        database.set_config(session, key, f"{rate:g}")
    elif key == "referral_enabled":
        database.set_config(session, "referral_enabled", "1" if value.strip() in ("1", "true", "on", "是") else "0")
    elif key in ("okpay_shop_id", "okpay_token", "okpay_callback_url"):
        val = value.strip()
        if key == "okpay_shop_id" and val and not val.isdigit():
            raise ValueError("商户号需为纯数字")
        if key == "okpay_token" and val and len(val) < 8:
            raise ValueError("密钥看起来太短，请检查是否复制完整")
        if key == "okpay_callback_url" and val and not val.startswith(("http://", "https://")):
            raise ValueError("回调地址需以 http:// 或 https:// 开头")
        database.set_config(session, key, val)
    elif key == "lottery_notify_template":
        if not value.strip():
            raise ValueError("模板不能为空")
        database.set_lottery_notify_template(session, value)
    else:
        raise ValueError("未知配置项")


def reset_config(session, key: str) -> None:
    """恢复某项配置为默认值。未知配置项抛 ValueError。"""
    if key == "lottery_prizes":
        database.set_lottery_prizes(session, database.DEFAULT_LOTTERY_PRIZES)
    elif key == "lottery_premium_prizes":
        database.set_lottery_premium_prizes(session, database.DEFAULT_LOTTERY_PREMIUM_PRIZES)
    elif key == "lottery_redeem":
        database.set_lottery_redeem(session, database.DEFAULT_LOTTERY_REDEEM)
    elif key == "plans":
        database.set_plans(session, json.loads(database.DEFAULT_PLANS))
    elif key == "wash_prices":
        database.set_wash_prices(session, database.DEFAULT_WASH_PRICES)
    elif key == "wash_svc_prices":
        database.set_wash_svc_prices(session, dict(database.DEFAULT_WASH_SVC_PRICES))
    elif key == "wash_price_floor":
        database.set_wash_price_floor(session, database.DEFAULT_WASH_PRICE_FLOOR)
    elif key == "wash_quota":
        database.set_wash_quota(session, 0)
    elif key == "im_prewash":
        database.set_config(session, "im_prewash", "")
    elif key == "im_autosave":
        database.set_config(session, "im_autosave", "")
    elif key == "usdt_rate":
        database.set_config(session, "usdt_rate", "")
    elif key == "welcome_text":
        database.set_config(session, "welcome_text", "")
        database.set_config(session, "welcome_entities", "")
    elif key == "lottery_notify_template":
        database.set_lottery_notify_template(session, database.DEFAULT_LOTTERY_NOTIFY_TEMPLATE)
    else:
        raise ValueError("未知配置项")


def get_stats(session) -> dict:
    """概览统计 + 最近抽奖记录。"""
    from sqlalchemy import func, select

    total_users = session.scalar(select(func.count()).select_from(database.User)) or 0
    members = session.scalar(
        select(func.count()).select_from(database.User).where(
            database.User.membership_expires_at > database.utcnow()
        )
    ) or 0
    lottery = database.get_lottery_stats(session)
    charged, pending = database.get_washed_breakdown(session)
    records = database.get_lottery_records(session, 50)
    rec_list = [
        {
            "time": database.beijing_str(r.created_at),
            "user": r.username or str(r.user_id),
            "source": r.source,
            "prize": r.prize_label,
        }
        for r in records
    ]
    return {
        "total_users": int(total_users),
        "members": int(members),
        "lottery_total": lottery["total"],
        "lottery_today": lottery["today"],
        "washed_charged": int(charged),
        "washed_pending": int(pending),
        "records": rec_list,
    }


# ---------------- 成员管理（网页后台） ----------------

def get_wash_orders(session, limit: int = 100, type_filter: str = "", q: str = "") -> dict:
    """洗数据账单：最近 N 条流水 + 汇总（供网页后台展示）。

    历史数据里扣费有正有负（自动洗数据记正数、后台手动扣费记负数），
    因此汇总一律按「绝对值」统计，展示口径统一：
    充值（钱进来）、抽奖发放（钱以奖品形式进来）、扣费（钱扣掉）、
    退款（钱退回）、剩余余额（还在用户账上）。
    行金额按类型带符号：充值/退款/抽奖发放为正，扣费为负。

    type_filter：只看某一类流水（recharge/deduct/refund/lottery/image_zip，空为全部）
    q：按用户 ID / 用户名 / 昵称 / 文件名 搜索
    """
    from sqlalchemy import func, or_, select

    query = select(database.WashOrder).where(
        database.WashOrder.type.not_in(("image_zip_use", "image_zip_adj", "image_zip_usdt"))
    ).order_by(database.WashOrder.id.desc())

    tf = (type_filter or "").strip()
    if tf in ("recharge", "deduct", "refund", "lottery", "image_zip"):
        query = query.where(database.WashOrder.type == tf)

    qs = (q or "").strip()
    if qs:
        like = f"%{qs}%"
        conds = [database.WashOrder.filename.ilike(like)]
        if qs.isdigit():
            conds.append(database.WashOrder.user_id == int(qs))
        matched_ids = list(
            session.scalars(
                select(database.User.id).where(
                    or_(
                        database.User.username.ilike(like),
                        database.User.first_name.ilike(like),
                    )
                )
            )
        )
        if matched_ids:
            conds.append(database.WashOrder.user_id.in_(matched_ids))
        query = query.where(or_(*conds))

    rows = list(session.scalars(query.limit(limit)))
    user_cache: dict[int, database.User] = {}
    items = []
    for o in rows:
        user = user_cache.get(o.user_id)
        if user is None and o.user_id:
            user = session.get(database.User, o.user_id)
            user_cache[o.user_id] = user
        if user:
            name = ("@" + user.username) if user.username else (user.first_name or "")
            balance = round(float(user.wash_balance or 0), 4)
        else:
            name = ""
            balance = 0.0
        raw_cost = round(float(o.cost or 0), 4)
        otype = o.type or ""
        # 展示符号：扣费一律显示为负，其余为正
        signed = -abs(raw_cost) if otype in {"deduct", "image_zip"} else abs(raw_cost)
        items.append(
            {
                "id": o.id,
                "user_id": o.user_id,
                "user": name,
                "type": otype,
                "filename": o.filename or "",
                "row_count": int(o.row_count or 0),
                "cost": signed,
                "balance": balance,
                "time": database.beijing_str(o.created_at),
            }
        )

    def _sum_abs(*types: str) -> float:
        total = session.scalar(
            select(func.coalesce(func.sum(func.abs(database.WashOrder.cost)), 0)).where(
                database.WashOrder.type.in_(types)
            )
        ) or 0
        return round(float(total), 4)

    total_recharge = _sum_abs("recharge")
    total_deduct = _sum_abs("deduct", "image_zip")
    total_refund = _sum_abs("refund")
    total_lottery = _sum_abs("lottery")
    total_balance = session.scalar(
        select(func.coalesce(func.sum(database.User.wash_balance), 0))
    ) or 0
    return {
        "items": items,
        "count": len(items),
        "type_filter": tf,
        "q": qs,
        "total_recharge": total_recharge,
        "total_deduct": total_deduct,
        "total_refund": total_refund,
        "total_lottery": total_lottery,
        "total_balance": round(float(total_balance), 4),
        # 账目校验：充值 + 抽奖 + 退款 − 扣费，正常等于用户余额合计
        # 退款已经退给用户（钱不在账上），所以是减项；写成加项会让
        # 校验差额凭空多出两倍退款额，把真实资金缺口掩盖掉。
        "balance_check": round(
            float(total_recharge + total_lottery - total_deduct - total_refund), 4
        ),
    }


MEMBER_FILTERS = {
    "all": "全部成员",
    "ordinary": "普通会员有效",
    "image": "图片会员有效",
    "expired": "会员已过期",
}


def _member_query(q, membership="all"):
    from sqlalchemy import String, cast, literal, or_, select

    if membership not in MEMBER_FILTERS:
        raise ValueError("未知的会员筛选条件。")

    user = database.User
    query = select(user)
    term = (q or "").strip().lstrip("@")[:100]
    if term.isascii() and term.isdigit() and int(term) < 2**63:
        query = query.where(user.id == int(term))
    elif term:
        query = query.where(or_(user.username.icontains(term, autoescape=True),
                               user.first_name.icontains(term, autoescape=True),
                               user.note.icontains(term, autoescape=True)))
    if membership == "all":
        return query

    now = database.utcnow()
    ordinary = user.membership_expires_at
    if membership == "ordinary":
        return query.where(ordinary > now)

    config = database.AppConfig
    image_record = select(config.key).where(
        config.key == literal("image_member_until:") + cast(user.id, String),
        config.value.like("____-__-__T__:__:__%"),
    )
    image_active = image_record.where(config.value > now.isoformat()).exists()
    if membership == "image":
        return query.where(image_active)

    image_expired = image_record.where(config.value <= now.isoformat()).exists()
    return query.where(or_(ordinary.is_(None), ordinary <= now), ~image_active,
                       or_(ordinary <= now, image_expired))


def _member_rows(session, users):
    from datetime import datetime
    from sqlalchemy import select

    if not users:
        return []
    prefix = "image_member_until:"
    expiries = dict(session.execute(select(database.AppConfig.key, database.AppConfig.value).where(
        database.AppConfig.key.in_([prefix + str(user.id) for user in users])
    )).all())
    now = database.utcnow()
    rows = []
    for user in users:
        raw = expiries.get(prefix + str(user.id))
        try:
            picture = datetime.fromisoformat(raw) if raw else None
            if picture is not None and picture.tzinfo is not None:
                picture = None
        except ValueError:
            picture = None
        ordinary = user.membership_expires_at
        active = bool(ordinary and ordinary > now)
        rows.append({
            "id": user.id,
            "id_text": str(user.id),
            "username": user.username or "",
            "first_name": user.first_name or "",
            "member_text": f"{database.remaining_days(user)} 天" if active else "已过期" if ordinary else "未开通",
            "expires": database.beijing_str(ordinary) if ordinary else "",
            "image_membership_active": bool(picture and picture > now),
            "image_membership_expires_at": database.beijing_str(picture) if picture else "",
            "image_zip_credits": int(user.image_zip_credits or 0),
            "registered_at": database.beijing_str(user.registered_at) if user.registered_at else "",
            "inviter_id": str(user.inviter_id) if user.inviter_id else "",
            "wash_balance": round(user.wash_balance or 0, 4),
            "cash_balance": round(user.cash_balance or 0, 4),
            "lottery_tickets": int(user.lottery_tickets or 0),
            "note": user.note or "",
        })
    return rows


def search_members(session, q: str = "", limit: int = 100) -> list[dict]:
    query = _member_query(q).order_by(database.User.registered_at.desc(), database.User.id.desc())
    return _member_rows(session, list(session.scalars(query.limit(limit))))


def member_page(session, q="", page=1, size=20, *, membership="all"):
    from sqlalchemy import func, select

    query = _member_query(q, membership)
    total = session.scalar(select(func.count()).select_from(query.subquery()))
    pages = max(1, (total + size - 1) // size)
    page = min(max(1, page), pages)
    query = query.order_by(database.User.registered_at.desc(), database.User.id.desc())
    users = list(session.scalars(query.offset((page - 1) * size).limit(size)))
    return {"items": _member_rows(session, users), "total": total, "page": page, "pages": pages}


def iter_members(session, q="", *, membership="all"):
    query = _member_query(q, membership).order_by(database.User.registered_at.desc(), database.User.id.desc())
    for users in session.scalars(query.execution_options(yield_per=200)).partitions():
        yield from _member_rows(session, users)


def adjust_member(
    session,
    user_id: int,
    days_delta: int = 0,
    balance_delta: float = 0.0,
    cash_delta: float = 0.0,
    note: str | None = None,
) -> dict:
    """调整用户会员天数 / 洗数据余额 / 用户余额，并可顺带写备注。

    正数增加、负数扣减；note 传 None 表示不动备注，传空字符串表示清空备注。
    天数扣到 0 以下按到期处理；余额扣减时不足会抛 ValueError。
    洗数据余额变动写 WashOrder 账单；用户余额变动写 CashTransaction 流水。
    返回调整后的用户状态。
    """
    user = session.get(database.User, user_id)
    if user is None:
        raise ValueError("用户不存在")

    # 拒绝 NaN / Infinity 与离谱数值，防止余额被永久损坏
    import math as _math
    if not _math.isfinite(float(days_delta)) or not _math.isfinite(float(balance_delta)):
        raise ValueError("调整数值格式错误")
    if not _math.isfinite(float(cash_delta)):
        raise ValueError("调整数值格式错误")
    if abs(days_delta) > 365000 or abs(balance_delta) > 1e9 or abs(cash_delta) > 1e9:
        raise ValueError("调整数值超出允许范围")

    changed = []
    if days_delta:
        if days_delta > 0:
            database.add_user_days(session, user, days_delta)
            changed.append(f"会员 +{days_delta} 天")
        else:
            database.deduct_user_days(session, user, -days_delta)
            changed.append(f"会员 -{-days_delta} 天")
    if balance_delta:
        if balance_delta > 0:
            database.add_wash_balance(session, user_id, balance_delta)
            session.add(
                database.WashOrder(
                    user_id=user_id,
                    filename="网页后台手动充值",
                    row_count=0,
                    cost=balance_delta,
                    type="recharge",
                )
            )
            changed.append(f"余额 +¥{balance_delta:.4f}")
        else:
            if not database.deduct_wash_balance(session, user_id, -balance_delta):
                raise ValueError("洗数据余额不足，无法扣减")
            session.add(
                database.WashOrder(
                    user_id=user_id,
                    filename="网页后台手动扣费",
                    row_count=0,
                    cost=balance_delta,
                    type="deduct",
                )
            )
            changed.append(f"余额 -¥{-balance_delta:.4f}")
        session.commit()

    if cash_delta:
        # 用户余额（可提现）：加钱走 add_cash_balance（自动记流水），
        # 扣钱用条件更新保证不会扣成负数
        if cash_delta > 0:
            database.add_cash_balance(
                session, user_id, cash_delta, "manual", "网页后台手动增加"
            )
            changed.append(f"用户余额 +¥{cash_delta:.4f}")
        else:
            from sqlalchemy import update as _update

            need = -cash_delta
            res = session.execute(
                _update(database.User)
                .where(
                    database.User.id == user_id,
                    database.func_coalesce(database.User.cash_balance) >= need,
                )
                .values(
                    cash_balance=database.func_coalesce(database.User.cash_balance) + cash_delta
                )
            )
            if res.rowcount != 1:
                session.rollback()
                raise ValueError("用户余额不足，无法扣减")
            session.add(
                database.CashTransaction(
                    user_id=user_id,
                    amount=round(cash_delta, 4),
                    kind="manual",
                    note="网页后台手动扣减",
                )
            )
            session.commit()
            changed.append(f"用户余额 -¥{need:.4f}")

    # 备注：None = 不动，'' = 清空，其它 = 覆盖（超长截断，避免把库写爆）
    if note is not None:
        clean_note = str(note).strip()[:255]
        if clean_note != (user.note or ""):
            user.note = clean_note
            session.commit()
            changed.append("备注：" + (clean_note or "（已清空）"))

    now = database.utcnow()
    if user.membership_expires_at and user.membership_expires_at > now:
        member_text = f"{database.remaining_days(user)} 天"
        expires = database.beijing_str(user.membership_expires_at)
    else:
        member_text = "无会员"
        expires = ""
    return {
        "id": user.id,
        "member_text": member_text,
        "expires": expires,
        "wash_balance": round(user.wash_balance or 0, 4),
        "cash_balance": round(user.cash_balance or 0, 4),
        "note": user.note or "",
        "changed": changed,
    }


# ---------------- 网站设置（落地页内容可后台配置） ----------------

SITE_FIELDS = {
    "site_title", "brand", "hero_highlight", "hero_subtitle",
    "accent", "contact1", "contact2", "contact1_label", "contact2_label", "bot_link",
    "mock_name", "mock_status", "mock_chip1", "mock_chip2",
    "toast_prefix", "toast_footer",
    "footer_text", "footer_note",
    "logo_icon", "logo_suffix",
}

DEFAULT_SITE_CONFIG = {
    "site_title": "错落雨分包机器人 · CUOLUOYU",
    "brand": "错落雨",
    "hero_highlight": "错落雨分包机器人",
    "hero_subtitle": "文件切割、单转双排、号码去重、空号检测、催收分包、洗数据…… 上传即处理，结果秒回。内置抽奖系统与会员体系，运营一步到位。",
    "accent": "#3b82f6",
    "contact1": "@mmmmg",
    "contact2": "@kefu686",
    "contact1_label": "错落雨",
    "contact2_label": "客服",
    "bot_link": "https://t.me/sechou_bot",
    "mock_name": "错落雨分包机器人",
    "mock_status": "● 在线 · 秒级响应",
    "mock_chip1": "转盘抽奖",
    "mock_chip2": "秒级处理",
    "toast_prefix": "抽中",
    "toast_footer": "刚刚 · 错落雨分包机器人",
    "footer_text": "© 2026 错落雨分包机器人 · CUOLUOYU",
    "footer_note": "本页面为功能演示，奖品概率与套餐以机器人内实际配置为准。",
    "logo_icon": "🃏",
    "logo_suffix": " CUOLUOYU",
}

# 品牌改名迁移表：旧默认值 -> 新默认值。
# 仅在数据库里存的仍是「旧默认值」时才替换；用户自己改过的值一律不动。
_BRAND_RENAMES = {
    "site_title": ("大晴分包机器人 · DQFB", "错落雨分包机器人 · CUOLUOYU"),
    "brand": ("大晴分包", "错落雨"),
    "hero_highlight": ("大晴分包机器人", "错落雨分包机器人"),
    "contact1_label": ("大晴", "错落雨"),
    "mock_name": ("大晴分包机器人", "错落雨分包机器人"),
    "toast_footer": ("刚刚 · 大晴分包机器人", "刚刚 · 错落雨分包机器人"),
    "footer_text": ("© 2026 大晴分包机器人 · DQFB", "© 2026 错落雨分包机器人 · CUOLUOYU"),
    "logo_suffix": (" DQFB", " CUOLUOYU"),
}


def get_site_config(session) -> dict:
    """读取网站配置（带默认值）。"""
    cfg = dict(DEFAULT_SITE_CONFIG)
    raw = database.get_config(session, "site_config", "")
    if raw:
        try:
            data = json.loads(raw)
            for k in SITE_FIELDS:
                if k in data:
                    cfg[k] = data[k]
        except Exception:
            pass
    # 品牌改名迁移：只有仍是旧默认值的字段才替换，用户自定义过的保持不动
    renamed = False
    for k, (old, new) in _BRAND_RENAMES.items():
        if k in cfg and cfg[k] == old:
            cfg[k] = new
            renamed = True
    if renamed:
        try:
            database.set_config(session, "site_config", json.dumps(cfg, ensure_ascii=False))
        except Exception:
            pass
    return cfg


def set_site_config(session, updates: dict) -> dict:
    """保存网站配置。只接受白名单字段，返回保存后的完整配置。"""
    import json as _json
    cfg = dict(DEFAULT_SITE_CONFIG)
    raw = database.get_config(session, "site_config", "")
    if raw:
        try:
            cfg.update(_json.loads(raw))
        except Exception:
            pass
    for k, v in (updates or {}).items():
        if k not in SITE_FIELDS:
            raise ValueError(f"未知字段：{k}")
        cfg[k] = v
    database.set_config(session, "site_config", _json.dumps(cfg, ensure_ascii=False))
    return cfg
