"""购买会员：选套餐 → 下单 → 支付 → 自动开通。"""
import asyncio
import logging
import uuid
from decimal import Decimal

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from config import settings
from database import (
    PaymentOrder,
    SessionLocal,
    get_or_create_user,
    get_plans,
)
from services import image_zip_payment as wallet, letter_payment, vip_membership as vip
from states import AdminStates, ImageZipSplitStates
from utils.dali_client import get_client
from utils.helpers import cleanup_state
from utils.keyboards import cancel_kb, menu_kb
from utils.pay_credit import credit_order
from utils.payment_wake import wake_payment_loop
from utils.roles import is_admin

router = Router(name="buy")
logger = logging.getLogger(__name__)


def plans_kb(plans: list[dict], vip_price=None):
    b = InlineKeyboardBuilder()
    for p in plans:
        b.button(
            text=(f"普通月卡 - {p['price']} USDT" if p["days"] == 30 else f"普通{p['days']}天 - {p['price']} USDT"),
            callback_data=f"buy:plan:{p['days']}:{p['price']}",
        )
    # OKPay 收款入口（配了商户号才显示）
    okpay_ready = False
    try:
        from utils.okaypay_client import is_configured as _okpay_ready
        okpay_ready = _okpay_ready()
    except Exception:
        okpay_ready = False
    if okpay_ready:
        b.button(text="🔵 用 OKPay 支付", callback_data="okpay:plans")
    b.adjust(2)
    b.row(
        InlineKeyboardButton(text=f"VIP 月卡 · {vip_price:.2f} USDT" if vip_price is not None else "VIP 月卡",
                             callback_data="vip:quote:full"),
        InlineKeyboardButton(text="普通月卡补差价", callback_data="vip:quote:upgrade"),
    )
    b.row(InlineKeyboardButton(text="🔙 返回主菜单", callback_data="menu:home"))
    return b.as_markup()


@router.callback_query(F.data == "buy:plans")
async def show_plans(cq: CallbackQuery):
    with SessionLocal() as session:
        plans = get_plans(session)
        vip_price = vip.price(session)
        get_or_create_user(
            session,
            cq.from_user.id,
            cq.from_user.username or "",
            cq.from_user.first_name or "",
        )

    await cq.answer()
    await cq.message.edit_text(
        "💎 <b>购买会员</b>\n\n"
        "普通会员套餐可使用普通会员功能。VIP 月卡含 30 天普通会员及 30 天图片会员（不含定制图，定制图按次收费）。\n"
        "普通月卡付款后 72 小时内可补差价升级。\n\n"
        "支付方式：@dlqb 钱包 USDT\n",
        reply_markup=plans_kb(plans, vip_price),
    )


@router.callback_query(F.data.startswith("buy:plan:"))
async def create_order(cq: CallbackQuery, state: FSMContext):
    parts = cq.data.split(":")
    try:
        days = int(parts[2])
        price = float(parts[3])
    except (ValueError, IndexError):
        await cq.answer("参数错误。", show_alert=True)
        return

    # 服务端定价：回调数据客户端可见可伪造，价格与天数必须以数据库套餐为准
    with SessionLocal() as session:
        plans = get_plans(session)
    plan = next((p for p in plans if p["days"] == days and abs(float(p["price"]) - price) < 1e-9), None)
    if plan is None:
        await cq.answer("套餐不存在或已调整，请重新选择。", show_alert=True)
        return

    client = get_client()
    if not client:
        await cq.answer("支付系统未配置，请联系管理员。", show_alert=True)
        return

    order_id = f"order_{uuid.uuid4().hex[:16]}"
    user_id = cq.from_user.id

    # 调用大力钱包创建支付链接（同步 HTTP 丢线程池，避免卡事件循环）
    try:
        result = await asyncio.to_thread(
            client.call,
            "/merchant/payLink",
            {
                "amount": price,
                "coin": "usdt",
                "userOrder": order_id,
                "name": f"会员{days}天",
            },
        )
    except Exception as e:
        await cq.answer(f"创建支付订单失败，请稍后重试。", show_alert=True)
        return

    if not result.get("ok"):
        await cq.answer("创建支付订单失败，请稍后重试。", show_alert=True)
        return

    pay_data = result["data"]
    txid = pay_data.get("txid", "")
    pay_url = pay_data.get("pay_url", "")

    # 存订单到数据库
    with SessionLocal() as session:
        order = PaymentOrder(
            order_id=order_id,
            user_id=user_id,
            days=days,
            amount=str(price),
            coin="usdt",
            status="pending",
            txid=txid,
            pay_url=pay_url,
        )
        session.add(order)
        session.commit()
    # 新订单落库：叫醒支付扫描，不用等定时轮询
    wake_payment_loop()

    await cq.answer()
    kb = InlineKeyboardBuilder()
    kb.button(text="💳 去支付", url=pay_url)
    kb.button(text="✅ 我已支付，查询状态", callback_data=f"buy:check:{order_id}")
    kb.button(text="🔙 返回主菜单", callback_data="menu:home")
    kb.adjust(1)

    await cq.message.edit_text(
        f"💳 <b>订单已创建</b>\n\n"
        f"套餐：会员 {days} 天\n"
        f"金额：{price} USDT\n"
        f"订单号：<code>{order_id}</code>\n\n"
        f"点「去支付」在 @dlqb 钱包内完成付款，\n"
        f"付完后点「我已支付」自动开通。",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("buy:check:"))
