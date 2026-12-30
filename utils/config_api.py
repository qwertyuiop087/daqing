"""网页后台共享核心：配置读取/校验/写入。

机器人内置后台和独立后台都使用这套配置与成员管理逻辑。
"""
import json
import math

import database


def get_all_config(session) -> dict:
    return {
        "usdt_rate": database.get_config(session, "usdt_rate", ""),
        "welcome_text": database.get_config(session, "welcome_text", database.DEFAULT_WELCOME_TEXT),
        # OKPay 收款（商户号 / 密钥 / 回调地址）
        "okpay_shop_id": database.get_config(session, "okpay_shop_id", ""),
        # 密钥只回掩码，避免明文下发到浏览器/日志；前端留空表示"不修改"
        "okpay_token": "******" if database.get_config(session, "okpay_token", "") else "",
        "okpay_callback_url": database.get_config(session, "okpay_callback_url", ""),
    }


def save_config(session, key: str, value: str) -> None:
    """写入配置项。格式错误抛 ValueError。"""
    if key == "usdt_rate":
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
    elif key in ("okpay_shop_id", "okpay_token", "okpay_callback_url"):
        val = value.strip()
        if key == "okpay_shop_id" and val and not val.isdigit():
            raise ValueError("商户号需为纯数字")
        if key == "okpay_token" and val and len(val) < 8:
            raise ValueError("密钥看起来太短，请检查是否复制完整")
        if key == "okpay_callback_url" and val and not val.startswith(("http://", "https://")):
            raise ValueError("回调地址需以 http:// 或 https:// 开头")
        database.set_config(session, key, val)
    else:
        raise ValueError("未知配置项")


def reset_config(session, key: str) -> None:
    """恢复某项配置为默认值。未知配置项抛 ValueError。"""
    if key == "usdt_rate":
        database.set_config(session, "usdt_rate", "")
    elif key == "welcome_text":
        database.set_config(session, "welcome_text", "")
        database.set_config(session, "welcome_entities", "")
    else:
        raise ValueError("未知配置项")


def get_stats(session) -> dict:
    """概览统计：用户总数和有效会员。"""
    from sqlalchemy import func, select

    total_users = session.scalar(select(func.count()).select_from(database.User)) or 0
    members = session.scalar(
        select(func.count()).select_from(database.User).where(
            database.User.membership_expires_at > database.utcnow()
        )
    ) or 0
    return {"total_users": int(total_users), "members": int(members)}


# ---------------- 成员管理（网页后台） ----------------

def search_members(session, q: str = "", limit: int = 100) -> list[dict]:
    """按 ID / 用户名 / 昵称搜索成员，返回会员状态与余额等。"""
    from sqlalchemy import or_, select

    query = select(database.User).order_by(database.User.id.desc())
    qs = (q or "").strip()
    if qs:
        if qs.isdigit():
            query = query.where(database.User.id == int(qs))
        else:
            like = f"%{qs}%"
            query = query.where(
                or_(
                    database.User.username.ilike(like),
                    database.User.first_name.ilike(like),
                    database.User.note.ilike(like),   # 备注也能搜到人
                )
            )
    users = list(session.scalars(query.limit(limit)))
    now = database.utcnow()
    out = []
    for u in users:
        if u.membership_expires_at and u.membership_expires_at > now:
            member_text = f"{database.remaining_days(u)} 天"
            expires = database.beijing_str(u.membership_expires_at)
        else:
            member_text = "无会员"
            expires = ""
        out.append(
            {
                "id": u.id,
                "username": u.username or "",
                "first_name": u.first_name or "",
                "member_text": member_text,
                "expires": expires,
                "cash_balance": round(u.cash_balance or 0, 4),
                "note": u.note or "",
            }
        )
    return out


