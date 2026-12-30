"""定时提醒：会员到期提醒与每日报告。

两个循环都在后台跑，用 config 里的日期标记保证「每天只发一次」，
重启或部署也不会重复发。
"""
import asyncio
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import Numeric, cast, func, select

from database import (
    PaymentOrder,
    SessionLocal,
    User,
    beijing_str,
    get_config,
    remaining_days,
    set_config,
    utcnow,
)
from utils.roles import admin_id_list

BJT = timezone(timedelta(hours=8))
REMIND_AT_HOUR = 10          # 北京时间 10 点后发到期提醒
REPORT_AT_HOUR = 9           # 北京时间 9 点后发日报
REMIND_DAYS = (7, 3, 1)      # 到期前 7 / 3 / 1 天提醒
CHECK_INTERVAL = 900         # 15 分钟检查一次


def _now_bj() -> datetime:
    return datetime.now(BJT)


def _today_bj() -> str:
    return _now_bj().strftime("%Y-%m-%d")


def _day_range_bj(days_ago: int = 0) -> tuple[datetime, datetime]:
    """北京时间某天的 [00:00, 次日 00:00)，返回 UTC naive（库里存 UTC）。"""
    day = (_now_bj() - timedelta(days=days_ago)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    start_utc = day.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = (day + timedelta(days=1)).astimezone(timezone.utc).replace(tzinfo=None)
    return start_utc, end_utc


def _renew_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎫 兑换卡密", callback_data="membership:redeem")],
        ]
    )


async def send_expiry_reminders(bot: Bot) -> int:
    """给到期前 7/3/1 天的会员发提醒，同一天只发一轮。"""
    today = _today_bj()
    with SessionLocal() as session:
        flag = f"expiry_remind_date:{today}"
        if get_config(session, flag, ""):
            return 0
        set_config(session, flag, "1")  # 先占位，避免多实例重复发
        users = list(
            session.scalars(select(User).where(User.membership_expires_at.is_not(None)))
        )
        targets = [(u.id, remaining_days(u), u.membership_expires_at) for u in users]

    sent = 0
    for uid, days, expires_at in targets:
        if days not in REMIND_DAYS:
            continue
        text = (
            "⏰ <b>会员到期提醒</b>\n\n"
            f"你的会员还有 <b>{days}</b> 天到期。\n"
            f"到期时间：{beijing_str(expires_at)}（北京时间）\n\n"
            "到期后加区号、车牌分包等会员功能会暂停使用，"
            "兑换卡密或由管理员添加时长后恢复。"
        )
        try:
            await bot.send_message(uid, text, reply_markup=_renew_kb())
            sent += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    return sent


def collect_daily_report() -> str:
    """汇总昨日新增用户、当前会员和图片次数支付。"""
    from services.image_zip_payment import ORDER_PREFIX

    start, end = _day_range_bj(1)
    now = utcnow()
    image_order = PaymentOrder.order_id.startswith(ORDER_PREFIX, autoescape=True)
    with SessionLocal() as session:
        new_users = session.scalar(select(func.count(User.id)).where(User.registered_at >= start, User.registered_at < end))
        members = session.scalar(select(func.count(User.id)).where(User.membership_expires_at > now))
        members_expired = session.scalar(select(func.count(User.id)).where(User.membership_expires_at <= now))
        paid, income = session.execute(
            select(func.count(PaymentOrder.id),
                   func.coalesce(func.sum(cast(PaymentOrder.amount, Numeric(24, 8))), 0))
            .where(image_order, PaymentOrder.status == "paid", PaymentOrder.paid_at >= start, PaymentOrder.paid_at < end)
        ).one()
        pending = session.scalar(select(func.count(PaymentOrder.id)).where(image_order, PaymentOrder.status == "pending"))
    day = (_now_bj() - timedelta(days=1)).strftime("%Y-%m-%d")
    return (
        f"📊 <b>日报（{day}）</b>\n\n"
        f"· 新增用户：{new_users} 人\n"
        f"· 有效会员：{members} 人（另有 {members_expired} 人已到期）\n"
        f"· 图片次数已支付：{paid} 单，共 {income:g} USDT\n"
        f"· 图片次数待支付：{pending} 单"
    )


async def send_daily_report(bot: Bot) -> bool:
    """每天北京时间 9 点后给管理员发一次日报。"""
    today = _today_bj()
    with SessionLocal() as session:
        flag = f"daily_report_date:{today}"
        if get_config(session, flag, ""):
            return False
        set_config(session, flag, "1")
    try:
        text = collect_daily_report()
    except Exception as e:
        text = f"⚠️ 日报生成失败：{e}"
    for uid in admin_id_list():
        try:
            await bot.send_message(uid, text)
        except Exception:
            pass
    return True


async def start_reminders(bot: Bot) -> None:
    """到期提醒 + 日报的常驻循环。"""
    while True:
        try:
            now = _now_bj()
            if now.hour >= REMIND_AT_HOUR:
                await send_expiry_reminders(bot)
            if now.hour >= REPORT_AT_HOUR:
                await send_daily_report(bot)
        except Exception as e:
            print(f"[reminders] 循环异常：{e}")
        await asyncio.sleep(CHECK_INTERVAL)
