"""会员中心 + 管理面板（卡密生成/删除/查询/统计、成员列表、加减天数、全站广播）。"""
import asyncio
import html
import math
import os
import time

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import func, select

from config import settings
from database import (
    SessionLocal,
    User,
    add_user_days,
    beijing_str,
    create_cards,
    deduct_user_days,
    delete_card,
    find_user,
    get_config,
    get_drop_notify_chat,
    get_drop_notify_template,
    get_drop_records,
    get_drop_stats,
    get_or_create_user,
    get_plans,
    is_member,
    redeem_card,
    remaining_days,
    set_config,
    set_drop_notify_chat,
    set_drop_notify_template,
    set_plans,
)
from states import AdminStates, CashStates, RedeemStates
from utils import config_api
from utils.helpers import cleanup_state
from utils.keyboards import userbot_kb, alt_login_resend_kb, cash_kb, admin_kb, cancel_kb, membership_kb, menu_kb
from utils.roles import is_admin, is_super_admin

router = Router(name="membership")

_PROMPT_USER_DAYS = (
    "请输入「用户ID或用户名 天数」，例如：\n"
    "<code>123456789 30</code>\n"
    "<code>@zhangsan 15</code>\n\n"
    "天数需在 1~3650 之间。"
)


def _parse_user_days(text: str):
    """解析「用户 天数」输入，返回 (用户key, 天数)，格式错误返回 None。"""
    parts = (text or "").strip().split()
    if len(parts) != 2 or not parts[1].isdigit():
        return None
    days = int(parts[1])
    if not (1 <= days <= 3650):
        return None
    return parts[0], days


@router.callback_query(F.data == "menu:membership")
async def cb_membership(cq: CallbackQuery):
    with SessionLocal() as session:
        user = get_or_create_user(
            session,
            cq.from_user.id,
            cq.from_user.username or "",
            cq.from_user.first_name or "",
        )
        from database import beijing_str, get_cash_balance, get_wash_balance, utcnow
        from services.vip_membership import image_expiry

        wash_balance = get_wash_balance(session, cq.from_user.id)
        cash_balance = get_cash_balance(session, cq.from_user.id)
        balances = (
            f"💰 用户余额：¥{cash_balance:.4f} 元\n"
            f"🧼 洗数据余额：¥{wash_balance:.4f} 元"
        )
        picture_until = image_expiry(session, user.id)
        normal = (f"{beijing_str(user.membership_expires_at)} 到期" if is_member(user) else
                  f"已到期（{beijing_str(user.membership_expires_at)}）" if user.membership_expires_at else "未开通")
        picture = (f"{beijing_str(picture_until)} 到期 · 不限次数" if picture_until and picture_until > utcnow() else
                   f"已到期（{beijing_str(picture_until)}）" if picture_until else "未开通")
        status = (f"普通会员：{normal}\n图片会员：{picture}\n图片工具剩余次数：{user.image_zip_credits:,} 次\n"
                  f"有效期均为北京时间。\n\n{balances}")
    await cq.answer()
    await cq.message.edit_text(
        f"🎫 <b>会员中心</b>\n\n{status}\n\n"
        "💰 用户余额：可提现，也可自己转进洗数据余额",
        reply_markup=membership_kb(),
    )


@router.callback_query(F.data == "membership:referral")
async def cb_referral(cq: CallbackQuery):
    """邀请返佣：显示邀请链接、已邀请人数、累计返佣。"""
    from database import (
        ensure_invite_code,
        get_cash_balance,
        get_invitees,
        get_referral_enabled,
        get_referral_rates,
        get_referral_stats,
        get_referrer,
        get_wash_balance,
    )

    await cq.answer()
    with SessionLocal() as session:
        user = get_or_create_user(
            session,
            cq.from_user.id,
            cq.from_user.username or "",
            cq.from_user.first_name or "",
        )
        enabled = get_referral_enabled(session)
        wash_rate, member_rate = get_referral_rates(session)
        code = ensure_invite_code(session, user)
        stats = get_referral_stats(session, user.id)
        balance = get_wash_balance(session, user.id)
        cash_balance = get_cash_balance(session, user.id)
        inviter = get_referrer(session, user.id)
        invitees = get_invitees(session, user.id, limit=10)
        inviter_text = ""
        if inviter:
            name = inviter.first_name or inviter.username or str(inviter.id)
            inviter_text = f"\n我的邀请人：<b>{html.escape(name)}</b>（<code>{inviter.id}</code>）"
        listed = []
        for u in invitees:
            name = u.first_name or u.username or str(u.id)
            listed.append(f"· {html.escape(name)}（<code>{u.id}</code>）已注册")
        invitees_text = ""
        if listed:
            invitees_text = "\n\n<b>我邀请的人</b>\n" + "\n".join(listed)
        bot_username = (getattr(settings, "BOT_USERNAME", "") or "").lstrip("@")
        if not bot_username:
            from database import get_config as _get_config

            bot_username = _get_config(session, "bot_username", "")

    if not enabled:
        await cq.message.edit_text(
            "🎁 <b>邀请返佣</b>\n\n当前未开启，敬请期待。",
            reply_markup=membership_kb(),
        )
        return

    # 邀请链接直接用「机器人链接 + 我的 ID」，一眼能看出是谁邀请的
    link = (
        f"https://t.me/{bot_username}?start=ref_{user.id}"
        if bot_username
        else f"邀请码：<code>{code}</code>"
    )
    recent_lines = ""
    if stats["recent"]:
        rows = []
        for r in stats["recent"]:
            kind = "充值洗数据" if r.kind == "wash_recharge" else "开通会员"
            rows.append(f"· {kind} ¥{r.base_amount:.2f} → 返 ¥{r.reward:.2f}")
        recent_lines = "\n\n<b>最近返佣</b>\n" + "\n".join(rows)

    await cq.message.edit_text(
        "🎁 <b>邀请返佣</b>\n\n"
        f"你的邀请链接：\n<code>{html.escape(link)}</code>\n\n"
        f"· 好友通过链接进入并充值洗数据：你拿 <b>{wash_rate:g}%</b>\n"
        f"· 好友开通会员：你拿 <b>{member_rate:g}%</b>\n"
        "· 返佣进你的 <b>用户余额</b>：可提现，也可自己转进洗数据余额\n\n"
        f"已邀请：<b>{stats['count']}</b> 人\n"
        f"累计返佣：<b>¥{stats['total']:.4f}</b> 元\n"
        f"当前用户余额：¥{cash_balance:.4f} 元\n"
        f"当前洗数据余额：¥{balance:.4f} 元"
        f"{inviter_text}"
        f"{invitees_text}"
        f"{recent_lines}",
        reply_markup=membership_kb(),
    )


@router.callback_query(F.data == "membership:cash")
async def cb_cash(cq: CallbackQuery):
    """用户余额页：可提现，可转洗数据，洗数据不能转回来。"""
    from database import get_cash_balance, get_wash_balance

    await cq.answer()
    with SessionLocal() as session:
        user = get_or_create_user(
            session,
            cq.from_user.id,
            cq.from_user.username or "",
            cq.from_user.first_name or "",
        )
        cash = get_cash_balance(session, user.id)
        wash = get_wash_balance(session, user.id)

    await cq.message.edit_text(
        "💰 <b>我的余额</b>\n\n"
        f"用户余额：<b>¥{cash:.4f}</b> 元\n"
        f"洗数据余额：<b>¥{wash:.4f}</b> 元\n\n"
        "用户余额可以：\n"
        "· 自己转进洗数据余额（立即可用）\n"
        "· 申请提现（管理员人工打款）\n\n"
        "洗数据余额只能用于洗数据，不能转回用户余额。",
        reply_markup=cash_kb(),
    )


@router.callback_query(F.data == "cash:history")
async def cb_cash_history(cq: CallbackQuery):
    from database import get_cash_balance, get_cash_transactions

    await cq.answer()
    with SessionLocal() as session:
        rows = get_cash_transactions(session, cq.from_user.id, limit=10)
        cash = get_cash_balance(session, cq.from_user.id)

    kind_names = {
        "referral": "邀请返佣",
        "transfer_out": "转入洗数据",
        "withdraw": "提现申请",
        "withdraw_refund": "提现退回",
        "manual": "管理员调整",
    }
    lines = []
    for r in rows:
        sign = "+" if r.amount >= 0 else ""
        lines.append(
            f"· {beijing_str(r.created_at)} {kind_names.get(r.kind, r.kind)} "
            f"{sign}¥{r.amount:.4f}"
        )
    body = "\n".join(lines) if lines else "暂无记录"
    await cq.message.edit_text(
        f"📜 <b>用户余额明细</b>\n\n当前余额：<b>¥{cash:.4f}</b> 元\n\n{body}",
        reply_markup=cash_kb(),
    )


@router.callback_query(F.data == "cash:to_wash")
async def cb_cash_to_wash(cq: CallbackQuery, state: FSMContext):
    from database import get_cash_balance

    await cq.answer()
    with SessionLocal() as session:
        cash = get_cash_balance(session, cq.from_user.id)
    await cq.message.edit_text(
        "🔄 <b>转入洗数据余额</b>\n\n"
        f"当前用户余额：<b>¥{cash:.4f}</b> 元\n\n"
        "请输入要转入的金额（最多转全部，最少 1 元）：",
        reply_markup=cancel_kb(),
    )
    await state.set_state(CashStates.waiting_transfer_amount)


@router.message(CashStates.waiting_transfer_amount, F.text)
async def cash_transfer_amount(message: Message, state: FSMContext):
    from database import get_cash_balance, get_wash_balance, transfer_cash_to_wash

    raw = (message.text or "").strip().replace("元", "")
    try:
        amount = round(float(raw), 4)
    except ValueError:
        await message.answer("请输入数字金额，例如 <code>10</code>。")
        return
    with SessionLocal() as session:
        ok, note = transfer_cash_to_wash(session, message.from_user.id, amount)
        cash = get_cash_balance(session, message.from_user.id)
        wash = get_wash_balance(session, message.from_user.id)
    await cleanup_state(state)
    if not ok:
        await message.answer(f"⚠️ {note}", reply_markup=cash_kb())
        return
    await message.answer(
        f"✅ {note}\n\n"
        f"用户余额：¥{cash:.4f} 元\n"
        f"洗数据余额：¥{wash:.4f} 元",
        reply_markup=cash_kb(),
    )


@router.callback_query(F.data == "cash:withdraw")
async def cb_cash_withdraw(cq: CallbackQuery, state: FSMContext):
    from database import get_cash_balance

    await cq.answer()
    with SessionLocal() as session:
        cash = get_cash_balance(session, cq.from_user.id)
    if cash <= 0:
        await cq.message.edit_text(
            "💸 <b>申请提现</b>\n\n当前用户余额为 ¥0，暂时不能提现。",
            reply_markup=cash_kb(),
        )
        return
    await cq.message.edit_text(
        "💸 <b>申请提现</b>\n\n"
        f"当前用户余额：<b>¥{cash:.4f}</b> 元\n\n"
        "请输入提现金额（最少 1 元）。\n"
        "提交后管理员会看到申请，打款完成会通知你。",
        reply_markup=cancel_kb(),
    )
    await state.set_state(CashStates.waiting_withdraw_amount)


@router.message(CashStates.waiting_withdraw_amount, F.text)
async def cash_withdraw_amount(message: Message, state: FSMContext, bot: Bot):
    from database import create_withdraw_request, get_cash_balance

    raw = (message.text or "").strip().replace("元", "")
    try:
        amount = round(float(raw), 4)
    except ValueError:
        await message.answer("请输入数字金额，例如 <code>10</code>。")
        return
    with SessionLocal() as session:
        ok, note, req_id = create_withdraw_request(session, message.from_user.id, amount)
        cash = get_cash_balance(session, message.from_user.id)
    await cleanup_state(state)
    if not ok:
        await message.answer(f"⚠️ {note}", reply_markup=cash_kb())
        return

    await message.answer(
        f"✅ {note}\n\n"
        f"申请单号：<code>#{req_id}</code>\n"
        f"提现金额：¥{amount:.4f} 元\n"
        f"剩余用户余额：¥{cash:.4f} 元\n\n"
        "管理员确认打款后会私聊通知你。",
        reply_markup=cash_kb(),
    )

    # 通知所有管理员
    from utils.roles import admin_id_list

    name = message.from_user.first_name or message.from_user.username or str(message.from_user.id)
    text = (
        "💸 <b>新的提现申请</b>\n\n"
        f"用户：<b>{html.escape(name)}</b>（<code>{message.from_user.id}</code>）\n"
        f"金额：<b>¥{amount:.4f}</b> 元\n"
        f"单号：<code>#{req_id}</code>\n\n"
        "处理命令：/withdraw"
    )
    for uid in admin_id_list():
        try:
            await bot.send_message(uid, text)
        except Exception:
            pass


