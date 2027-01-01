"""Administrator lookup and adjustment of image processing credits."""
import asyncio
import html
from secrets import token_hex

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from services import image_zip_billing as billing, vip_membership as vip
from states import AdminStates, ImageZipSplitStates, LetterStates
from utils.helpers import cleanup_state
from utils.keyboards import cancel_kb
from utils.roles import is_admin


router = Router(name="image_credit_admin")


async def _admin(user_id):
    return await asyncio.to_thread(is_admin, user_id)


async def _show(message, user_id, before=None):
    try:
        result = await asyncio.to_thread(billing.credit_history, user_id, before=before, limit=8)
    except ValueError as exc:
        await message.answer(str(exc), parse_mode=None, reply_markup=cancel_kb())
        return False
    title = html.escape(result["name"] or result["username"] or "用户")
    expiry = result["image_membership_expires_at"]
    member = f"{expiry}（北京时间）" if expiry else "未开通"
    if expiry and not result["image_membership_active"]:
        member += " · 已到期"
    lines = [f"<b>用户图片权益</b>\n{title} · <code>{user_id}</code>",
             f"图片会员到期：{member}", f"剩余 <b>{result['credits']:,}</b> 次", "\n<b>次数记录</b>"]
    for row in result["records"]:
        delta = f"{row['delta']:+,} 次" if row["delta"] is not None else "次数未知"
        amount = f" · ¥{row['amount']:.2f}" if row["amount"] is not None else ""
        lines.append(f"{row['time']} · {row['type']} · {delta}{amount}\n{html.escape(row['detail'][:120])}")
    if not result["records"]:
        lines.append("暂无记录。")
    buttons = [[InlineKeyboardButton(text="增加次数", callback_data=f"imgcredits:add:{user_id}"),
                InlineKeyboardButton(text="扣除次数", callback_data=f"imgcredits:subtract:{user_id}")]]
    if result["next_before"]:
        buttons.append([InlineKeyboardButton(text="更早记录", callback_data=f"imgcredits:history:{user_id}:{result['next_before']}")])
    if before:
        buttons.append([InlineKeyboardButton(text="最新记录", callback_data=f"imgcredits:history:{user_id}:0")])
    buttons.append([InlineKeyboardButton(text="查询其他用户", callback_data="admin:image_credits"),
                    InlineKeyboardButton(text="返回管理面板", callback_data="admin:home")])
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    return True


@router.callback_query(F.data == "admin:image_credits")
async def start_lookup(cq: CallbackQuery, state: FSMContext):
    if not await _admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    if await state.get_state() in {ImageZipSplitStates.receiving.state, ImageZipSplitStates.sending.state}:
        await cq.answer("当前图片任务正在处理。", show_alert=True)
        return
    await cleanup_state(state)
    await state.set_state(AdminStates.image_credit_lookup)
    await cq.answer()
    await cq.message.answer("请输入要查询的 Telegram 用户 ID。", reply_markup=cancel_kb())


@router.message(AdminStates.image_credit_lookup, F.text)
async def lookup_user(message: Message, state: FSMContext):
    if not await _admin(message.from_user.id):
        return
    try:
        user_id = billing.parse_user_id(message.text)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    if await _show(message, user_id):
        await state.update_data(image_credit_user=user_id)


@router.callback_query(AdminStates.image_credit_lookup, F.data.regexp(r"^imgcredits:history:\d{1,19}:\d{1,19}$"))
async def more_history(cq: CallbackQuery, state: FSMContext):
    if not await _admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    user_id = (await state.get_data()).get("image_credit_user")
    _, _, button_user, before = cq.data.split(":")
    if await state.get_state() != AdminStates.image_credit_lookup.state or str(user_id) != button_user:
        await cq.answer("请先查询用户。", show_alert=True)
        return
    await cq.answer()
    await _show(cq.message, user_id, int(before) or None)


@router.callback_query(AdminStates.image_credit_lookup, F.data.regexp(r"^imgcredits:(add|subtract):\d{1,19}$"))
async def ask_adjustment(cq: CallbackQuery, state: FSMContext):
    if not await _admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    user_id = (await state.get_data()).get("image_credit_user")
    _, action, button_user = cq.data.split(":")
    if await state.get_state() != AdminStates.image_credit_lookup.state or str(user_id) != button_user:
        await cq.answer("请先查询用户。", show_alert=True)
        return
    direction = 1 if action == "add" else -1
    await state.update_data(image_credit_direction=direction)
    await state.set_state(AdminStates.image_credit_amount)
    await cq.answer()
    action = "增加" if direction == 1 else "扣除"
    await cq.message.answer(f"用户 {user_id}，请输入要{action}的次数和可选备注，例如 <code>5 活动赠送</code>。",
                            parse_mode="HTML", reply_markup=cancel_kb())