def adjust_member(
    session,
    user_id: int,
    days_delta: int = 0,
    cash_delta: float = 0.0,
    note: str | None = None,
) -> dict:
    """调整用户会员天数 / 用户余额，并可顺带写备注。

    正数增加、负数扣减；note 传 None 表示不动备注，传空字符串表示清空备注。
    天数扣到 0 以下按到期处理；余额扣减时不足会抛 ValueError。
    返回调整后的用户状态。
    """
    user = session.get(database.User, user_id)
    if user is None:
        raise ValueError("用户不存在")

    # 拒绝 NaN / Infinity 与离谱数值，防止余额被永久损坏
    if not math.isfinite(cash_delta):
        raise ValueError("调整数值格式错误")
    if abs(days_delta) > 365000 or abs(cash_delta) > 1e9:
        raise ValueError("调整数值超出允许范围")

    from sqlalchemy import update

    changed = []
    if cash_delta:
        balance = database.func_coalesce(database.User.cash_balance)
        stmt = update(database.User).where(database.User.id == user_id)
        if cash_delta < 0:
            stmt = stmt.where(balance >= -cash_delta)
        if session.execute(stmt.values(cash_balance=balance + cash_delta)).rowcount != 1:
            raise ValueError("用户余额不足，无法扣减")
        session.add(database.CashTransaction(
            user_id=user_id,
            amount=round(cash_delta, 4),
            kind="manual",
            note="网页后台手动调整",
        ))
        changed.append(f"用户余额 {cash_delta:+.4f} 元")

    if days_delta > 0:
        database.add_user_days(session, user, days_delta, commit=False)
        changed.append(f"会员 +{days_delta} 天")
    elif days_delta < 0:
        database.deduct_user_days(session, user, -days_delta, commit=False)
        changed.append(f"会员 {days_delta} 天")

    # 备注：None = 不动，'' = 清空，其它 = 覆盖（超长截断，避免把库写爆）
    if note is not None:
        clean_note = str(note).strip()[:255]
        if clean_note != (user.note or ""):
            user.note = clean_note
            changed.append("备注：" + (clean_note or "（已清空）"))
    session.commit()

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
        "cash_balance": round(user.cash_balance or 0, 4),
        "note": user.note or "",
        "changed": changed,
    }


# ---------------- 网站设置（落地页内容可后台配置） ----------------

SITE_FIELDS = {
    "site_title", "brand", "hero_highlight", "hero_subtitle",
    "accent", "contact1", "contact2", "contact1_label", "contact2_label", "bot_link",
    "mock_name", "mock_status", "mock_chip1", "mock_chip2",
    "footer_text", "footer_note",
    "logo_icon", "logo_suffix",
}

DEFAULT_SITE_CONFIG = {
    "site_title": "错落雨分包机器人 · CUOLUOYU",
    "brand": "错落雨",
    "hero_highlight": "错落雨分包机器人",
    "hero_subtitle": "切割、合并、去重、分类和格式转换。选择工具、上传文件，处理结果直接回到聊天。",
    "accent": "#3b82f6",
    "contact1": "@mmmmg",
    "contact2": "@kefu686",
    "contact1_label": "错落雨",
    "contact2_label": "客服",
    "bot_link": "https://t.me/sechou_bot",
    "mock_name": "错落雨分包机器人",
    "mock_status": "● 在线 · 秒级响应",
    "mock_chip1": "文件切割",
    "mock_chip2": "秒级处理",
    "footer_text": "© 2026 错落雨分包机器人 · CUOLUOYU",
    "footer_note": "可在机器人「会员中心」查看状态并兑换卡密。",
    "logo_icon": "🃏",
    "logo_suffix": " CUOLUOYU",
}

# 品牌改名迁移表：旧默认值 -> 新默认值。
# 仅在数据库里存的仍是「旧默认值」时才替换；用户自己改过的值一律不动。
_BRAND_RENAMES = {
    "hero_subtitle": ("文件切割、单转双排、号码去重、空号检测、催收分包、洗数据…… 上传即处理，结果秒回。内置抽奖系统与会员体系，运营一步到位。", DEFAULT_SITE_CONFIG["hero_subtitle"]),
    "mock_chip1": ("转盘抽奖", DEFAULT_SITE_CONFIG["mock_chip1"]),
    "footer_note": ("本页面为功能演示，奖品概率与套餐以机器人内实际配置为准。", DEFAULT_SITE_CONFIG["footer_note"]),
    "site_title": ("大晴分包机器人 · DQFB", "错落雨分包机器人 · CUOLUOYU"),
    "brand": ("大晴分包", "错落雨"),
    "hero_highlight": ("大晴分包机器人", "错落雨分包机器人"),
    "contact1_label": ("大晴", "错落雨"),
    "mock_name": ("大晴分包机器人", "错落雨分包机器人"),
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