# ---------------- 管理员处理提现 ----------------

def _withdraw_kb(req_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ 已打款", callback_data=f"cash:ok:{req_id}"),
                InlineKeyboardButton(text="❌ 拒绝并退回", callback_data=f"cash:no:{req_id}"),
            ]
        ]
    )


@router.message(Command("withdraw", "提现"))
async def cmd_withdraw(message: Message):
    from database import list_withdraw_requests
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        await message.answer("⛔ 仅管理员可用。")
        return
    with SessionLocal() as session:
        rows = list_withdraw_requests(session, "pending", limit=20)
    if not rows:
        await message.answer("✅ 没有待处理的提现申请。")
        return
    for r in rows:
        await message.answer(
            f"💸 提现申请 <code>#{r.id}</code>\n"
            f"用户：<code>{r.user_id}</code>\n"
            f"金额：<b>¥{r.amount:.4f}</b> 元\n"
            f"提交时间：{beijing_str(r.created_at)}",
            reply_markup=_withdraw_kb(r.id),
        )


@router.callback_query(F.data.startswith("cash:ok:") | F.data.startswith("cash:no:"))
async def cb_withdraw_handle2(cq: CallbackQuery):
    from database import finish_withdraw
    from utils.roles import is_admin

    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 仅管理员可用", show_alert=True)
        return
    try:
        req_id = int(cq.data.rsplit(":", 1)[1])
    except (ValueError, IndexError):
        await cq.answer("参数错误", show_alert=True)
        return
    approve = ":ok:" in cq.data
    with SessionLocal() as session:
        ok, note, user_id, amount = finish_withdraw(
            session, req_id, approve, cq.from_user.id
        )
    if not ok:
        await cq.answer(note, show_alert=True)
        return
    await cq.answer(note)
    await cq.message.edit_text(f"{cq.message.text}\n\n{'✅ 已打款' if approve else '❌ 已拒绝，余额已退回'}")
    if user_id:
        try:
            if approve:
                await cq.bot.send_message(
                    user_id,
                    f"✅ <b>提现已处理</b>\n\n"
                    f"金额：¥{amount:.4f} 元\n"
                    "管理员已确认打款，请留意收款。",
                )
            else:
                await cq.bot.send_message(
                    user_id,
                    f"❌ <b>提现申请被拒绝</b>\n\n"
                    f"金额：¥{amount:.4f} 元已退回你的用户余额。\n"
                    "如有疑问请直接联系管理员。",
                )
        except Exception:
            pass