@router.message(AdminStates.image_credit_amount, F.text)
async def review_adjustment(message: Message, state: FSMContext):
    if not await _admin(message.from_user.id):
        return
    if await state.get_state() != AdminStates.image_credit_amount.state:
        return
    data = await state.get_data()
    parts = (message.text or "").strip().split(maxsplit=1)
    try:
        amount = billing.parse_adjustment(parts[0] if parts else "")
        if amount < 0:
            raise ValueError("请直接输入要调整的正整数。")
    except ValueError as exc:
        await message.answer(str(exc))
        return
    token = token_hex(12)
    delta = amount * data["image_credit_direction"]
    note = parts[1][:100] if len(parts) > 1 else ""
    await state.update_data(image_credit_quote=(token, delta, note))
    await state.set_state(AdminStates.image_credit_confirm)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="确认调整", callback_data=f"imgcredits:apply:{token}")],
        [InlineKeyboardButton(text="取消", callback_data="cancel")],
    ])
    await message.answer(f"确认给用户 {data['image_credit_user']} 调整 {delta:+,} 次？",
                         reply_markup=keyboard)


@router.callback_query(F.data.startswith("imgcredits:apply:"))
async def apply_adjustment(cq: CallbackQuery, state: FSMContext):
    if not await _admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    data = await state.get_data()
    quote = data.get("image_credit_quote")
    if not quote or quote[0] != cq.data.rsplit(":", 1)[-1] or await state.get_state() != AdminStates.image_credit_confirm.state:
        await cq.answer("确认已过期，请重新查询用户。", show_alert=True)
        return
    await state.update_data(image_credit_quote=None)
    await state.set_state(AdminStates.image_credit_lookup)
    await cq.answer()
    user_id = data["image_credit_user"]
    try:
        credits = await asyncio.to_thread(billing.adjust_credits, user_id, quote[1], f"Telegram:{cq.from_user.id}", quote[2], quote[0])
    except ValueError as exc:
        await cq.message.answer(str(exc), parse_mode=None)
    else:
        await cq.message.answer(f"✅ 已调整 {quote[1]:+,} 次，剩余 {credits:,} 次。")
    await _show(cq.message, user_id)


@router.callback_query(F.data == "admin:image_member_add")
async def start_image_membership(cq: CallbackQuery, state: FSMContext):
    if not await _admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    if await state.get_state() in {ImageZipSplitStates.receiving.state, ImageZipSplitStates.sending.state,
                                    LetterStates.receiving.state, LetterStates.generating.state}:
        await cq.answer("当前图片任务正在处理。", show_alert=True)
        return
    await cleanup_state(state)
    await state.set_state(AdminStates.image_membership_add)
    await cq.answer()
    await cq.message.answer("请输入 Telegram 用户 ID 和要增加的天数，例如 <code>123456789 30</code>。",
                            parse_mode="HTML", reply_markup=cancel_kb())


@router.message(AdminStates.image_membership_add, F.text, ~F.text.startswith("/"))
async def review_image_membership(message: Message, state: FSMContext):
    if not await _admin(message.from_user.id) or await state.get_state() != AdminStates.image_membership_add.state:
        return
    try:
        parts = message.text.split()
        if len(parts) != 2:
            raise ValueError("请按「用户 ID 天数」输入，例如 123456789 30。")
        user_id = billing.parse_user_id(parts[0])
        days = vip.parse_image_days(parts[1])
        user = await asyncio.to_thread(billing.credit_history, user_id, limit=1)
    except ValueError as exc:
        await message.answer(str(exc), parse_mode=None)
        return
    if await state.get_state() != AdminStates.image_membership_add.state:
        return
    token = token_hex(12)
    await state.update_data(image_membership_quote=(token, user_id, days))
    await state.set_state(AdminStates.image_membership_confirm)
    name = user["name"] or user["username"] or "用户"
    expiry = user["image_membership_expires_at"] or "未开通"
    await message.answer(
        f"确认给 {name}（{user_id}）增加 {days:,} 天图片会员？\n当前到期：{expiry}",
        parse_mode=None,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="确认增加", callback_data=f"imgmember:add:{token}")],
            [InlineKeyboardButton(text="取消", callback_data="cancel")],
        ]),
    )


@router.callback_query(F.data.regexp(r"^imgmember:add:[a-f0-9]{24}$"))
async def apply_image_membership(cq: CallbackQuery, state: FSMContext):
    if not await _admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    token = cq.data.rsplit(":", 1)[-1]
    quote = (await state.get_data()).get("image_membership_quote")
    if not quote or quote[0] != token or await state.get_state() != AdminStates.image_membership_confirm.state:
        await cq.answer("该确认已处理或已过期。", show_alert=True)
        return
    await state.clear()
    await cq.answer()
    _, user_id, days = quote
    try:
        result = await asyncio.to_thread(vip.add_image_membership_days, user_id, days, f"Telegram:{cq.from_user.id}", token)
    except ValueError as exc:
        await cq.message.answer(str(exc), parse_mode=None)
        return
    await cq.message.answer(
        f"✅ 已给用户 {user_id} 增加 {days:,} 天图片会员。\n"
        f"图片会员到期：{result['image_membership_expires_at']}（北京时间）。",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="继续增加", callback_data="admin:image_member_add")],
            [InlineKeyboardButton(text="返回管理面板", callback_data="admin:home")],
        ]),
    )