async def check_order(cq: CallbackQuery, state: FSMContext):
    order_id = cq.data.split(":")[2]
    if wallet.is_image_order(order_id) or letter_payment.is_letter_order(order_id) or vip.is_vip_order(order_id):
        await cq.answer("请使用原订单里的查询按钮。", show_alert=True)
        return
    client = get_client()

    if not client:
        await cq.answer("支付系统未配置。", show_alert=True)
        return

    with SessionLocal() as session:
        order = session.scalar(select(PaymentOrder).where(PaymentOrder.order_id == order_id))
        if not order or order.days <= 0:
            await cq.answer("订单不存在。", show_alert=True)
            return
        if order.user_id != cq.from_user.id:
            await cq.answer("这不是你的订单。", show_alert=True)
            return
        if order.status == "paid":
            await cq.answer("订单已支付，会员已开通。", show_alert=True)
            return

    # 主动查单（同步 HTTP 丢线程池，避免卡事件循环）
    try:
        result = await asyncio.to_thread(
            client.call, "/merchant/checkDeposit", {"userOrder": order_id}
        )
    except Exception:
        await cq.answer("查询失败，请稍后再试。", show_alert=True)
        return
    if not result.get("ok"):
        await cq.answer("查询失败，请稍后再试。", show_alert=True)
        return

    data = result["data"]
    status_cn = data.get("statusTextCN", "")
    status_text = data.get("statusText", "")

    if status_text != "paid":
        await cq.answer(f"当前状态：{status_cn}，请完成支付后再查询。", show_alert=True)
        return

    # 支付成功：行锁 + 二次确认，与自动到账扫描互斥，防止重复开通
    with SessionLocal() as session:
        locked = session.scalar(
            select(PaymentOrder)
            .where(PaymentOrder.order_id == order_id)
            .with_for_update()
        )
        if locked is None or locked.status == "paid":
            await cq.answer("订单已支付。", show_alert=True)
            return
        amount = data.get("amount")
        if amount is None or amount == "":
            amount = locked.amount
        notice = credit_order(session, locked, amount, 0.0, data.get("txid") or "")
        if notice is None:
            await cq.answer("订单已支付。", show_alert=True)
            return
        session.commit()

    await cq.answer("会员已到账。" if locked.status == "paid" else "请查看支付结果。", show_alert=True)
    await cq.message.edit_text(
        notice,
        reply_markup=menu_kb(cq.from_user.id),
        parse_mode="HTML",
    )


@router.callback_query(F.data.in_({"vip:quote:full", "vip:quote:upgrade"}))
async def vip_quote(cq: CallbackQuery):
    kind = cq.data.rsplit(":", 1)[-1]
    with SessionLocal() as session:
        get_or_create_user(session, cq.from_user.id, cq.from_user.username or "", cq.from_user.first_name)
        try:
            amount, source = vip.quote(session, cq.from_user.id, kind)
        except ValueError as exc:
            await cq.answer(str(exc), show_alert=True)
            return
    await cq.answer()
    channels = await asyncio.to_thread(wallet.channels)
    kb = InlineKeyboardBuilder()
    for channel, label in wallet.CHANNEL_NAMES.items():
        if channel in channels:
            kb.button(text=f"{label}支付 · USDT",
                      callback_data=f"vip:pay:{kind}:{channel}:{source.id if source else 0}:{int(amount * 100)}")
    kb.button(text="返回购买会员", callback_data="buy:plans")
    detail = (f"普通月卡原价：{Decimal(source.amount):g} USDT。\n"
              "补差价后，图片会员从升级到账起开通 30 天，普通会员到期时间照常。"
              if source else "含 30 天普通会员和 30 天图片会员，图片拆包/分包/提取不限次数；不含定制图，定制图按次收费。")
    await cq.message.answer(f"{'普通月卡升级 VIP' if source else 'VIP 月卡'} · {amount:.2f} USDT\n{detail}"
                            + ("" if channels else "\n收款渠道未配置，请联系管理员。"),
                            reply_markup=kb.adjust(1).as_markup())