@router.callback_query(F.data == "membership:redeem")
async def cb_redeem(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    await cq.message.edit_text(
        "🎫 <b>兑换卡密</b>\n\n请输入卡密（格式如 <code>XXXXX-XXXXX-XXXXX</code>）：",
        reply_markup=cancel_kb(),
    )
    await state.set_state(RedeemStates.waiting_code)


@router.message(RedeemStates.waiting_code, F.text)
async def msg_redeem(message: Message, state: FSMContext):
    with SessionLocal() as session:
        get_or_create_user(
            session,
            message.from_user.id,
            message.from_user.username or "",
            message.from_user.first_name or "",
        )
        _, text = redeem_card(session, message.from_user.id, message.text)
    await message.answer(text, reply_markup=menu_kb(message.from_user.id))
    await cleanup_state(state)


# ---------------- 管理面板 ----------------


@router.message(Command("admin"))
@router.callback_query(F.data == "menu:admin")
async def admin_panel(event):
    if not is_admin(event.from_user.id):
        if isinstance(event, CallbackQuery):
            await event.answer("⛔ 无权限", show_alert=True)
        else:
            await event.answer("⛔ 无权限")
        return

    from database import get_wash_price_floor, get_wash_quota, get_washed_total
    with SessionLocal() as session:
        floor = get_wash_price_floor(session)
        quota = get_wash_quota(session)
        washed = get_washed_total(session)
    quota_text = f"{quota:,} 行" if quota > 0 else "不限"
    is_super = is_super_admin(event.from_user.id)
    role = "👑 总管理员" if is_super else "🔧 管理员"
    text = (
        f"🔧 <b>管理面板（{role}）</b>\n\n"
        f"💲 洗数据价格下限：¥{floor:.4f} 元/行\n"
        f"📊 累计洗数据配额：{quota_text}（已洗 {washed:,} 行）\n"
    )
    if is_super:
        text += "\n你可以控制配额、价格下限，并增删管理员。\n请选择操作："
    else:
        text += (
            "\n⚠️ 「累计洗数据配额」「价格下限」「管理员管理」仅总管理员可操作，"
            "其余功能你都可以用。\n请选择操作："
        )
    kb = admin_kb(is_super=is_super)
    if isinstance(event, CallbackQuery):
        await event.answer()
        await event.message.edit_text(text, reply_markup=kb)
    else:
        await event.answer(text, reply_markup=kb)


@router.callback_query(F.data == "admin:gen")
async def admin_gen(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()
    await cq.message.edit_text(
        "🎫 <b>生成卡密</b>\n\n请输入「数量 天数」，例如：<code>10 30</code>（生成 10 个、每个 30 天）\n\n"
        "数量 1~500，天数 1~3650。",
        reply_markup=cancel_kb(),
    )
    await state.set_state(AdminStates.gen_cards)


@router.message(AdminStates.gen_cards, F.text)
async def admin_gen_input(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return
    parts = (message.text or "").strip().split()
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        await message.answer("格式错误，请按「数量 天数」输入，例如：<code>10 30</code>")
        return
    count = int(parts[0])
    days = int(parts[1])
    if not (1 <= count <= 500 and 1 <= days <= 3650):
        await message.answer("数量需在 1~500，天数需在 1~3650 之间。")
        return
    with SessionLocal() as session:
        codes = create_cards(session, count, days, message.from_user.id)
    if len(codes) <= 30:
        await message.answer(
            f"✅ 已生成 <b>{len(codes)}</b> 个卡密（每个 {days} 天）：\n\n"
            + "\n".join(f"<code>{c}</code>" for c in codes)
        )
    else:
        import tempfile
        import uuid
        # 用唯一临时路径，避免多个管理员并发生成时互相覆盖
        path = os.path.join(tempfile.gettempdir(), f"cards_{uuid.uuid4().hex}.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(codes))
        try:
            await message.answer_document(
                FSInputFile(path, filename="卡密.txt"),
                caption=f"✅ 已生成 {len(codes)} 个卡密（每个 {days} 天），详见文件。",
            )
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
    await cleanup_state(state)


@router.callback_query(F.data == "admin:unused")
async def admin_unused(cq: CallbackQuery):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    with SessionLocal() as session:
        from sqlalchemy import select

        from database import CardKey

        rows = list(
            session.execute(
                select(CardKey).where(CardKey.used_by.is_(None)).order_by(CardKey.id.desc())
            ).scalars()
        )
    await cq.answer()
    if not rows:
        await cq.message.edit_text("📋 当前没有未使用的卡密。", reply_markup=admin_kb(is_super=is_super_admin(cq.from_user.id)))
        return
    lines = [f"{r.code}（{r.days}天）" for r in rows[:50]]
    text = f"📋 <b>未使用卡密：{len(rows)} 个</b>\n\n" + "\n".join(f"<code>{l}</code>" for l in lines)
    if len(rows) > 50:
        text += f"\n\n…仅显示前 50 个"
    await cq.message.edit_text(text, reply_markup=admin_kb(is_super=is_super_admin(cq.from_user.id)))


@router.callback_query(F.data == "admin:stats")
async def admin_stats(cq: CallbackQuery):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    from sqlalchemy import func, select

    from database import CardKey

    with SessionLocal() as session:
        total = session.scalar(select(func.count()).select_from(CardKey)) or 0
        unused = session.scalar(
            select(func.count()).select_from(CardKey).where(CardKey.used_by.is_(None))
        ) or 0
        used = total - unused
        used_days = session.scalar(
            select(func.coalesce(func.sum(CardKey.days), 0)).where(CardKey.used_by.is_not(None))
        ) or 0
    await cq.answer()
    await cq.message.edit_text(
        "📊 <b>卡密统计</b>\n\n"
        f"全部卡密：<b>{total}</b> 个\n"
        f"未使用：<b>{unused}</b> 个\n"
        f"已使用：<b>{used}</b> 个\n"
        f"已发放总天数：<b>{used_days}</b> 天",
        reply_markup=admin_kb(is_super=is_super_admin(cq.from_user.id)),
    )


# ---------------- 成员列表 ----------------

# 用户名自动刷新：每 24 小时最多跑一次，单次最多刷 500 人，避免限流
USERNAME_REFRESH_SECONDS = 24 * 60 * 60
USERNAME_REFRESH_MAX = 500


async def _refresh_usernames(bot: Bot) -> None:
    """后台刷新用户的当前用户名/名字（每 24 小时最多跑一次）。

    Telegram 用户改名字后，机器人只有再次收到该用户消息才会更新数据库；
    这里用 get_chat 主动拉一次，让成员列表里的用户名保持最新。
    失败（用户屏蔽机器人/已注销）静默跳过。
    """
    try:
        with SessionLocal() as session:
            last = get_config(session, "username_check_ts", "")
            if last.isdigit() and time.time() - int(last) < USERNAME_REFRESH_SECONDS:
                return
            user_ids = list(session.scalars(select(User.id).limit(USERNAME_REFRESH_MAX)))
        if not user_ids:
            return
        changed = 0
        checked = 0
        for uid in user_ids:
            try:
                chat = await bot.get_chat(uid)
                username = getattr(chat, "username", "") or ""
                first_name = getattr(chat, "first_name", "") or ""
                if username or first_name:
                    with SessionLocal() as session:
                        user = session.get(User, uid)
                        if user:
                            if username and username != user.username:
                                user.username = username
                                changed += 1
                            if first_name and first_name != user.first_name:
                                user.first_name = first_name
                            session.commit()
            except Exception:
                pass
            checked += 1
            if checked % 20 == 0:
                await asyncio.sleep(0.5)  # 分批放缓，避免触发 Telegram 限流
        with SessionLocal() as session:
            set_config(session, "username_check_ts", str(int(time.time())))
        print(f"✅ 用户名刷新完成：检查 {checked} 人，更新 {changed} 人")
    except Exception as e:
        print(f"⚠️ 用户名刷新失败：{e}")


async def _members_admin(cq):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return False
    if not cq.message or cq.message.chat.type != "private" or cq.message.chat.id != cq.from_user.id:
        await cq.answer("请在机器人私聊中查看成员。", show_alert=True)
        return False
    return True


def _members_data(term, page, membership="all"):
    with SessionLocal() as session:
        return config_api.member_page(session, term, page, size=5, membership=membership)


def _member_label(user):
    alias = "@" + user["username"] if user["username"] else ""
    return " / ".join(part for part in (user["first_name"], alias) if part) or user["id_text"]


def _member_details(user, *, compact=False):
    ordinary = " · ".join(part for part in (user["member_text"], user["expires"]) if part)
    picture_date = user["image_membership_expires_at"]
    picture = ("有效至 " if user["image_membership_active"] else "已过期 · ") + picture_date if picture_date else "未开通"
    lines = [
        f"普通会员：{ordinary}",
        f"图片会员：{picture}｜剩余次数：{user['image_zip_credits']:,}",
        f"洗数据余额：¥{user['wash_balance']:,.4f}｜用户余额：¥{user['cash_balance']:,.4f}",
    ]
    if not compact:
        lines.extend([
            f"注册时间：{user['registered_at'] or '未知'}",
            f"邀请人 ID：{user['inviter_id'] or '无'}｜高级券：{user['lottery_tickets']:,} 张",
            f"备注：{user['note'] or '无'}",
        ])
    return lines


async def _render_members(message, state, term, page, *, membership="all", edit=False):
    result = await asyncio.to_thread(_members_data, term, page, membership)
    page = result["page"]
    await state.update_data(directory_term=term, directory_page=page, directory_filter=membership)
    title = f"👥 <b>成员列表</b> · 共 {result['total']:,} 人 · {page}/{result['pages']} 页"
    if membership != "all":
        title += "\n筛选：" + config_api.MEMBER_FILTERS[membership]
    if term:
        title += "\n搜索：" + html.escape(term)
    lines = [title, "以下时间均为北京时间。"]
    filters = [
        InlineKeyboardButton(text=("✓ " if value == membership else "") + label,
                             callback_data=f"admin:members:filter:{value}")
        for value, label in config_api.MEMBER_FILTERS.items()
    ]
    rows = [filters[:2], filters[2:]]
    for user in result["items"]:
        label = _member_label(user)
        lines.append(f"<b>{html.escape(label[:75])}</b> · <code>{user['id_text']}</code>\n"
                     + "\n".join(html.escape(line) for line in _member_details(user, compact=True)))
        rows.append([InlineKeyboardButton(text=f"详情 · {label[:30]}", callback_data=f"admin:members:user:{user['id_text']}")])
    if not result["items"]:
        lines.append("没有找到成员。")
    navigation = []
    if page > 1:
        navigation.append(InlineKeyboardButton(text="上一页", callback_data=f"admin:members:page:{page - 1}"))
    if page < result["pages"]:
        navigation.append(InlineKeyboardButton(text="下一页", callback_data=f"admin:members:page:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([InlineKeyboardButton(text="搜索成员", callback_data="admin:members:search"),
                 InlineKeyboardButton(text="导出列表", callback_data="admin:members:export")])
    if term:
        rows.append([InlineKeyboardButton(text="查看全部", callback_data="admin:members")])
    rows.append([InlineKeyboardButton(text="返回管理面板", callback_data="admin:home")])
    respond = message.edit_text if edit else message.answer
    await respond("\n\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data == "admin:members")
async def admin_members(cq: CallbackQuery, state: FSMContext):
    if not await _members_admin(cq):
        return
    await cq.answer()
    asyncio.create_task(_refresh_usernames(cq.bot))
    await _render_members(cq.message, state, "", 1, edit=True)


@router.callback_query(F.data.regexp(r"^admin:members:page:[0-9]{1,10}$"))
async def admin_members_page(cq: CallbackQuery, state: FSMContext):
    if not await _members_admin(cq):
        return
    page = int(cq.data.rsplit(":", 1)[-1])
    data = await state.get_data()
    await cq.answer()
    await _render_members(cq.message, state, data.get("directory_term", ""), page,
                          membership=data.get("directory_filter", "all"), edit=True)


@router.callback_query(F.data.regexp(r"^admin:members:filter:(all|ordinary|image|expired)$"))
async def admin_members_filter(cq: CallbackQuery, state: FSMContext):
    if not await _members_admin(cq):
        return
    membership = cq.data.rsplit(":", 1)[-1]
    data = await state.get_data()
    if membership == data.get("directory_filter", "all") and data.get("directory_page") == 1:
        await cq.answer("当前已使用这个筛选。")
        return
    await cq.answer()
    await _render_members(cq.message, state, data.get("directory_term", ""), 1, membership=membership, edit=True)


@router.callback_query(F.data == "admin:members:search")
async def admin_members_search(cq: CallbackQuery, state: FSMContext):
    if not await _members_admin(cq):
        return
    membership = (await state.get_data()).get("directory_filter", "all")
    await cleanup_state(state)
    await state.update_data(directory_filter=membership)
    await state.set_state(AdminStates.member_search)
    await cq.answer()
    await cq.message.answer("输入 Telegram 用户 ID、用户名、昵称或备注。", reply_markup=cancel_kb())


@router.message(AdminStates.member_search, F.chat.type == "private", F.text, ~F.text.startswith("/"))
async def admin_members_find(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    term = message.text.strip()[:100]
    if not term:
        return
    membership = (await state.get_data()).get("directory_filter", "all")
    await state.set_state(None)
    await _render_members(message, state, term, 1, membership=membership)


@router.callback_query(F.data.regexp(r"^admin:members:user:[0-9]{1,19}$"))
async def admin_member_details(cq: CallbackQuery, state: FSMContext):
    if not await _members_admin(cq):
        return
    uid = cq.data.rsplit(":", 1)[-1]
    result = await asyncio.to_thread(_members_data, uid, 1)
    target = next((user for user in result["items"] if user["id_text"] == uid), None)
    if target is None:
        await cq.answer("没有找到该成员。", show_alert=True)
        return
    page = (await state.get_data()).get("directory_page", 1)
    await cq.answer()
    text = (f"<b>{html.escape(_member_label(target))}</b> · <code>{uid}</code>\n\n"
            + "\n".join(html.escape(line) for line in _member_details(target)) + "\n\n时间均为北京时间。")
    await cq.message.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="返回成员列表", callback_data=f"admin:members:page:{page}")],
    ]))


def _write_members_export(path, term, membership):
    with SessionLocal() as session, open(path, "w", encoding="utf-8-sig") as out:
        out.write("成员列表 · 所有时间均为北京时间\n")
        out.write(f"筛选：{config_api.MEMBER_FILTERS[membership]}\n")
        for user in config_api.iter_members(session, term, membership=membership):
            name = " ".join(_member_label(user).split())
            out.write(f"\n{name} · {user['id_text']}\n")
            for line in _member_details(user):
                out.write(" ".join(line.split()) + "\n")


@router.callback_query(F.data == "admin:members:export")
async def admin_members_export(cq: CallbackQuery, state: FSMContext):
    if not await _members_admin(cq):
        return
    from tempfile import TemporaryDirectory
    from pathlib import Path

    data = await state.get_data()
    await cq.answer("正在导出成员列表…")
    with TemporaryDirectory(prefix="members_") as directory:
        path = Path(directory) / "成员列表.txt"
        await asyncio.to_thread(_write_members_export, path, data.get("directory_term", ""),
                                data.get("directory_filter", "all"))
        await cq.message.answer_document(FSInputFile(path))


# ---------------- 添加 / 扣除天数 ----------------


@router.callback_query(F.data == "admin:add")
async def admin_add_start(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()
    await cq.message.edit_text(
        "➕ <b>添加会员天数</b>\n\n" + _PROMPT_USER_DAYS,
        reply_markup=cancel_kb(),
    )
    await state.set_state(AdminStates.adjust_add)


@router.message(AdminStates.adjust_add, F.text)
async def admin_add_input(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return
    parsed = _parse_user_days(message.text)
    if parsed is None:
        await message.answer("格式错误，请按「用户ID或用户名 天数」输入，例如：<code>123456789 30</code>")
        return
    key, days = parsed
    with SessionLocal() as session:
        user = find_user(session, key)
        if user is None:
            await message.answer(f"❌ 找不到用户 <b>{html.escape(key)}</b>（用户需先使用过机器人）。")
            return
        text = add_user_days(session, user, days)
        note_text = (user.note or "").strip()
        if note_text:
            # 备注跟着走：管理员每次动这个用户都能看到自己之前写的备注
            text += f"\n📝 备注：{html.escape(note_text)}"
        notify_text = (
            "🎉 <b>会员到账通知</b>\n\n"
            f"管理员为你增加了 <b>{days} 天</b> 会员时长！\n"
            f"当前会员到期时间：<b>{beijing_str(user.membership_expires_at)}</b>（北京时间）\n\n"
            + (f"📝 备注：{html.escape(note_text)}\n\n" if note_text else "")
            + "感谢你的使用，祝你愉快～"
        )
    await message.answer(text)
    # 通知用户本人（用户屏蔽机器人时静默忽略）
    try:
        await bot.send_message(user.id, notify_text, parse_mode="HTML")
    except Exception:
        pass
    await cleanup_state(state)


@router.callback_query(F.data == "admin:deduct")
async def admin_deduct_start(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()
    await cq.message.edit_text(
        "➖ <b>扣除会员天数</b>\n\n" + _PROMPT_USER_DAYS,
        reply_markup=cancel_kb(),
    )
    await state.set_state(AdminStates.adjust_deduct)


@router.message(AdminStates.adjust_deduct, F.text)
async def admin_deduct_input(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return
    parsed = _parse_user_days(message.text)
    if parsed is None:
        await message.answer("格式错误，请按「用户ID或用户名 天数」输入，例如：<code>@zhangsan 15</code>")
        return
    key, days = parsed
    with SessionLocal() as session:
        user = find_user(session, key)
        if user is None:
            await message.answer(f"❌ 找不到用户 <b>{html.escape(key)}</b>（用户需先使用过机器人）。")
            return
        text = deduct_user_days(session, user, days)
        note_text = (user.note or "").strip()
        if note_text:
            text += f"\n📝 备注：{html.escape(note_text)}"
        user_tg_id = user.id
    await message.answer(text)
    # 也通知用户本人一声（带备注），屏蔽了机器人就静默跳过
    notice = (
        "🔔 <b>会员调整通知</b>\n\n"
        f"管理员扣除了你 <b>{days}</b> 天会员时长。\n"
        + (f"\n📝 备注：{html.escape(note_text)}\n" if note_text else "")
    )
    try:
        await bot.send_message(user_tg_id, notice, parse_mode="HTML")
    except Exception:
        pass
    await cleanup_state(state)


# ---------------- 全站广播 ----------------


@router.callback_query(F.data == "admin:broadcast")
async def admin_broadcast_start(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()
    await cq.message.edit_text(
        "📢 <b>全站广播</b>\n\n请输入要广播的内容（纯文本），将发送给所有使用过机器人的用户。",
        reply_markup=cancel_kb(),
    )
    await state.set_state(AdminStates.broadcast)


@router.message(AdminStates.broadcast, F.text)
async def admin_broadcast_send(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return
    content = (message.text or "").strip()
    if not content:
        await message.answer("广播内容不能为空。")
        return
    with SessionLocal() as session:
        user_ids = list(session.scalars(select(User.id)).all())

    total = len(user_ids)
    if total == 0:
        await message.answer("还没有任何用户。")
        await cleanup_state(state)
        return

    # 先发一条进度消息
    progress_msg = await message.answer(
        f"📢 <b>正在广播…</b>\n\n"
        f"总数：{total} 人\n"
        f"已发送：0 / {total}（成功 0，失败 0）"
    )

    ok_cnt = 0
    fail_blocked = 0    # 被用户屏蔽了
    fail_notfound = 0   # 用户不存在/没聊过
    fail_other = 0      # 其他错误
    BATCH_SIZE = 20
    BATCH_INTERVAL = 1

    for idx, uid in enumerate(user_ids):
        try:
            await bot.send_message(
                uid, f"📢 <b>全站公告</b>\n\n{html.escape(content)}",
                parse_mode="HTML",
            )
            ok_cnt += 1
        except Exception as e:
            err_str = str(e)
            if "bot was blocked" in err_str or "Forbidden" in err_str:
                fail_blocked += 1
            elif "chat not found" in err_str or "not found" in err_str:
                fail_notfound += 1
            else:
                fail_other += 1

        # 每发完一批更新一次进度
        if (idx + 1) % BATCH_SIZE == 0:
            pct = int((idx + 1) / total * 100)
            bar_filled = int(pct / 5)
            bar = "█" * bar_filled + "░" * (20 - bar_filled)
            try:
                await progress_msg.edit_text(
                    f"📢 <b>正在广播…</b>\n\n"
                    f"总数：{total} 人\n"
                    f"已发送：{idx + 1} / {total}\n"
                    f"✅ 成功：{ok_cnt}\n"
                    f"🚫 被屏蔽：{fail_blocked}\n"
                    f"❓ 未找到：{fail_notfound}\n"
                    f"{bar} {pct}%"
                )
            except Exception:
                pass
            await asyncio.sleep(BATCH_INTERVAL)

    # 最终结果
    pct = 100
    bar = "█" * 20
    await progress_msg.edit_text(
        f"📢 <b>广播完成</b>\n\n"
        f"总数：{total} 人\n"
        f"✅ 成功送达：{ok_cnt}\n"
        f"🚫 被用户屏蔽：{fail_blocked}\n"
        f"❓ 用户未找到（删了聊天/没聊过）：{fail_notfound}\n"
        f"⚠️ 其他错误：{fail_other}\n"
        f"{bar} 100%\n\n"
        f"💡 说明：被屏蔽和未找到的用户收不到消息，"
        f"这是 Telegram 的限制——只有主动和 bot 聊过的用户才能被主动发消息。",
        reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
    )
    await cleanup_state(state)


# ---------------- 删除卡密 ----------------


@router.callback_query(F.data == "admin:delcard")
async def admin_delcard_start(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()
    await cq.message.edit_text(
        "🗑️ <b>删除卡密</b>\n\n请输入要删除的卡密：",
        reply_markup=cancel_kb(),
    )
    await state.set_state(AdminStates.delete_card)


@router.message(AdminStates.delete_card, F.text)
async def admin_delcard_input(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return
    with SessionLocal() as session:
        ok, text = delete_card(session, message.text)
    await message.answer(text)
    await cleanup_state(state)


# ---------------- 编辑欢迎语 ----------------


@router.callback_query(F.data == "admin:edit_welcome")
async def admin_edit_welcome_start(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()
    with SessionLocal() as session:
        current = get_config(session, "welcome_text", "")
        current_entities_raw = get_config(session, "welcome_entities", "")

    # 解析 entities
    import json
    from aiogram.types import MessageEntity
    entities = None
    if current_entities_raw:
        try:
            data = json.loads(current_entities_raw)
            entities = [
                MessageEntity(
                    type=item["type"],
                    offset=item["offset"],
                    length=item["length"],
                    url=item.get("url"),
                    language=item.get("language"),
                    custom_emoji_id=item.get("custom_emoji_id"),
                )
                for item in data
            ]
        except Exception:
            entities = None

    # 先提示，再发预览
    await cq.message.edit_text(
        "✏️ <b>编辑欢迎语</b>\n\n"
        "<b>当前欢迎语预览：</b>",
        reply_markup=cancel_kb(),
        parse_mode="HTML",
    )
    if current:
        await cq.message.answer(
            current,
            entities=entities,
        )
    else:
        await cq.message.answer("（当前使用默认欢迎语）")

    await cq.message.answer(
        "────────────\n"
        "请直接发新的欢迎语（带会员表情、加粗、链接等都会自动保留）：\n"
        "发「重置」可恢复默认欢迎语。",
        reply_markup=cancel_kb(),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.edit_welcome)


@router.message(AdminStates.edit_welcome, F.text)
async def admin_edit_welcome_input(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return

    # 用原始文本 + entities，这样能完整保留会员表情、加粗、链接等所有格式
    new_text = (message.text or "").strip()
    if not new_text:
        await message.answer("内容不能为空，请重新发送。")
        return

    # 重置默认
    if new_text == "重置":
        with SessionLocal() as session:
            set_config(session, "welcome_text", "")
            set_config(session, "welcome_entities", "")
        await message.answer("✅ 已恢复默认欢迎语。", reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)))
        await cleanup_state(state)
        return

    # 序列化 entities 为 JSON
    import json
    entities_list = []
    for e in (message.entities or []):
        entities_list.append({
            "type": e.type,
            "offset": e.offset,
            "length": e.length,
            "url": e.url,
            "user": e.user.id if e.user else None,
            "language": e.language,
            "custom_emoji_id": e.custom_emoji_id,
        })

    with SessionLocal() as session:
        set_config(session, "welcome_text", new_text)
        set_config(session, "welcome_entities", json.dumps(entities_list, ensure_ascii=False))

    # 预览效果（直接用原消息转发）
    await message.answer(
        "✅ 欢迎语已保存！效果预览：\n\n────────────"
    )
    await message.answer(
        new_text,
        entities=message.entities,
        reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
    )
    await cleanup_state(state)


# ---------------- 套餐设置 ----------------


@router.callback_query(F.data == "admin:edit_plans")
async def admin_edit_plans_start(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()
    with SessionLocal() as session:
        plans = get_plans(session)

    plan_lines = "\n".join([f"  • {p['days']}天 → {p['price']} USDT" for p in plans])
    await cq.message.edit_text(
        "💎 <b>套餐设置</b>\n\n"
        f"当前套餐：\n{plan_lines}\n\n"
        "────────────\n"
        "请发送新的套餐列表，格式：<code>天数:价格,天数:价格</code>\n"
        "例如：<code>7:1,30:3,90:8,365:25</code>\n\n"
        "发「重置」恢复默认套餐。",
        reply_markup=cancel_kb(),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.edit_plans)


@router.message(AdminStates.edit_plans, F.text)
async def admin_edit_plans_input(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return

    raw = (message.text or "").strip()

    if raw == "重置":
        with SessionLocal() as session:
            set_config(session, "plans", "")
        await message.answer("✅ 已恢复默认套餐。", reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)))
        await cleanup_state(state)
        return

    # 解析格式：7:5,30:15,90:40
    try:
        plans = []
        for item in raw.split(","):
            item = item.strip()
            if not item:
                continue
            days_s, price_s = item.split(":")
            days = int(days_s.strip())
            price = float(price_s.strip())
            if days < 1 or price < 0.01 or not math.isfinite(price):
                raise ValueError("参数不合法")
            plans.append({"days": days, "price": price})
        if not plans:
            raise ValueError("至少一个套餐")
    except Exception:
        await message.answer("格式错误，请按「天数:价格,天数:价格」发送，例如：<code>7:5,30:15,90:40</code>")
        return

    with SessionLocal() as session:
        set_plans(session, plans)

    plan_lines = "\n".join([f"  • {p['days']}天 → ¥{p['price']}" for p in plans])
    await message.answer(
        f"✅ 套餐已保存！当前套餐：\n{plan_lines}",
        reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
    )
    await cleanup_state(state)


# ---------------- 洗数据定价设置 ----------------

@router.callback_query(F.data == "admin:edit_wash_prices")
async def admin_edit_wash_prices_start(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()

    from database import get_wash_price_floor, get_wash_prices
    with SessionLocal() as session:
        prices = get_wash_prices(session)
        floor = get_wash_price_floor(session)

    price_lines = "\n".join(
        [f"  • {p['min_rows']:,} 行以上 → ¥{p['price_per_row']:.4f} 元/行" for p in prices]
    )

    await cq.message.edit_text(
        "💲 <b>洗数据阶梯定价</b>\n\n"
        f"当前定价：\n{price_lines}\n\n"
        f"价格下限：<b>¥{floor:.4f} 元/行</b>（档位单价不得低于该值）\n\n"
        "────────────\n"
        "发送新的定价，格式：<code>行数:单价,行数:单价</code>\n"
        "例如：<code>0:0.0013,100000:0.0010</code>\n\n"
        "发「重置」恢复默认。",
        reply_markup=cancel_kb(),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.edit_wash_prices)


@router.message(AdminStates.edit_wash_prices, F.text)
async def admin_edit_wash_prices_input(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return

    raw = (message.text or "").strip()

    if raw == "重置":
        from database import set_wash_prices, DEFAULT_WASH_PRICES
        with SessionLocal() as session:
            set_wash_prices(session, DEFAULT_WASH_PRICES)
        await message.answer("✅ 已恢复默认定价。", reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)))
        await cleanup_state(state)
        return

    try:
        prices = []
        for item in raw.split(","):
            item = item.strip()
            if not item:
                continue
            rows_s, price_s = item.split(":")
            min_rows = int(rows_s.strip())
            price_per_row = float(price_s.strip())
            if min_rows < 0 or price_per_row <= 0 or not math.isfinite(price_per_row):
                raise ValueError("参数不合法")
            prices.append({"min_rows": min_rows, "price_per_row": price_per_row})
        if not prices:
            raise ValueError("至少一个档位")
    except Exception:
        await message.answer("格式错误，请按「行数:单价,行数:单价」发送，例如：<code>0:0.0018,100000:0.0014</code>")
        return

    # 检查是否低于价格下限
    from database import get_wash_price_floor
    with SessionLocal() as session:
        floor = get_wash_price_floor(session)
    low = [p for p in prices if p["price_per_row"] < floor]
    if low:
        await message.answer(
            f"⚠️ 有档位单价低于价格下限 <b>¥{floor:.4f} 元/行</b>：\n"
            + "\n".join(
                f"  • {p['min_rows']:,} 行以上 → ¥{p['price_per_row']:.4f} 元/行"
                for p in low
            )
            + "\n\n请调整后重发，或先在「洗数据价格下限」中修改下限。",
            parse_mode="HTML",
        )
        return

    from database import set_wash_prices
    with SessionLocal() as session:
        set_wash_prices(session, prices)

    price_lines = "\n".join(
        [f"  • {p['min_rows']:,} 行以上 → ¥{p['price_per_row']:.4f} 元/行" for p in prices]
    )
    await message.answer(
        f"✅ 定价已保存！当前定价：\n{price_lines}",
        reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
    )
    await cleanup_state(state)


# ---------------- 洗数据价格下限 ----------------

@router.callback_query(F.data == "admin:set_price_floor")
async def admin_set_price_floor_start(cq: CallbackQuery, state: FSMContext):
    if not is_super_admin(cq.from_user.id):
        await cq.answer("⛔ 仅总管理员可用", show_alert=True)
        return
    await cq.answer()

    from database import get_wash_price_floor, DEFAULT_WASH_PRICE_FLOOR
    with SessionLocal() as session:
        floor = get_wash_price_floor(session)

    await cq.message.edit_text(
        "💲 <b>洗数据价格下限</b>\n\n"
        f"当前价格下限：<b>¥{floor:.4f} 元/行</b>\n\n"
        "────────────\n"
        "发送新的价格下限（元/行），例如：<code>0.0010</code>\n"
        "设置后，所有洗数据档位单价不得低于该值（已有更低档位会自动按下限计费）。\n\n"
        f"发「重置」恢复默认 ¥{DEFAULT_WASH_PRICE_FLOOR}。",
        reply_markup=cancel_kb(),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.set_price_floor)


@router.message(AdminStates.set_price_floor, F.text)
async def admin_set_price_floor_input(message: Message, state: FSMContext):
    if not is_super_admin(message.from_user.id):
        await message.answer("⛔ 仅总管理员可用")
        await cleanup_state(state)
        return

    raw = (message.text or "").strip()
    if raw == "重置":
        from database import set_wash_price_floor, DEFAULT_WASH_PRICE_FLOOR
        with SessionLocal() as session:
            set_wash_price_floor(session, DEFAULT_WASH_PRICE_FLOOR)
        await message.answer(
            f"✅ 已恢复默认价格下限 ¥{DEFAULT_WASH_PRICE_FLOOR:.4f} 元/行。",
            reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
        )
        await cleanup_state(state)
        return

    try:
        value = float(raw)
        if value <= 0 or not math.isfinite(value):
            raise ValueError
    except Exception:
        await message.answer("格式错误，请输入大于 0 的数字，例如：0.0010")
        return

    from database import set_wash_price_floor
    with SessionLocal() as session:
        set_wash_price_floor(session, value)

    await message.answer(
        f"✅ 洗数据价格下限已设为 <b>¥{value:.4f} 元/行</b>。\n\n"
        "之后设置的洗数据档位单价不得低于该值。",
        reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
    )
    await cleanup_state(state)


# ---------------- 累计洗数据配额 ----------------

@router.callback_query(F.data == "admin:set_wash_quota")
async def admin_set_wash_quota_start(cq: CallbackQuery, state: FSMContext):
    if not is_super_admin(cq.from_user.id):
        await cq.answer("⛔ 仅总管理员可用", show_alert=True)
        return
    await cq.answer()

    from database import get_wash_quota, get_washed_total
    with SessionLocal() as session:
        quota = get_wash_quota(session)
        washed = get_washed_total(session)

    quota_text = f"{quota:,} 行" if quota > 0 else "不限制（0）"
    remain = (quota - washed) if quota > 0 else None
    remain_text = f"{remain:,} 行" if remain is not None else "不限"

    await cq.message.edit_text(
        "📊 <b>累计洗数据配额</b>\n\n"
        f"当前配额：<b>{quota_text}</b>\n"
        f"累计已洗：<b>{washed:,} 行</b>\n"
        f"剩余可洗：<b>{remain_text}</b>\n\n"
        "────────────\n"
        "发送新的累计可洗数据总量（行数），例如：<code>1000000</code>\n"
        "达到上限后将不再接受新的洗数据任务（<code>0</code> 表示不限制）。",
        reply_markup=cancel_kb(),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.set_wash_quota)


@router.message(AdminStates.set_wash_quota, F.text)
async def admin_set_wash_quota_input(message: Message, state: FSMContext):
    if not is_super_admin(message.from_user.id):
        await message.answer("⛔ 仅总管理员可用")
        await cleanup_state(state)
        return

    raw = (message.text or "").strip()
    if raw == "重置":
        from database import set_wash_quota
        with SessionLocal() as session:
            set_wash_quota(session, 0)
        await message.answer(
            "✅ 已恢复不限制（0）。",
            reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
        )
        await cleanup_state(state)
        return

    if not raw.isdigit():
        await message.answer("格式错误，请输入整数行数，例如：1000000（0 表示不限制）")
        return

    value = int(raw)
    from database import set_wash_quota
    with SessionLocal() as session:
        set_wash_quota(session, value)

    if value == 0:
        text = "✅ 累计洗数据配额已设为 <b>不限制</b>。"
    else:
        text = f"✅ 累计洗数据配额已设为 <b>{value:,} 行</b>。"
    await message.answer(
        text,
        reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
    )
    await cleanup_state(state)


# ---------------- 洗数据用量统计 ----------------

@router.callback_query(F.data == "admin:wash_usage")
async def admin_wash_usage(cq: CallbackQuery):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()

    from database import get_washed_breakdown, get_wash_quota
    with SessionLocal() as session:
        charged, pending = get_washed_breakdown(session)
        quota = get_wash_quota(session)
    total = charged + pending

    quota_text = f"{quota:,} 行" if quota > 0 else "不限制"
    remain = (quota - total) if quota > 0 else None
    remain_text = f"{remain:,} 行" if remain is not None else "不限"

    await cq.message.edit_text(
        "📊 <b>洗数据用量统计</b>\n\n"
        f"🧼 累计已洗数据：<b>{total:,} 行</b>\n"
        f"　└ 已完成（已扣费）：{charged:,} 行\n"
        f"　└ 处理中（待扣费）：{pending:,} 行\n\n"
        f"🎯 累计配额：{quota_text}\n"
        f"　└ 剩余可洗：<b>{remain_text}</b>",
        reply_markup=admin_kb(is_super=is_super_admin(cq.from_user.id)),
        parse_mode="HTML",
    )


# ---------------- 管理员管理（仅总管理员） ----------------

def _admin_manage_kb():
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    b = InlineKeyboardBuilder()
    b.button(text="➕ 添加管理员", callback_data="admin:add_admin")
    b.button(text="➖ 删除管理员", callback_data="admin:remove_admin")
    b.button(text="🔙 返回管理面板", callback_data="menu:admin")
    b.adjust(2)
    return b.as_markup()


def _has_explicit_super() -> bool:
    """是否显式配置了总管理员。没配时不允许增删管理员，避免普通管理员互相提权。"""
    from config import settings as _s

    return bool(_s.SUPER_ADMIN_IDS)


@router.callback_query(F.data == "admin:manage_admins")
async def admin_manage_admins(cq: CallbackQuery):
    if not is_super_admin(cq.from_user.id) or not _has_explicit_super():
        await cq.answer(
            "⛔ 需要在 Railway 变量里配置 SUPER_ADMIN_IDS 才能管理管理员",
            show_alert=True,
        )
        return
    await cq.answer()

    from database import SessionLocal, get_admin_ids
    with SessionLocal() as session:
        db_admins = get_admin_ids(session)

    super_admins = settings.SUPER_ADMIN_IDS
    env_admins = settings.ADMIN_IDS

    text = "👥 <b>管理员管理</b>\n\n"
    text += "👑 总管理员（环境变量）：\n" + (
        "\n".join(f"  <code>{i}</code>" for i in super_admins) or "  （未配置）"
    ) + "\n\n"
    text += "🔧 管理员（环境变量 ADMIN_IDS）：\n" + (
        "\n".join(f"  <code>{i}</code>" for i in env_admins) or "  （未配置）"
    ) + "\n\n"
    text += "🗂️ 管理员（数据库动态添加）：\n" + (
        "\n".join(f"  <code>{i}</code>" for i in db_admins) or "  （无）"
    )

    await cq.message.edit_text(text, reply_markup=_admin_manage_kb(), parse_mode="HTML")


@router.callback_query(F.data == "admin:add_admin")
async def admin_add_admin_start(cq: CallbackQuery, state: FSMContext):
    if not is_super_admin(cq.from_user.id):
        await cq.answer("⛔ 仅总管理员可用", show_alert=True)
        return
    await cq.answer()
    await cq.message.edit_text(
        "➕ <b>添加管理员</b>\n\n"
        "发送要添加的管理员 Telegram 数字 ID（@userinfobot 可查询）：\n"
        "例如：<code>123456789</code>",
        reply_markup=cancel_kb(),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.add_admin)


@router.message(AdminStates.add_admin, F.text)
async def admin_add_admin_input(message: Message, state: FSMContext):
    if not is_super_admin(message.from_user.id):
        await message.answer("⛔ 仅总管理员可用")
        await cleanup_state(state)
        return

    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("格式错误，请输入数字 ID。")
        return
    tg_id = int(raw)

    from database import SessionLocal, add_admin_id
    with SessionLocal() as session:
        ok = add_admin_id(session, tg_id)

    if ok:
        text = f"✅ 已将 <code>{tg_id}</code> 设为管理员。"
    else:
        text = f"ℹ️ <code>{tg_id}</code> 已在管理员列表中。"
    await message.answer(text, reply_markup=_admin_manage_kb(), parse_mode="HTML")
    await cleanup_state(state)


@router.callback_query(F.data == "admin:remove_admin")
async def admin_remove_admin_start(cq: CallbackQuery, state: FSMContext):
    if not is_super_admin(cq.from_user.id):
        await cq.answer("⛔ 仅总管理员可用", show_alert=True)
        return
    await cq.answer()
    await cq.message.edit_text(
        "➖ <b>删除管理员</b>\n\n"
        "发送要删除的管理员 Telegram 数字 ID：\n"
        "例如：<code>123456789</code>\n\n"
        "（环境变量里配置的管理员/总管理员无法通过这里删除）",
        reply_markup=cancel_kb(),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.remove_admin)


@router.message(AdminStates.remove_admin, F.text)
async def admin_remove_admin_input(message: Message, state: FSMContext):
    if not is_super_admin(message.from_user.id):
        await message.answer("⛔ 仅总管理员可用")
        await cleanup_state(state)
        return

    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("格式错误，请输入数字 ID。")
        return
    tg_id = int(raw)

    if tg_id in settings.ADMIN_IDS or tg_id in settings.SUPER_ADMIN_IDS:
        await message.answer(
            f"⚠️ <code>{tg_id}</code> 是环境变量配置的管理员/总管理员，无法在这里删除。",
            reply_markup=_admin_manage_kb(),
            parse_mode="HTML",
        )
        await cleanup_state(state)
        return

    from database import SessionLocal, remove_admin_id
    with SessionLocal() as session:
        ok = remove_admin_id(session, tg_id)

    if ok:
        text = f"✅ 已删除管理员 <code>{tg_id}</code>。"
    else:
        text = f"ℹ️ <code>{tg_id}</code> 不在管理员列表中。"
    await message.answer(text, reply_markup=_admin_manage_kb(), parse_mode="HTML")
    await cleanup_state(state)


# ---------------- 绑定洗数据群 ----------------

@router.callback_query(F.data == "admin:bind_wash")
async def admin_bind_wash_start(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()

    with SessionLocal() as session:
        current = get_config(session, "wash_chat_id", "")

    current_name = f"当前绑定：{current}" if current else "未绑定"

    await cq.message.edit_text(
        f"🧼 <b>绑定洗数据群</b>\n\n"
        f"{current_name}\n\n"
        "────────────\n"
        "使用方法：\n"
        "1. 把机器人拉进洗数据群\n"
        "2. 在洗数据群里发命令：<code>/bind_wash</code>\n"
        "3. 我会自动读取群ID并绑定\n\n"
        "把机器人拉进洗数据群后，在群里发 /bind_wash 命令。",
        reply_markup=cancel_kb(),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.bind_wash_chat)


@router.message(Command("bind_wash"))
async def admin_bind_wash_got(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return

    # 必须在群里发这个命令才有用
    if message.chat.type == "private":
        await message.answer("⚠️ 请在洗数据群里发这个命令。")
        return

    chat_id = str(message.chat.id)
    chat_title = message.chat.title or "未知群"

    with SessionLocal() as session:
        set_config(session, "wash_chat_id", chat_id)

    # 小号只监听「绑定的群」，换群后要重启小号才能重新订阅
    try:
        from utils.telethon_client import start_userbot
        await start_userbot(message.bot)
    except Exception as e:
        print(f"⚠️ 重启小号监听失败：{e}")

    await message.answer(
        f"✅ 已绑定洗数据群！\n\n"
        f"群名称：{chat_title}\n"
        f"群ID：{chat_id}\n\n"
        "用户上传的洗数据文件会自动转发到这个群。\n（小号已切换为只监听这个群）",
    )
    # 私聊里发提示
    try:
        from aiogram import Bot
        bot = message.bot
        await bot.send_message(
            chat_id=message.from_user.id,
            text=f"✅ 洗数据群已绑定：{chat_title}（{chat_id}）",
            reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
        )
    except Exception:
        pass
    await cleanup_state(state)


# ---------------- 隐藏掉落：记录后台 / 通知群绑定 / 通知模板 ----------------

@router.callback_query(F.data == "admin:drop_records")
async def admin_drop_records(cq: CallbackQuery):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()

    with SessionLocal() as session:
        stats = get_drop_stats(session)
        records = get_drop_records(session, 30)
        notify_chat = get_drop_notify_chat(session)

    lines = [
        "🎁 <b>掉落记录</b>\n\n"
        f"累计掉落：{stats['total_cnt']} 次 / {stats['total_days']} 天\n"
        f"├ 普通功能：{stats['other_cnt']} 次 / {stats['other_days']} 天\n"
        f"├ 洗数据：{stats['wash_cnt']} 次 / {stats['wash_days']} 天\n"
        f"└ 今日：{stats['today_cnt']} 次 / {stats['today_days']} 天\n\n"
        f"📢 通知群：{'已绑定 ' + notify_chat if notify_chat else '未绑定'}\n"
        "────────────\n"
        "<b>最近掉落：</b>"
    ]
    if not records:
        lines.append("（暂无掉落记录）")
    for r in records:
        who = f"@{r.username}" if r.username else str(r.user_id)
        tag = "🧼" if r.is_wash else "📄"
        lines.append(
            f"{beijing_str(r.created_at)} {tag} {who} · {r.feature} · +{r.days}天"
        )
    await cq.message.edit_text(
        "\n".join(lines),
        reply_markup=admin_kb(is_super=is_super_admin(cq.from_user.id)),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "admin:bind_drop_chat")
async def admin_bind_drop_chat_start(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()

    with SessionLocal() as session:
        current = get_drop_notify_chat(session)
    current_name = f"当前绑定：{current}" if current else "未绑定"

    await cq.message.edit_text(
        f"🎁 <b>绑定抽奖通知群</b>\n\n"
        f"{current_name}\n\n"
        "────────────\n"
        "使用方法：\n"
        "1. 把机器人拉进抽奖通知群\n"
        "2. 在群里发命令：<code>/bind_drop</code>\n"
        "3. 我会自动读取群ID并绑定\n\n"
        "之后有人抽中奖品，通知会自动发到这个群。",
        reply_markup=cancel_kb(),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.bind_drop_chat)


@router.message(Command("bind_drop"))
async def admin_bind_drop_got(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return

    # 必须在群里发这个命令才有用
    if message.chat.type == "private":
        await message.answer("⚠️ 请在抽奖通知群里发这个命令。")
        return

    chat_id = str(message.chat.id)
    chat_title = message.chat.title or "未知群"

    with SessionLocal() as session:
        set_drop_notify_chat(session, chat_id)

    await message.answer(
        f"✅ 已绑定抽奖通知群！\n\n"
        f"群名称：{chat_title}\n"
        f"群ID：{chat_id}\n\n"
        "之后有人抽中奖品，通知会自动发到这个群。",
    )
    # 私聊里发提示
    try:
        await message.bot.send_message(
            chat_id=message.from_user.id,
            text=f"✅ 抽奖通知群已绑定：{chat_title}（{chat_id}）",
            reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
        )
    except Exception:
        pass
    await cleanup_state(state)


@router.callback_query(F.data == "admin:edit_drop_template")
async def admin_edit_drop_template_start(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()

    with SessionLocal() as session:
        current = get_drop_notify_template(session)

    from utils.drops import drop_template_hint
    await cq.message.edit_text(
        "🎁 <b>掉落通知模板</b>\n\n"
        "发送新的模板内容即可（支持换行）。\n\n"
        f"<b>当前模板：</b>\n<code>{html.escape(current)}</code>\n\n"
        f"{drop_template_hint()}",
        reply_markup=cancel_kb(),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.edit_drop_template)


@router.message(AdminStates.edit_drop_template, F.text)
async def admin_edit_drop_template_input(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return

    template = (message.text or "").strip()
    if not template:
        await message.answer("模板不能为空，请重新发送。")
        return

    with SessionLocal() as session:
        set_drop_notify_template(session, template)

    preview = template.format(
        user_id="123456789",
        username="user123",
        feature="文件切割",
        days=5,
        expires="2026-12-31 23:59",
    )
    await message.answer(
        f"✅ 掉落通知模板已更新！\n\n"
        f"<b>预览：</b>\n{preview}",
        reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
        parse_mode="HTML",
    )
    await cleanup_state(state)

# 所有可设置图标的按钮列表
BTN_ICONS_LIST = [
    ("文件切割", "menu:split"),
    ("号码拆包与剔除", "menu:cut"),
    ("图片工具", "menu:image_zip_split"),
    ("解压Zip提取TXT", "menu:zip"),
    ("批量重命名", "menu:rename"),
    ("号码转VCF", "menu:vcf"),
    ("单转双排", "menu:double_row"),
    ("号码去重", "menu:dedup"),
    ("提取手机号", "menu:extract"),
    ("加区号", "menu:addcode"),
    ("号码分类", "menu:classify"),
    ("空号检测", "menu:phonecheck"),
    ("合并文本", "menu:merge"),
    ("催收分包", "menu:sort"),
    ("车牌分包", "menu:plate"),
    ("Excel转txt", "menu:xlsx"),
    ("洗数据", "menu:wash"),
    ("抽奖中心", "menu:lottery"),
    ("会员中心", "menu:membership"),
    ("购买会员", "buy:plans"),
    ("管理面板", "menu:admin"),
    ("预撞库开关", "admin:im_prewash"),
    ("清空撞库库", "admin:imdb_clear"),
    ("绑定抽奖通知群", "admin:bind_drop_chat"),
]


@router.callback_query(F.data == "admin:btn_icons")
async def admin_btn_icons_start(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()

    # 一次读出所有按钮的图标状态
    with SessionLocal() as session:
        icon_map = {}
        for text, key in BTN_ICONS_LIST:
            icon_map[key] = get_config(session, f"btn_icon:{key}", "")

    # 列出所有按钮，每个按钮一个回调
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    b = InlineKeyboardBuilder()
    for text, key in BTN_ICONS_LIST:
        has_icon = icon_map.get(key, "")
        mark = "✅" if has_icon else "⬜"
        try:
            b.button(text=f"{mark} {text}", callback_data=f"btn_icon:set:{key}")
        except Exception:
            b.button(text=f"{mark} {text}", callback_data=f"btn_icon:set:{key}")
    b.button(text="返回管理面板", callback_data="menu:admin")
    b.adjust(1)

    await cq.message.edit_text(
        "🎨 <b>按钮图标设置</b>\n\n"
        "选择要设置会员表情图标的按钮：\n"
        "✅ = 已设置图标\n"
        "⬜ = 未设置图标\n\n"
        "设置后，按钮文字前面会显示你的会员表情。",
        reply_markup=b.as_markup(),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.btn_icon_pick)


@router.callback_query(AdminStates.btn_icon_pick, F.data.startswith("btn_icon:set:"))
async def admin_btn_icon_pick(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()

    btn_key = cq.data.split(":", 2)[2]
    btn_name = next((t for t, k in BTN_ICONS_LIST if k == btn_key), btn_key)

    with SessionLocal() as session:
        current_icon = get_config(session, f"btn_icon:{btn_key}", "")
        current_style = get_config(session, f"btn_style:{btn_key}", "")

    style_names = {"primary": "蓝色", "success": "绿色", "danger": "红色", "": "默认灰色"}
    current_style_name = style_names.get(current_style, current_style or "默认灰色")

    await state.update_data(btn_icon_key=btn_key)
    await cq.message.edit_text(
        f"🎨 <b>设置按钮</b>\n\n"
        f"当前按钮：<b>{btn_name}</b>\n"
        f"当前图标：{'已设置' if current_icon else '未设置'}\n"
        f"当前颜色：{current_style_name}\n\n"
        "────────────\n"
        "<b>设置图标：</b>直接发一个会员表情，我会自动提取 ID 保存。\n\n"
        "<b>设置颜色：</b>点下面的颜色按钮切换。\n\n"
        "发「清除图标」可以去掉图标。",
        parse_mode="HTML",
    )

    # 颜色选择按钮
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    b = InlineKeyboardBuilder()
    b.button(text="🔵 蓝色", callback_data=f"btn_style:set:{btn_key}:primary")
    b.button(text="🟢 绿色", callback_data=f"btn_style:set:{btn_key}:success")
    b.button(text="🔴 红色", callback_data=f"btn_style:set:{btn_key}:danger")
    b.button(text="⚪ 默认灰色", callback_data=f"btn_style:set:{btn_key}:")
    b.button(text="🔙 返回按钮列表", callback_data="admin:btn_icons")
    b.adjust(2)
    await cq.message.answer("选择颜色：", reply_markup=b.as_markup())
    await state.set_state(AdminStates.btn_icon_input)


@router.callback_query(AdminStates.btn_icon_input, F.data.startswith("btn_style:set:"))
async def admin_btn_style_set(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()

    # 格式：btn_style:set:{btn_key}:{style}，注意 btn_key 本身可能包含冒号
    # 所以用 rsplit 从右边分割一次
    data = cq.data[len("btn_style:set:"):]
    if ":" in data:
        btn_key, style = data.rsplit(":", 1)
    else:
        btn_key, style = data, ""

    with SessionLocal() as session:
        set_config(session, f"btn_style:{btn_key}", style)

    # 同步更新内存缓存
    from utils.keyboards import update_btn_style_cache
    update_btn_style_cache(btn_key, style if style else None)

    style_names = {"primary": "蓝色", "success": "绿色", "danger": "红色", "": "默认灰色"}
    await cq.answer(f"✅ 颜色已设为：{style_names.get(style, '默认')}", show_alert=False)


@router.message(AdminStates.btn_icon_input, F.text)
async def admin_btn_icon_input(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return

    data = await state.get_data()
    btn_key = data.get("btn_icon_key")
    if not btn_key:
        await message.answer("出错了，请重新操作。")
        await cleanup_state(state)
        return

    raw = (message.text or "").strip()

    # 清除图标
    if raw == "清除图标":
        with SessionLocal() as session:
            set_config(session, f"btn_icon:{btn_key}", "")
        # 同步更新内存缓存
        from utils.keyboards import update_btn_icon_cache
        update_btn_icon_cache(btn_key, None)
        await message.answer("✅ 已清除该按钮的图标。", reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)))
        await cleanup_state(state)
        return

    # 从消息 entities 里找 custom_emoji_id
    custom_emoji_id = None
    for e in (message.entities or []):
        if e.type == "custom_emoji" and e.custom_emoji_id:
            custom_emoji_id = e.custom_emoji_id
            break

    if not custom_emoji_id:
        await message.answer(
            "⚠️ 没有在你发的消息里找到会员表情。\n\n"
            "请直接发一个会员表情（Premium Emoji）给我，不要加其他文字。"
        )
        return

    with SessionLocal() as session:
        set_config(session, f"btn_icon:{btn_key}", custom_emoji_id)

    # 同步更新内存缓存
    from utils.keyboards import update_btn_icon_cache
    update_btn_icon_cache(btn_key, custom_emoji_id)

    await message.answer(
        f"✅ 已保存！按钮图标已设置为你发的那个会员表情。\n\n"
        "返回主菜单看看效果。",
        reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
    )
    await cleanup_state(state)


def delete_or_cancel_kb() -> InlineKeyboardMarkup:
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    b = InlineKeyboardBuilder()
    b.button(text="🗑️ 删除小号", callback_data="admin:alt_delete")
    b.button(text="❌ 取消", callback_data="admin:home")
    b.adjust(2)
    return b.as_markup()


def alt_login_kb() -> InlineKeyboardMarkup:
    """小号登录入口：扫码或手机号。"""
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    b = InlineKeyboardBuilder()
    b.button(text="📱 扫码登录", callback_data="admin:alt_qr")
    b.button(text="🗑️ 删除小号", callback_data="admin:alt_delete")
    b.button(text="❌ 取消", callback_data="admin:home")
    b.adjust(1, 2)
    return b.as_markup()


# ---------------- 洗数据账单 ----------------

@router.callback_query(F.data == "admin:alt_delete")
async def admin_alt_delete(cq: CallbackQuery):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()

    from database import get_config, delete_config
    with SessionLocal() as session:
        # 删除所有小号相关的配置
        for key in ["alt_session", "alt_username", "alt_user_id", "alt_status"]:
            delete_config(session, key)

    await cq.message.edit_text(
        "🗑️ 小号已删除，所有登录信息已清除。",
        reply_markup=admin_kb(is_super=is_super_admin(cq.from_user.id)),
    )


@router.callback_query(F.data == "admin:wash_orders")
async def admin_wash_orders(cq: CallbackQuery):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()

    from database import WashOrder, User, beijing_str
    from sqlalchemy import select, desc, func

    with SessionLocal() as session:
        orders = session.execute(
            select(WashOrder).where(WashOrder.type.not_in(("image_zip_use", "image_zip_adj", "image_zip_usdt")))
            .order_by(desc(WashOrder.created_at)).limit(20)
        ).scalars().all()

        # 统计：历史数据里扣费有正有负，统一按绝对值汇总，口径与网页后台一致
        def _sum_abs(*types):
            return session.execute(
                select(func.sum(func.abs(WashOrder.cost))).where(WashOrder.type.in_(types))
            ).scalar() or 0

        total_recharge = _sum_abs("recharge")
        total_deduct = _sum_abs("deduct", "image_zip")
        total_refund = _sum_abs("refund")

    if not orders:
        await cq.message.edit_text("暂无洗数据账单。", reply_markup=admin_kb(is_super=is_super_admin(cq.from_user.id)))
        return

    # 查用户名
    user_ids = set(o.user_id for o in orders)
    with SessionLocal() as session:
        users = session.execute(select(User).where(User.id.in_(user_ids))).scalars().all()
        user_map = {u.id: (u.username or u.first_name or str(u.id)) for u in users}

    type_names = {"recharge": "充值", "deduct": "扣费", "refund": "退款", "lottery": "抽奖发放", "image_zip": "图片次数购买"}
    lines = [
        "📊 <b>最近20条洗数据账单</b>\n",
        f"💰 总充值：¥{total_recharge:.2f} | 总扣费：¥{total_deduct:.2f} | 总退款：¥{total_refund:.2f}\n",
        "────────────\n",
    ]
    for o in orders:
        type_name = type_names.get(o.type, o.type)
        # 扣费一律显示为负，其余为正（历史数据符号不一致，统一展示口径）
        sign = "-" if o.type in {"deduct", "image_zip"} else "+"
        uname = user_map.get(o.user_id, str(o.user_id))
        lines.append(
            f"[{type_name}] @{uname}({o.user_id}) | ¥{sign}{abs(float(o.cost or 0)):.4f}\n"
            f"  文件：{html.escape(str(o.filename))} | {o.row_count:,}行\n"
            f"  时间：{beijing_str(o.created_at)}\n"
        )

    # 加下载按钮
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    kb = InlineKeyboardBuilder()
    kb.button(text="📥 下载全部账单", callback_data="wash:download_orders")
    kb.button(text="🔙 返回", callback_data="admin:home")
    kb.adjust(1)

    await cq.message.edit_text(
        "\n".join(lines),
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "wash:download_orders")
async def wash_download_orders(cq: CallbackQuery):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()

    from database import WashOrder, User, beijing_str
    from sqlalchemy import select, desc
    import tempfile
    import os
    import uuid

    with SessionLocal() as session:
        orders = session.execute(
            select(WashOrder).where(WashOrder.type.not_in(("image_zip_use", "image_zip_adj", "image_zip_usdt")))
            .order_by(desc(WashOrder.created_at))
        ).scalars().all()

        user_ids = set(o.user_id for o in orders)
        users = session.execute(select(User).where(User.id.in_(user_ids))).scalars().all()
        user_map = {u.id: (u.username or u.first_name or str(u.id)) for u in users}

    if not orders:
        await cq.answer("暂无账单可下载。", show_alert=True)
        return

    lines = ["洗数据账单导出", f"共 {len(orders)} 条记录", "=" * 50, ""]
    type_names = {"recharge": "充值", "deduct": "扣费", "refund": "退款", "lottery": "抽奖发放", "image_zip": "图片次数购买"}
    for o in orders:
        type_name = type_names.get(o.type, o.type)
        # 统一符号：扣费显示为负，其余为正
        sign = "-" if o.type in {"deduct", "image_zip"} else "+"
        uname = user_map.get(o.user_id, str(o.user_id))
        lines.append(f"[{type_name}] @{uname}({o.user_id})")
        lines.append(f"  金额: ¥{sign}{abs(float(o.cost or 0)):.4f}")
        lines.append(f"  文件: {o.filename}")
        lines.append(f"  行数: {o.row_count:,}")
        lines.append(f"  时间: {beijing_str(o.created_at)}")
        lines.append("-" * 30)

    tmp = os.path.join(tempfile.gettempdir(), f"wash_orders_{uuid.uuid4().hex}.txt")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    try:
        await cq.message.answer_document(
            FSInputFile(tmp, filename="洗数据账单.txt"),
            caption=f"📥 共导出 {len(orders)} 条账单",
        )
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


# ---------------- 洗数据加/扣余额 ----------------

@router.callback_query(F.data == "admin:wash_balance")
async def admin_wash_balance_start(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()

    await cq.message.edit_text(
        "💰 <b>洗数据加/扣余额</b>\n\n"
        "请发送：<code>用户ID或用户名 金额(正数加/负数扣)</code>\n"
        "例如：\n"
        "<code>123456 10</code> → 给用户ID加10元\n"
        "<code>@zhangsan 10</code> → 给用户名加10元\n"
        "<code>123456 -5</code> → 给用户扣5元",
        reply_markup=cancel_kb(),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.wash_balance_input)


@router.message(AdminStates.wash_balance_input, F.text)
async def admin_wash_balance_input(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return

    raw = (message.text or "").strip()
    parts = raw.split()
    if len(parts) != 2:
        await message.answer("格式错误，请按「用户ID或用户名 金额」发送，例如：<code>123456 10</code>")
        return

    user_identifier = parts[0].lstrip("@")
    amount = float(parts[1]) if parts[1].replace("-", "").replace(".", "").isdigit() else 0
    if amount == 0:
        await message.answer("金额格式错误，请输入数字。")
        return

    from database import WashOrder, User, add_wash_balance, deduct_wash_balance, get_wash_balance
    from sqlalchemy import select

    with SessionLocal() as session:
        # 先按数字当用户ID查，不是就按用户名查（不区分大小写）
        if user_identifier.isdigit():
            user_id = int(user_identifier)
            user = session.get(User, user_id)
        else:
            user = session.execute(
                select(User).where(func.lower(User.username) == user_identifier.lower())
            ).scalar_one_or_none()
            user_id = user.id if user else None

        # 数字 ID 不存在时 user 为 None，这里必须先判空，否则下面会崩溃
        if user is None:
            await message.answer("找不到这个用户（用户需先使用过机器人）。")
            await cleanup_state(state)
            return

        user_name = user.username or user.first_name or str(user_id)

        if amount >= 0:
            add_wash_balance(session, user_id, amount)
            type_name = "手动充值"
        else:
            ok = deduct_wash_balance(session, user_id, -amount)
            if not ok:
                balance = get_wash_balance(session, user_id)
                await message.answer(
                    f"⚠️ 扣费失败：该用户余额不足（当前 ¥{balance:.4f}），未记录扣费。"
                )
                await cleanup_state(state)
                return
            type_name = "手动扣费"

        balance = get_wash_balance(session, user_id)

        # 记录账单
        order = WashOrder(
            user_id=user_id,
            filename=type_name,
            row_count=0,
            cost=amount,
            type="recharge" if amount >= 0 else "deduct",
        )
        session.add(order)
        session.commit()

    sign = "+" if amount >= 0 else ""
    await message.answer(
        f"✅ 已操作！\n\n"
        f"用户：@{user_name}（{user_id}）\n"
        f"操作金额：¥{sign}{amount:.4f}\n"
        f"当前余额：¥{balance:.4f} 元",
        reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
    )
    # 加余额时通知用户本人（扣费不通知；用户屏蔽机器人时静默忽略）
    if amount >= 0:
        try:
            await bot.send_message(
                user_id,
                "💰 <b>余额到账通知</b>\n\n"
                f"管理员为你充值了 <b>¥{amount:.4f}</b> 洗数据余额！\n"
                f"当前洗数据余额：<b>¥{balance:.4f}</b> 元\n\n"
                "可用于「洗数据」功能，祝你使用愉快～",
                parse_mode="HTML",
            )
        except Exception:
            pass
    await cleanup_state(state)


# ---------------- 小号登录 ----------------

@router.message(Command("备注", "note"))
async def admin_note_cmd(message: Message):
    """管理员：查看 / 设置某个用户的备注（后台那个备注字段，同一个）。

    用法：
    /备注 8253614014          看这个用户的备注和概况
    /备注 8253614014 老客户    设置备注（发空内容就是清空：/备注 8253614014 -）
    """
    if not is_admin(message.from_user.id):
        return

    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 2:
        await message.answer(
            "📝 <b>用户备注</b>\n\n"
            "查看：<code>/备注 8253614014</code>\n"
            "设置：<code>/备注 8253614014 老客户/渠道A</code>\n"
            "清空：<code>/备注 8253614014 -</code>\n\n"
            "备注会显示在：后台成员列表、<code>/交付</code> 查单、"
            "调整余额/天数时发给用户的通知里。",
            parse_mode="HTML",
        )
        return

    key = parts[1].strip()
    new_note = parts[2].strip() if len(parts) > 2 else None
    if new_note == "-":
        new_note = ""

    with SessionLocal() as session:
        user = find_user(session, key)
        if user is None:
            await message.answer(
                f"❌ 找不到用户 <b>{html.escape(key)}</b>（用户需先使用过机器人）。",
                parse_mode="HTML",
            )
            return
        if new_note is not None:
            user.note = str(new_note)[:255]
            session.commit()
        note = (user.note or "").strip()
        uid = user.id
        member = f"{remaining_days(user)} 天" if is_member(user) else "无会员"
        wash = float(user.wash_balance or 0)
        cash = float(user.cash_balance or 0)

    head = f"📝 <b>用户 {uid}</b>\n\n· 会员：{member}\n· 洗数据余额：¥{wash:.4f}\n· 用户余额：¥{cash:.4f}"
    if new_note is not None:
        head += f"\n\n✅ 备注已{'清空' if note == '' else '保存'}：{html.escape(note) or '（空）'}"
    else:
        head += f"\n\n📝 当前备注：{html.escape(note) if note else '（还没写）'}"
        head += "\n\n要改就发：<code>/备注 " + str(uid) + " 内容</code>"
    await message.answer(head, parse_mode="HTML")


@router.message(Command("userbot", "小号"))
async def cmd_userbot(message: Message):
    """小号状态与强制接管（管理员）。"""
    from database import get_config
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        await message.answer("⛔ 仅管理员可用。")
        return

    from utils import telethon_client as tc

    with SessionLocal() as session:
        status = get_config(session, "alt_status", "unknown")
        username = get_config(session, "alt_username", "")
        uid = get_config(session, "alt_user_id", "")
        session_str = get_config(session, "alt_session", "")

    if not session_str:
        await message.answer(
            "👤 <b>小号状态</b>\n\n还没登录小号。\n请到管理面板「小号登录」完成登录。",
            reply_markup=alt_login_resend_kb(),
        )
        return

    owner = ""
    if session_str:
        key = tc._session_key(session_str)
        iid, ts = tc._read_owner(key)
        if iid:
            ago = int(time.time() - ts)
            mine = "（本实例）" if iid == tc._INSTANCE_ID else ""
            owner = f"\n占用实例：<code>{iid[:8]}</code>{mine}，{ago} 秒前心跳"

    connected = bool(tc.userbot and tc.userbot.is_connected())
    # 自愈：客户端确实连着就以实际连接为准，别让面板停留在旧状态
    # （部署时旧容器退出可能把「离线」写回数据库，新容器其实已经连上了）
    if connected and status != "online":
        try:
            with SessionLocal() as session:
                set_config(session, "alt_status", "online")
            status = "online"
        except Exception:
            pass
    status_text = {
        "online": "✅ 在线",
        "waiting": "⏳ 等待接管（另一个实例占着）",
        "offline": "⚠️ 离线",
        "conflict": "⛔ 被占用",
    }.get(status, status)

    await message.answer(
        f"👤 <b>小号状态</b>\n\n"
        f"状态：{status_text}\n"
        f"连接：{'已连接' if connected else '未连接'}\n"
        f"账号：@{username or '未知'}（{uid or '-'}）"
        f"{owner}\n\n"
        "如果一直被占用，点「🔑 强制接管并重连」即可（旧实例会被踢下线）。",
        reply_markup=userbot_kb(),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "userbot:takeover")
async def cb_userbot_takeover(cq: CallbackQuery, bot: Bot):
    from utils.roles import is_admin

    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 仅管理员可用", show_alert=True)
        return
    await cq.answer("正在强制接管…")
    from utils import telethon_client as tc

    ok = False
    try:
        ok = await tc.force_takeover(bot)
    except Exception as e:
        await cq.message.answer(f"⚠️ 接管失败：{str(e)[:150]}")
        return
    await cq.message.answer(
        "✅ 已强制接管，小号正在重连。" if ok else "⚠️ 已抢到占用权，但连接还没建立，请稍等或重新登录。"
    )


@router.callback_query(F.data == "admin:alt_login")
async def admin_alt_login_start(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    await cq.answer()

    from database import get_config
    with SessionLocal() as session:
        session_str = get_config(session, "alt_session", "")
        alt_status = get_config(session, "alt_status", "unknown")
        alt_username = get_config(session, "alt_username", "")
        alt_user_id = get_config(session, "alt_user_id", "")

    if not settings.TELETHON_API_ID or not settings.TELETHON_API_HASH:
        await cq.message.edit_text(
            "⚠️ 请先在环境变量配置：\n"
            "<code>TELETHON_API_ID</code>\n"
            "<code>TELETHON_API_HASH</code>",
            reply_markup=admin_kb(is_super=is_super_admin(cq.from_user.id)),
            parse_mode="HTML",
        )
        return

    if session_str and alt_status == "online":
        status = "✅ 已登录（在线）"
    elif session_str:
        status = "⚠️ 已登录但离线"
    else:
        status = "❌ 未登录"

    info_text = ""
    if alt_username:
        info_text = f"\n用户名：@{alt_username}\nID：{alt_user_id}"

    await cq.message.edit_text(
        f"👤 <b>小号登录</b>\n\n"
        f"状态：{status}\n"
        f"{info_text}\n\n"
        "────────────\n"
        "<b>方式一：扫码登录</b>（推荐）\n"
        "点下面的「📱 扫码登录」，用手机 Telegram 扫一下即可。\n\n"
        "<b>方式二：手机号登录</b>\n"
        "发送你的小号手机号（带国家码）：\n"
        "例如：<code>+8613800138000</code>\n"
        "然后会发送验证码到小号，再发验证码登录。",
        reply_markup=alt_login_kb(),
        parse_mode="HTML",
    )
    await state.set_state(AdminStates.alt_login_step1)


# ---------------- 小号扫码登录 ----------------

_QR_LOGINS: dict[int, dict] = {}


async def _qr_close(client) -> None:
    try:
        await client.disconnect()
    except Exception:
        pass


def _qr_cancel(admin_id: int) -> None:
    item = _QR_LOGINS.pop(admin_id, None)
    if not item:
        return
    item["cancelled"] = True
    task = item.get("task")
    if task and not task.done():
        task.cancel()
    client = item.get("client")
    if client is not None:
        asyncio.create_task(_qr_close(client))


def _qr_png(url: str) -> bytes:
    """把 tg://login?token=... 渲染成 PNG（segno 纯 Python，无额外依赖）。"""
    import io

    import segno

    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="png", scale=8, border=2)
    return buf.getvalue()


@router.callback_query(F.data == "admin:alt_qr")
async def admin_alt_qr_start(cq: CallbackQuery, state: FSMContext, bot: Bot):
    """扫码登录小号：生成二维码 → 轮询是否已扫 → 成功后保存会话。"""
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    if not settings.TELETHON_API_ID or not settings.TELETHON_API_HASH:
        await cq.answer("未配置 TELETHON_API_ID / TELETHON_API_HASH", show_alert=True)
        return
    await cq.answer("正在生成二维码…")

    _qr_cancel(cq.from_user.id)
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        client = TelegramClient(
            StringSession(),
            settings.TELETHON_API_ID,
            settings.TELETHON_API_HASH,
        )
        await client.connect()
        qr = await client.qr_login()
    except Exception as e:
        await cq.message.answer(f"⚠️ 生成二维码失败：{str(e)[:150]}")
        return

    from aiogram.types import BufferedInputFile
    from aiogram.utils.keyboard import InlineKeyboardBuilder

    kb = InlineKeyboardBuilder()
    kb.button(text="❌ 取消扫码", callback_data="admin:alt_qr_cancel")
    kb.adjust(1)
    msg = await cq.message.answer_photo(
        BufferedInputFile(_qr_png(qr.url), filename="qr.png"),
        caption=(
            "📱 <b>扫码登录小号</b>\n\n"
            "手机 Telegram → 设置 → 设备 → 扫描二维码。\n"
            "二维码约 25 秒自动刷新，扫完会自动继续。"
        ),
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )
    _QR_LOGINS[cq.from_user.id] = {
        "client": client,
        "cancelled": False,
        "task": None,
    }
    task = asyncio.create_task(
        _qr_wait_loop(cq.from_user.id, client, qr, msg, state, bot)
    )
    _QR_LOGINS[cq.from_user.id]["task"] = task


async def _qr_wait_loop(admin_id, client, qr, msg, state, bot):
    """等扫码：超时就刷新二维码，扫成功就保存会话并启动小号。"""
    from aiogram.types import BufferedInputFile
    from telethon.errors import SessionPasswordNeededError

    item = _QR_LOGINS.get(admin_id)
    for attempt in range(20):  # 约 8 分钟
        if not item or item.get("cancelled"):
            return
        try:
            me = await qr.wait(timeout=25)

            session_str = client.session.save()
            from database import set_config

            with SessionLocal() as session:
                set_config(session, "alt_session", session_str)
                set_config(session, "alt_username", me.username or "")
                set_config(session, "alt_user_id", str(me.id))
                set_config(session, "alt_status", "online")

            await msg.answer(
                "✅ 扫码登录成功！\n\n"
                f"用户名：@{me.username or '无'}\n"
                f"名字：{me.first_name}\n\n"
                "洗数据中转已自动启动。"
            )
            try:
                await client.disconnect()
            except Exception:
                pass
            from utils.telethon_client import start_userbot

            asyncio.create_task(start_userbot(bot, force=True))
            _QR_LOGINS.pop(admin_id, None)
            return

        except asyncio.TimeoutError:
            try:
                await qr.recreate()
            except Exception as e:
                await msg.answer(
                    f"⚠️ 二维码刷新失败：{str(e)[:120]}\n\n请重新点「📱 扫码登录」。"
                )
                break
            try:
                await msg.answer_photo(
                    BufferedInputFile(_qr_png(qr.url), filename="qr.png"),
                    caption=f"🔄 二维码已刷新（{attempt + 2}/20），扫这张。",
                )
            except Exception:
                pass

        except SessionPasswordNeededError:
            await state.update_data(alt_client=client)
            await state.set_state(AdminStates.alt_login_step3)
            await msg.answer("🔐 小号开了两步验证，请把两步验证密码发我。")
            _QR_LOGINS.pop(admin_id, None)
            return

        except Exception as e:
            await msg.answer(f"⚠️ 扫码登录失败：{str(e)[:150]}")
            break

    try:
        await client.disconnect()
    except Exception:
        pass
    _QR_LOGINS.pop(admin_id, None)


@router.callback_query(F.data == "admin:alt_qr_cancel")
async def admin_alt_qr_cancel(cq: CallbackQuery):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    _qr_cancel(cq.from_user.id)
    await cq.answer("已取消")
    try:
        await cq.message.edit_caption(caption="❌ 已取消扫码登录")
    except Exception:
        pass


@router.message(AdminStates.alt_login_step1, F.text)
async def admin_alt_login_step1(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return

    phone = (message.text or "").strip()

    if not phone.startswith("+"):
        await message.answer("手机号格式不对，请带国家码，例如：+8613800138000")
        return

    # 发送验证码
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        client = TelegramClient(StringSession(), settings.TELETHON_API_ID, settings.TELETHON_API_HASH)
        await client.connect()
        sent = await client.send_code_request(phone)
        await state.update_data(alt_client=client, alt_phone=phone, alt_sent=sent)
        await message.answer(
            "✅ 验证码已发送到你的小号 Telegram！\n\n"
            "请把验证码发给我（<b>5 分钟内有效</b>）。\n"
            "如果过期了，点下面按钮重发，不用重新输手机号。",
            reply_markup=alt_login_resend_kb(),
            parse_mode="HTML",
        )
        await state.set_state(AdminStates.alt_login_step2)
    except Exception as e:
        await message.answer(f"⚠️ 发送验证码失败：{e}", reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)))
        await cleanup_state(state)


@router.callback_query(F.data == "admin:alt_resend")
async def admin_alt_resend(cq: CallbackQuery, state: FSMContext):
    """重新发送验证码（旧码会作废，用新的即可）。"""
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔ 无权限", show_alert=True)
        return
    data = await state.get_data()
    phone = data.get("alt_phone")
    client = data.get("alt_client")
    if not phone:
        await cq.answer("请先重新开始，输入手机号", show_alert=True)
        return
    await cq.answer("正在重新发送…")
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        # 旧 client 可能已经断开，重开一个更稳
        try:
            if client:
                await client.disconnect()
        except Exception:
            pass
        client = TelegramClient(
            StringSession(), settings.TELETHON_API_ID, settings.TELETHON_API_HASH
        )
        await client.connect()
        sent = await client.send_code_request(phone)
        await state.update_data(alt_client=client, alt_sent=sent)
        await cq.message.edit_text(
            "📨 新的验证码已发送，请用<b>最新</b>那条验证码（旧的已失效）。",
            reply_markup=alt_login_resend_kb(),
            parse_mode="HTML",
        )
    except Exception as e:
        await cq.message.edit_text(
            f"⚠️ 重新发送失败：{str(e)[:150]}\n\n可以点「取消」后重新走一遍。",
            reply_markup=alt_login_resend_kb(),
        )


@router.message(AdminStates.alt_login_step2, F.text)
async def admin_alt_login_step2(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return

    code = (message.text or "").strip()
    data = await state.get_data()
    client: TelegramClient = data.get("alt_client")
    phone = data.get("alt_phone")
    sent = data.get("alt_sent")

    if not client or not phone:
        await message.answer("⚠️ 会话过期，请重新开始。", reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)))
        await cleanup_state(state)
        return

    try:
        await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
        # 登录成功
        session_str = client.session.save()
        me = await client.get_me()

        from database import set_config
        with SessionLocal() as session:
            set_config(session, "alt_session", session_str)
            set_config(session, "alt_username", me.username or "")
            set_config(session, "alt_user_id", str(me.id))

        await message.answer(
            f"✅ 小号登录成功！\n\n"
            f"用户名：@{me.username or '无'}\n"
            f"名字：{me.first_name}\n\n"
            "洗数据中转已自动启动。",
            reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
        )
        await client.disconnect()

        # 自动启动小号客户端（bot 由 aiogram 自动注入）
        # force=True：刚登录的新 session，旧实例的占用权必须让出来
        from utils.telethon_client import start_userbot
        asyncio.create_task(start_userbot(bot, force=True))
    except Exception as e:
        from telethon.errors import (
            PhoneCodeExpiredError,
            PhoneCodeInvalidError,
            SessionPasswordNeededError,
        )

        # 验证码过期：自动重发一个新的，留在输入状态，不用从头再来
        if isinstance(e, PhoneCodeExpiredError):
            try:
                sent = await client.send_code_request(phone)
                await state.update_data(alt_sent=sent)
                await message.answer(
                    "⏰ 验证码过期了，已自动重发一条新的。\n\n"
                    "请用<b>最新</b>收到的那条验证码（旧码已作废）。",
                    reply_markup=alt_login_resend_kb(),
                    parse_mode="HTML",
                )
            except Exception as e2:
                await message.answer(
                    f"⚠️ 验证码过期，自动重发也失败了：{str(e2)[:120]}\n\n"
                    "请点「取消」后重新开始登录。"
                )
                await cleanup_state(state)
            return

        # 验证码输错：留在输入状态，让用户重新输
        if isinstance(e, PhoneCodeInvalidError):
            await message.answer(
                "❌ 验证码不对，请重新输入（注意是<b>最新</b>收到的那条）。",
                reply_markup=alt_login_resend_kb(),
                parse_mode="HTML",
            )
            return

        # 遇到两步验证
        if isinstance(e, SessionPasswordNeededError) or "Two-step" in str(e) or "password" in str(e):
            await message.answer(
                "🔐 你的小号开了两步验证，请输入两步验证密码："
            )
            await state.update_data(alt_client=client, alt_phone=phone, alt_sent=sent)
            await state.set_state(AdminStates.alt_login_step3)
            return
        await message.answer(f"⚠️ 登录失败：{e}\n\n请重新开始。", reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)))
        try:
            await client.disconnect()
        except Exception:
            pass
    await cleanup_state(state)


@router.message(AdminStates.alt_login_step3, F.text)
async def admin_alt_login_step3(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ 无权限")
        await cleanup_state(state)
        return

    password = (message.text or "").strip()
    data = await state.get_data()
    client: TelegramClient = data.get("alt_client")

    if not client:
        await message.answer("⚠️ 会话过期，请重新开始。", reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)))
        await cleanup_state(state)
        return

    try:
        await client.sign_in(password=password)
        session_str = client.session.save()
        me = await client.get_me()

        from database import set_config
        with SessionLocal() as session:
            set_config(session, "alt_session", session_str)
            set_config(session, "alt_username", me.username or "")
            set_config(session, "alt_user_id", str(me.id))

        await message.answer(
            f"✅ 小号登录成功！\n\n"
            f"用户名：@{me.username or '无'}\n"
            f"名字：{me.first_name}\n\n"
            "洗数据中转已自动启动。",
            reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)),
        )
        await client.disconnect()

        # 自动启动小号客户端（bot 由 aiogram 自动注入）
        from utils.telethon_client import start_userbot
        asyncio.create_task(start_userbot(bot, force=True))
    except Exception as e:
        from telethon.errors import PasswordHashInvalidError
        if isinstance(e, PasswordHashInvalidError):
            await message.answer(f"⚠️ 密码错误：{e}\n\n请重新开始。", reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)))
        else:
            await message.answer(f"⚠️ 登录处理失败：{e}\n\n请重新开始。", reply_markup=admin_kb(is_super=is_super_admin(message.from_user.id)))
        try:
            await client.disconnect()
        except Exception:
            pass
    await cleanup_state(state)