@router.callback_query(F.data.regexp(r"^vip:pay:(full|upgrade):(dali|okpay):[0-9]{1,12}:[0-9]{1,8}$"))
async def vip_buy(cq: CallbackQuery):
    _, _, kind, channel, source, cents = cq.data.split(":")
    await cq.answer("正在创建支付订单…")
    try:
        order = await asyncio.to_thread(vip.start_order, cq.from_user.id, kind, channel,
                                        Decimal(cents) / 100, int(source) or None)
    except ValueError as exc:
        await cq.message.answer(str(exc))
        return
    except Exception:
        logger.exception("Could not create VIP payment order")
        await cq.message.answer("创建支付订单失败，请稍后重试。")
        return
    if not order.pay_url:
        await cq.message.answer("已有支付订单正在生成，请稍后再点一次。")
        return
    wake_payment_loop()
    kb = InlineKeyboardBuilder()
    if order.status == "pending":
        kb.button(text="去支付", url=order.pay_url)
    kb.button(text="我已支付，查询状态", callback_data=f"vip:check:{order.order_id}")
    kb.button(text="返回购买会员", callback_data="buy:plans")
    name = wallet.CHANNEL_NAMES["okpay" if order.coin == "okpay" else "dali"]
    await cq.message.answer(f"VIP 订单 · {name}\n应付：{order.amount} USDT\n订单号：{order.order_id}\n"
                            "付款后自动到账，也可以手动查询。",
                            reply_markup=kb.adjust(1).as_markup(), parse_mode=None)


@router.callback_query(F.data.regexp(r"^vip:check:(?:vipmonth_|vipup_[0-9]{1,12}_)[a-f0-9]{20}$"))
async def vip_check(cq: CallbackQuery):
    order_id = cq.data.rsplit(":", 1)[-1]
    order = await asyncio.to_thread(wallet.find_order, cq.from_user.id, order_id)
    if order is None:
        await cq.answer("订单不存在。", show_alert=True)
        return
    if order.status == "paid":
        await cq.answer("这笔 VIP 订单已到账。", show_alert=True)
        return
    await cq.answer("正在查询支付状态…")
    try:
        paid, amount, txid = await asyncio.to_thread(wallet.query_payment, order)
        if not paid:
            await cq.message.answer("暂未确认付款。订单超时后请返回购买会员重新下单。")
            return
        with SessionLocal.begin() as session:
            notice = vip.credit_order(session, session.get(PaymentOrder, order.id), amount, txid)
        current = await asyncio.to_thread(wallet.find_order, cq.from_user.id, order_id)
        if not notice:
            notice = {"paid": "这笔 VIP 订单已到账。", "review": "付款等待人工核对。",
                      "underpaid": "订单实付金额不足，请联系客服。"
                      }.get(current.status, "收款渠道尚未提供实付金额，请稍后再查。")
        await cq.message.answer(notice, parse_mode="HTML")
    except Exception:
        logger.exception("Could not check VIP payment order")
        await cq.message.answer("暂时无法查询订单，请稍后再试。")


@router.callback_query(F.data.in_({"admin:vip_price", "admin:image_zip_prices"}))
async def edit_vip_price(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    if await state.get_state() in {ImageZipSplitStates.receiving.state, ImageZipSplitStates.sending.state}:
        await cq.answer("图片正在处理，请稍后再试。", show_alert=True)
        return
    with SessionLocal() as session:
        amount = vip.price(session)
    await cleanup_state(state)
    await state.set_state(AdminStates.vip_price)
    await cq.answer()
    await cq.message.answer(f"VIP 月卡当前价格：{str(amount) + ' USDT' if amount is not None else '未开售'}。\n"
                            "发送新的 USDT 价格，或发送「关闭」暂停出售。", reply_markup=cancel_kb())


@router.message(AdminStates.vip_price, F.text, ~F.text.startswith("/"))
async def save_vip_price(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        amount = await asyncio.to_thread(vip.save_price, message.text)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    await state.clear()
    await message.answer(f"VIP 月卡价格已保存：{amount:.2f} USDT。" if amount is not None else "VIP 月卡已暂停出售。")


@router.callback_query(F.data == "admin:letter_price")
async def edit_letter_price(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    if await state.get_state() in {ImageZipSplitStates.receiving.state, ImageZipSplitStates.sending.state}:
        await cq.answer("图片正在处理，请稍后再试。", show_alert=True)
        return
    price = await asyncio.to_thread(letter_payment.get_price)
    await cleanup_state(state)
    await state.set_state(AdminStates.letter_price)
    await cq.answer()
    await cq.message.answer(
        f"定制图单次收费当前为：{letter_payment.format_price(price)} USDT。\n"
        "发送新的 USDT 价格；发送 0 表示免费。",
        reply_markup=cancel_kb(),
    )


@router.message(AdminStates.letter_price, F.text, ~F.text.startswith("/"))
async def save_letter_price(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        price = await asyncio.to_thread(letter_payment.save_price, message.text)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    await state.clear()
    await message.answer(f"定制图单次收费已保存：{letter_payment.format_price(price)} USDT"
                         + ("（免费）。" if price == 0 else "。"))
