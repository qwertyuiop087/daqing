"""Telegram workflow for cutting an image ZIP at a selected picture."""
import asyncio
import json
import logging
import os
import shutil
import time
import zipfile
from pathlib import Path
from secrets import token_hex

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import settings
from database import SessionLocal
from services import image_zip_billing as billing, image_zip_payment, image_zip_split
from services.file_ops import sanitize_filename
from states import AdminStates, ImageZipSplitStates as States
from utils.helpers import cleanup_state, get_workdir, release_image_cache
from utils.keyboards import cancel_kb
from utils.payment_wake import wake_payment_loop
from utils.roles import is_admin


router = Router(name="image_zip_split")
logger = logging.getLogger(__name__)
LOCAL_MAX_UPLOAD = 800 * 1024**2
LOCAL_MAX_OUTPUT = 1000 * 1024**2
LOCAL_MAX_EXPANDED = 2 * 1024**3
BUSY = {States.receiving.state, States.sending.state}


def _keyboard(token=None, before=0, after=0):
    buttons = []
    if token:
        buttons.append([InlineKeyboardButton(text=f"前段 {before:,} 张", callback_data=f"imgzip:send:{token}:before")])
        if after:
            buttons.append([
                InlineKeyboardButton(text=f"后段 {after:,} 张", callback_data=f"imgzip:send:{token}:after"),
                InlineKeyboardButton(text="两段都要", callback_data=f"imgzip:send:{token}:both"),
            ])
    buttons.append([InlineKeyboardButton(text="查看图片序号", callback_data="imgzip:list:0")])
    buttons.append([InlineKeyboardButton(text="取消", callback_data="cancel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _job_keyboard(data):
    position = data.get("position", 0)
    keyboard = _keyboard(data.get("selection"), position, len(data.get("names", [])) - position)
    if data.get("paired_txt"):
        keyboard.inline_keyboard.insert(-1, [InlineKeyboardButton(text="移除对应 TXT", callback_data="imgzip:drop_txt")])
    return keyboard


def _category_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="图片拆包 · 1 次", callback_data="imgzip:mode:split")],
        [InlineKeyboardButton(text="提取姓名手机号 · 1 次", callback_data="imgzip:mode:extract")],
        [InlineKeyboardButton(text="我的次数", callback_data="imgzip:mine"),
         InlineKeyboardButton(text="购买次数", callback_data="imgzip:shop")],
        [InlineKeyboardButton(text="返回主菜单", callback_data="menu:home")],
    ])


def _buy_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="购买次数", callback_data="imgzip:shop"),
         InlineKeyboardButton(text="我的次数", callback_data="imgzip:mine")],
        [InlineKeyboardButton(text="返回图片工具", callback_data="menu:image_zip_split")],
    ])


@router.callback_query(F.data.regexp(r"^imgzip:mine(?::(all|buy|use):[0-9]{1,19})?$"))
async def my_image_credits(cq: CallbackQuery):
    if not cq.message or cq.message.chat.type != "private" or cq.message.chat.id != cq.from_user.id:
        await cq.answer("请在机器人私聊里查看个人次数。", show_alert=True)
        return
    parts = cq.data.split(":")
    kind, cursor = (parts[2], parts[3]) if len(parts) == 4 else ("all", "0")
    await cq.answer()
    try:
        before = billing.parse_user_id(cursor) if cursor != "0" else None
        result = await asyncio.to_thread(billing.credit_history, cq.from_user.id,
                                         "" if kind == "all" else kind, before, 10, include_adjustments=False)
    except ValueError:
        await cq.message.answer("请重新打开「图片工具」，再查看我的次数。", reply_markup=_category_keyboard())
        return

    categories = {"all": "全部记录", "buy": "购买记录", "use": "使用记录"}
    lines = ["🎟 我的次数", f"剩余 {result['credits']:,} 次", "", categories[kind]]
    for row in result["records"]:
        change = f"{row['delta']:+,} 次" if row["delta"] is not None else "次数未知"
        detail = (row["detail"].partition(" · ")[2] or f"¥{row['amount']:.2f}"
                  if row["amount"] is not None else row["detail"])
        lines.append(f"{row['time']} · {row['type']} {change} · {detail}")
    if not result["records"]:
        lines.append("暂无记录。")

    rows = [[InlineKeyboardButton(text=label, callback_data=f"imgzip:mine:{tab}:0")
             for tab, label in categories.items() if tab != kind]]
    navigation = []
    if before:
        navigation.append(InlineKeyboardButton(text="最新记录", callback_data=f"imgzip:mine:{kind}:0"))
    if result["next_before"]:
        navigation.append(InlineKeyboardButton(text="更早记录", callback_data=f"imgzip:mine:{kind}:{result['next_before']}"))
    if navigation:
        rows.append(navigation)
    rows.append([InlineKeyboardButton(text="返回图片工具", callback_data="menu:image_zip_split")])
    keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    text = "\n".join(lines)
    if len(parts) == 2:
        await cq.message.answer(text, parse_mode=None, reply_markup=keyboard)
    else:
        try:
            await cq.message.edit_text(text, parse_mode=None, reply_markup=keyboard)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                await cq.message.answer(text, parse_mode=None, reply_markup=keyboard)


def _extract_keyboard(workdir):
    token = Path(workdir).name.rsplit("_", 1)[-1]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="手机号在前", callback_data=f"imgzip:contacts:{token}:phone"),
         InlineKeyboardButton(text="姓名在前", callback_data=f"imgzip:contacts:{token}:name")],
        [InlineKeyboardButton(text="取消", callback_data="cancel")],
    ])


async def _credits(user_id):
    credits, _ = await asyncio.to_thread(billing.account, user_id)
    return credits


async def _finish_image_job(cq, state, workdir, reservation, delivered, retry_state):
    settled = True
    if reservation:
        try:
            settled = await asyncio.to_thread(billing.settle_use, reservation, delivered)
        except Exception:
            settled = False
            logger.exception("Could not settle image processing reservation")
    if not await _active(state, workdir, States.sending):
        return
    if delivered:
        await cleanup_state(state)
        detail = "已扣 1 次。" if settled else "次数结算暂不可确认，请查看次数余额。"
        await cq.message.answer(f"✅ 处理完成。{detail} 临时文件已清理。", reply_markup=_category_keyboard())
    else:
        await state.set_state(retry_state)
        if reservation:
            detail = "本次未完成，已退回 1 次。" if settled else "退回暂未确认，系统会回收超时的次数预留。"
            await cq.message.answer(detail)


async def _require_upload_credit(message):
    if await _credits(message.from_user.id) > 0:
        return True
    await message.answer("没有剩余次数，本文件未接收。请先购买图片处理次数。", reply_markup=_buy_keyboard())
    return False


def _stage_shared_file(cached, destination):
    """Use a cheap hard link on the Railway volume, copying across mounts only."""
    try:
        os.link(cached, destination)
    except OSError:
        shutil.copyfile(cached, destination)
        return
    manifest = destination.parent / "image-cache-refs.json"
    records = json.loads(manifest.read_text(encoding="utf-8")) if manifest.is_file() else {}
    records[destination.name] = str(cached)
    manifest.write_text(json.dumps(records), encoding="utf-8")


async def _active(state, workdir, expected):
    return await state.get_state() == expected.state and (await state.get_data()).get("workdir") == workdir


@router.callback_query(F.data == "menu:image_zip_split")
async def menu_image_zip(cq: CallbackQuery, state: FSMContext):
    if await state.get_state() in BUSY:
        await cq.answer("当前图片包正在处理。", show_alert=True)
        return
    user = cq.from_user
    credits, balance = await asyncio.to_thread(billing.account, user.id, user.username or "", user.first_name)
    if await state.get_state() in BUSY:
        await cq.answer("当前图片包正在处理。", show_alert=True)
        return
    await cleanup_state(state)
    await state.set_state(States.paywall)
    await cq.answer()
    await cq.message.answer(f"🖼 图片工具\n剩余次数：{credits:,} 次｜洗数据余额：¥{balance:.2f}\n"
                            "图片拆包和姓名手机号提取共用次数，每完成一个功能扣 1 次。",
                            reply_markup=_category_keyboard())


@router.callback_query(F.data.in_({"imgzip:mode:split", "imgzip:mode:extract"}))
async def select_image_mode(cq: CallbackQuery, state: FSMContext):
    credits = await _credits(cq.from_user.id)
    if await state.get_state() in BUSY:
        await cq.answer("当前图片包正在处理。", show_alert=True)
        return
    if not credits:
        await cq.answer("没有剩余次数。", show_alert=True)
        await cq.message.answer("请先购买次数，然后再上传。", reply_markup=_buy_keyboard())
        return
    mode = cq.data.rsplit(":", 1)[-1]
    await cleanup_state(state)
    await state.set_data({"workdir": get_workdir(cq.from_user.id), "mode": mode})
    await state.set_state(States.waiting_zip)
    await cq.answer()
    limit = LOCAL_MAX_UPLOAD if settings.TELEGRAM_LOCAL_API_URL else settings.MAX_ZIP_SIZE
    if mode == "extract":
        await cq.message.answer(f"请上传一份图片 ZIP（最多 {limit // 1024**2} MB）。\n"
                                "从图片文件名提取姓名和手机号，上传后选择哪一列在前。",
                                reply_markup=cancel_kb())
        return
    await cq.message.answer(
        f"🖼 <b>图片拆包</b>\n\n先上传一个图片 ZIP（最多 {limit // 1024**2} MB）。\n"
        "再发手机号、图片文件名或序号定位。前段包含切点图片，后段从下一张开始。\n"
        "每次可再上传一份对应 TXT，随图片一起拆。\n"
        "拆包发完会清理文件，上传后闲置 8 分钟也会自动清理。",
        reply_markup=cancel_kb(),
    )


@router.message(States.paywall, F.document)
async def image_paywall_document(message: Message):
    if await _require_upload_credit(message):
        await message.answer("请先选择要使用的图片功能。", reply_markup=_category_keyboard())


@router.callback_query(F.data == "imgzip:shop")
async def image_shop(cq: CallbackQuery, state: FSMContext):
    if await state.get_state() in BUSY:
        await cq.answer("当前图片包正在处理。", show_alert=True)
        return
    user = cq.from_user
    credits, balance = await asyncio.to_thread(billing.account, user.id, user.username or "", user.first_name)
    packages = await asyncio.to_thread(billing.get_packages)
    rows = [[InlineKeyboardButton(text=f"{count} 次 · ¥{cents / 100:.2f}", callback_data=f"imgzip:plan:{count}:{cents}")]
            for count, cents in sorted(packages.items())]
    if packages:
        rows.append([InlineKeyboardButton(text="充值洗数据余额", callback_data="wash:recharge")])
    rows.append([InlineKeyboardButton(text="返回图片工具", callback_data="menu:image_zip_split")])
    await cq.answer()
    detail = "请选择套餐，再选择支付方式。" if packages else "暂未开放购买，请联系管理员。"
    await cq.message.answer(f"剩余次数：{credits:,} 次｜洗数据余额：¥{balance:.2f}\n{detail}",
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.regexp(r"^imgzip:plan:\d{1,4}:\d{1,7}$"))
async def quote_image_package(cq: CallbackQuery, state: FSMContext):
    *_, count, cents = cq.data.split(":")
    count, cents = int(count), int(cents)
    packages = await asyncio.to_thread(billing.get_packages)
    if await state.get_state() in BUSY or packages.get(count) != cents:
        await cq.answer("套餐已更新或文件正在处理，请稍后重新选择。", show_alert=True)
        return
    token = token_hex(12)
    await state.update_data(image_quote=(token, count, cents, time.monotonic() + 300))
    await cq.answer()
    available = image_zip_payment.channels()
    rows = [[InlineKeyboardButton(text=f"{label}支付 · USDT", callback_data=f"imgzip:pay:{channel}:{token}")]
            for channel, label in image_zip_payment.CHANNEL_NAMES.items() if channel in available]
    rows.extend([
        [InlineKeyboardButton(text="洗数据余额支付", callback_data=f"imgzip:buy:{token}")],
        [InlineKeyboardButton(text="返回套餐", callback_data="imgzip:shop")],
    ])
    await cq.message.answer(f"购买 {count} 次 · ¥{cents / 100:.2f}\n请选择支付方式。",
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("imgzip:buy:"))
async def buy_image_package(cq: CallbackQuery, state: FSMContext):
    quote = (await state.get_data()).get("image_quote")
    if (not quote or quote[0] != cq.data.rsplit(":", 1)[-1]
            or quote[3] < time.monotonic() or await state.get_state() in BUSY):
        await cq.answer("确认已过期或文件正在处理，请重新选择。", show_alert=True)
        return
    await cq.answer()
    try:
        credits, balance = await asyncio.to_thread(billing.buy_package, cq.from_user.id, quote[1], quote[2], quote[0])
    except ValueError as exc:
        await cq.message.answer(str(exc), reply_markup=_buy_keyboard())
        return
    await cq.message.answer(f"✅ 已购买 {quote[1]} 次，现有 {credits:,} 次。洗数据余额 ¥{balance:.2f}。",
                            reply_markup=_category_keyboard())


@router.callback_query(F.data.regexp(r"^imgzip:pay:(dali|okpay):[a-f0-9]{24}$"))
async def pay_image_package(cq: CallbackQuery, state: FSMContext):
    _, _, channel, token = cq.data.split(":")
    if not cq.message or cq.message.chat.type != "private" or cq.message.chat.id != cq.from_user.id:
        await cq.answer("请在机器人私聊里付款。", show_alert=True)
        return
    quote = (await state.get_data()).get("image_quote")
    if not quote or quote[0] != token or quote[3] < time.monotonic() or await state.get_state() in BUSY:
        await cq.answer("选择已过期或文件正在处理，请重新选择。", show_alert=True)
        return
    await cq.answer("正在获取汇率并创建订单…")
    try:
        order = await asyncio.to_thread(image_zip_payment.start_order, cq.from_user.id, quote[1], quote[2], token, channel)
    except ValueError as exc:
        await cq.message.answer(str(exc), reply_markup=_buy_keyboard())
        return
    except Exception:
        logger.exception("Could not create image package payment link")
        await cq.message.answer("收款渠道暂时无法创建订单。请重新选择套餐，或改用洗数据余额。", reply_markup=_buy_keyboard())
        return
    if order.status == "paid":
        await cq.message.answer("该图片次数订单已到账。", reply_markup=_category_keyboard())
        return
    if order.status != "pending":
        await cq.message.answer(f"订单 {order.order_id} 已结束或需要核对，请查看支付状态。", reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="查询支付状态", callback_data=f"imgzip:check:{order.order_id}")],
                             [InlineKeyboardButton(text="返回套餐", callback_data="imgzip:shop")]]))
        return
    if not order.pay_url:
        await cq.message.answer("支付订单正在创建，请稍等片刻。")
        return
    wake_payment_loop()
    with SessionLocal() as session:
        count, cents, rate = image_zip_payment.order_package(session, order.order_id)
    wallet = image_zip_payment.CHANNEL_NAMES["okpay" if order.coin == "okpay" else "dali"]
    await cq.message.answer(
        f"图片次数订单 · {wallet}\n"
        f"套餐：{count:,} 次 · ¥{cents / 100:.2f}\n"
        f"下单汇率：1 USDT ≈ ¥{rate}\n"
        f"应付：{order.amount} USDT\n"
        f"订单号：{order.order_id}\n\n付款后次数自动到账，也可手动查询。",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="去支付", url=order.pay_url)],
            [InlineKeyboardButton(text="我已支付，查询状态", callback_data=f"imgzip:check:{order.order_id}")],
            [InlineKeyboardButton(text="返回套餐", callback_data="imgzip:shop")],
        ]),
    )


@router.callback_query(F.data.regexp(r"^imgzip:check:imgpay_[a-f0-9]{24}$"))
async def check_image_payment(cq: CallbackQuery):
    if not cq.message or cq.message.chat.type != "private" or cq.message.chat.id != cq.from_user.id:
        await cq.answer("请在机器人私聊里查询订单。", show_alert=True)
        return
    order_id = cq.data.rsplit(":", 1)[-1]
    order = await asyncio.to_thread(image_zip_payment.find_order, cq.from_user.id, order_id)
    if order is None or order.status == "link_failed":
        await cq.answer("订单不存在或没有生成支付链接。", show_alert=True)
        return
    if order.status == "paid":
        await cq.answer("这笔订单的图片次数已到账。", show_alert=True)
        return
    await cq.answer("正在查询支付状态…")
    try:
        paid, amount, txid = await asyncio.to_thread(image_zip_payment.query_payment, order)
        if paid:
            with SessionLocal.begin() as session:
                notice = image_zip_payment.credit_payment(session, order, amount, txid)
            if notice is None:
                current = await asyncio.to_thread(image_zip_payment.find_order, cq.from_user.id, order_id)
                notice = {
                    "paid": "这笔订单的图片次数已到账。",
                    "underpaid": "这笔订单实付不足，请联系客服核对。",
                    "review": "已确认收款，次数等待人工核对。",
                }.get(current.status if current else "", "收款渠道尚未返回有效实付金额，请稍后再查。")
        else:
            notice = ("订单已超时。若已付款，可再次查单或联系管理员。"
                      if order.status == "timeout" else "暂未查到付款，请完成支付后再查询。")
    except Exception:
        logger.exception("Could not check image package payment")
        notice = "暂时无法核对支付状态，请稍后再试。"
    await cq.message.answer(notice, parse_mode=None, reply_markup=_category_keyboard())


@router.callback_query(F.data == "admin:image_zip_prices")
async def edit_image_packages(cq: CallbackQuery, state: FSMContext):
    if not await asyncio.to_thread(is_admin, cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    packages = await asyncio.to_thread(billing.get_packages)
    if await state.get_state() in BUSY:
        await cq.answer("当前图片包正在处理。", show_alert=True)
        return
    await cleanup_state(state)
    await state.set_state(AdminStates.image_zip_prices)
    await cq.answer()
    current = "\n".join(f"{count} 次 ¥{cents / 100:.2f}" for count, cents in sorted(packages.items())) or "未设置"
    await cq.message.answer(f"当前套餐\n{current}\n\n每行填「次数 价格（人民币）」，例如：\n5 10\n10 18\n"
                            "新设置会替换原套餐。发「关闭」暂停购买，已购次数仍可使用。", reply_markup=cancel_kb())


@router.message(AdminStates.image_zip_prices, F.text)
async def save_image_packages(message: Message, state: FSMContext):
    if not await asyncio.to_thread(is_admin, message.from_user.id):
        return
    try:
        packages = billing.parse_packages(message.text or "")
    except ValueError as exc:
        await message.answer(str(exc))
        return
    await asyncio.to_thread(billing.save_packages, packages)
    await state.clear()
    await message.answer(f"✅ 已保存 {len(packages)} 个图片处理套餐。" if packages else "✅ 已暂停出售图片处理次数。",
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                             [InlineKeyboardButton(text="返回管理面板", callback_data="admin:home")],
                         ]))


@router.message(States.waiting_zip, F.document.file_name.regexp(r"(?is)^.+\.zip$"))
async def receive_zip(message: Message, state: FSMContext, bot: Bot):
    if not await _require_upload_credit(message):
        return
    document = message.document
    name = sanitize_filename(document.file_name or "图片.zip")
    local = bool(settings.TELEGRAM_LOCAL_API_URL)
    limit = LOCAL_MAX_UPLOAD if local else settings.MAX_ZIP_SIZE
    expanded = LOCAL_MAX_EXPANDED if local else settings.MAX_ZIP_BATCH_TOTAL_SIZE
    if not name.lower().endswith(".zip") or (document.file_size or 0) > limit:
        await message.answer(f"请发送一个不超过 {limit // 1024**2} MB 的 ZIP 文件。")
        return
    current = await state.get_data()
    workdir = current.get("workdir")
    if not workdir or await state.get_state() != States.waiting_zip.state:
        return
    source = Path(workdir) / "source.zip"
    await state.set_state(States.receiving)
    try:
        await message.answer("⏳ 正在接收 ZIP 并读取图片目录，大文件需要一些时间。")
        if local:
            remote = await asyncio.wait_for(bot.get_file(document.file_id, request_timeout=900), 960)
            cached = Path(remote.file_path or "")
            if not cached.is_absolute() or not cached.is_file():
                raise ValueError("机器人无法读取本地 Bot API 的文件路径，请检查共享目录配置。")
            if cached.stat().st_size > limit:
                raise ValueError(f"ZIP 超过 {limit // 1024**2} MB。")
            await asyncio.to_thread(_stage_shared_file, cached, source)
        else:
            await bot.download(document, destination=source, timeout=120)
        if source.stat().st_size > limit:
            raise ValueError(f"ZIP 超过 {limit // 1024**2} MB。")
        names = await asyncio.to_thread(image_zip_split.image_names, source, expanded)
    except Exception as exc:
        if await _active(state, workdir, States.receiving):
            paired = (await state.get_data()).get("paired_txt")
            await cleanup_state(state)
            await state.set_data({"workdir": get_workdir(message.from_user.id), "paired_txt": paired,
                                  "mode": current.get("mode", "split")})
            await state.set_state(States.waiting_zip)
            if not isinstance(exc, (ValueError, zipfile.BadZipFile, TimeoutError)):
                logger.exception("Could not receive image archive")
            detail = str(exc) if isinstance(exc, ValueError) else "ZIP 接收或读取失败，请检查压缩包后重试。"
            await message.answer(f"⚠️ {detail}", parse_mode=None)
        return
    if await _active(state, workdir, States.receiving):
        await state.update_data(source=str(source), name=name, names=names, expanded=expanded, local=local)
        if current.get("mode") == "extract":
            await state.set_state(States.choosing_extract)
            await message.answer(f"✅ 已收到 {name}，共 {len(names):,} 张图片。请选择姓名和手机号的列顺序。",
                                 parse_mode=None, reply_markup=_extract_keyboard(workdir))
            return
        await state.set_state(States.choosing)
        data = await state.get_data()
        paired = "已登记对应 TXT。" if data.get("paired_txt") else "可再上传对应 TXT。"
        await message.answer(f"✅ 已收到 {name}，共 {len(names):,} 张图片。{paired}\n请输入手机号、文件名或序号定位。",
                             parse_mode=None, reply_markup=_job_keyboard(data))


@router.message(StateFilter(States.waiting_zip, States.receiving, States.choosing), F.document.file_name.regexp(r"(?is)^.+\.txt$"))
async def receive_paired_txt(message: Message, state: FSMContext):
    if not await _require_upload_credit(message):
        return
    data = await state.get_data()
    stage = await state.get_state()
    if stage not in {States.waiting_zip.state, States.receiving.state, States.choosing.state}:
        await message.answer("当前任务状态已改变，这份 TXT 未接收。")
        return
    if data.get("mode") != "split":
        await message.answer("提取姓名和手机号只接收图片 ZIP。")
        return
    if data.get("paired_txt"):
        await message.answer("每次最多上传一份对应 TXT。若要更换，先点「移除对应 TXT」。",
                             reply_markup=_job_keyboard(data))
        return
    doc = message.document
    if (doc.file_size or 0) > settings.MAX_FILE_SIZE:
        await message.answer(f"对应 TXT 最大 {settings.MAX_FILE_SIZE // 1024**2} MB。")
        return
    await state.update_data(paired_txt=doc.file_id)
    data = await state.get_data()
    if await state.get_state() == States.choosing.state:
        await message.answer("✅ 已登记对应 TXT，拆包时会一起处理。", reply_markup=_job_keyboard(data))
    else:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="移除对应 TXT", callback_data="imgzip:drop_txt")],
        ])
        await message.answer("✅ 已登记对应 TXT，等待图片 ZIP。", reply_markup=keyboard)


@router.callback_query(StateFilter(States.waiting_zip, States.receiving, States.choosing), F.data == "imgzip:drop_txt")
async def drop_paired_txt(cq: CallbackQuery, state: FSMContext):
    if (await state.get_data()).get("mode") != "split":
        await cq.answer("当前没有对应 TXT。", show_alert=True)
        return
    await state.update_data(paired_txt=None)
    await cq.answer("已移除对应 TXT，可以发送新文件。", show_alert=True)


@router.message(StateFilter(States.waiting_zip, States.receiving, States.choosing, States.choosing_extract), F.document)
async def invalid_image_document(message: Message):
    if await _require_upload_credit(message):
        await message.answer("每次只接收一份图片 ZIP。拆包时可另外发送一份对应 TXT。")


@router.message(States.sending, F.document)
async def image_zip_busy(message: Message):
    await message.answer("当前图片包正在拆包或发送。请等本次完成后再上传新文件。")


@router.callback_query(F.data.regexp(r"^imgzip:contacts:[a-zA-Z0-9_-]+:(phone|name)$"))
async def export_contacts(cq: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    workdir = data.get("workdir")
    selected_token = cq.data.split(":")[2]
    if (await state.get_state() != States.choosing_extract.state or data.get("mode") != "extract"
            or not workdir or selected_token != Path(workdir).name.rsplit("_", 1)[-1]):
        await cq.answer("任务已过期或正在处理。请返回图片工具重新操作。", show_alert=True)
        return
    await state.set_state(States.sending)
    phone_first = cq.data.endswith(":phone")
    reservation = None
    delivered = False
    try:
        await cq.answer()
        content, count, skipped = await asyncio.to_thread(image_zip_split.contacts_text, data["names"], phone_first)
        if not await _active(state, workdir, States.sending):
            return
        if not count:
            raise ValueError("图片文件名中未找到同时带姓名和手机号的记录，未扣次数。")
        reservation = await asyncio.to_thread(billing.reserve_use, cq.from_user.id, "extract")
        if not await _active(state, workdir, States.sending):
            return
        filename = "图片手机号-姓名.txt" if phone_first else "图片姓名-手机号.txt"
        await asyncio.wait_for(bot.send_document(cq.message.chat.id, BufferedInputFile(content, filename=filename),
                               caption=f"共提取 {count:,} 条，跳过 {skipped:,} 张无法识别的图片。", request_timeout=120), 150)
        delivered = True
    except Exception as exc:
        if await _active(state, workdir, States.sending):
            if not isinstance(exc, ValueError):
                logger.exception("Image contact extraction failed")
            detail = str(exc) if isinstance(exc, ValueError) else "提取或发送失败，可以重新选择列顺序。"
            await cq.message.answer(f"⚠️ {detail}", parse_mode=None,
                                    reply_markup=_extract_keyboard(workdir) if reservation else _buy_keyboard())
    finally:
        await _finish_image_job(cq, state, workdir, reservation, delivered, States.choosing_extract)


@router.callback_query(States.choosing, F.data.regexp(r"^imgzip:list:\d{1,4}$"))
async def send_index(cq: CallbackQuery, state: FSMContext):
    names = (await state.get_data()).get("names", [])
    page = int(cq.data.rsplit(":", 1)[-1])
    start = page * 20
    if start >= len(names):
        await cq.answer("该页已过期。", show_alert=True)
        return
    buttons = []
    if page:
        buttons.append(InlineKeyboardButton(text="上一页", callback_data=f"imgzip:list:{page - 1}"))
    if start + 20 < len(names):
        buttons.append(InlineKeyboardButton(text="下一页", callback_data=f"imgzip:list:{page + 1}"))
    await cq.answer()
    content = "\n".join(f"{index} · {image_zip_split.image_display_name(name)[:110]}"
                        for index, name in enumerate(names[start:start + 20], start + 1))
    await cq.message.answer(content, parse_mode=None,
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else None)


@router.message(States.choosing, F.text)
async def pick_image(message: Message, state: FSMContext):
    data = await state.get_data()
    names = data.get("names", [])
    matches = image_zip_split.find_images(names, message.text or "")
    if len(matches) != 1:
        await state.update_data(position=0, selection=None)
        data.update(position=0, selection=None)
    if not matches:
        await message.answer("没找到对应图片。请换个手机号或查看图片序号。", reply_markup=_job_keyboard(data))
        return
    if len(matches) > 1:
        options = "\n".join(f"{i} · {image_zip_split.image_display_name(names[i - 1])[:120]}" for i in matches[:8])
        extra = "\n其余匹配请看图片序号。" if len(matches) > 8 else ""
        await message.answer(f"找到了 {len(matches)} 张，请发送要切的图片序号。\n{options}{extra}",
                             parse_mode=None, reply_markup=_job_keyboard(data))
        return
    position = matches[0]
    token = token_hex(6)
    await state.update_data(position=position, selection=token)
    data.update(position=position, selection=token)
    display = image_zip_split.image_display_name(names[position - 1])
    await message.answer(f"切点是第 {position:,} 张：{display[:250]}\n请选择要哪一段。",
                         parse_mode=None, reply_markup=_job_keyboard(data))


@router.callback_query(F.data.regexp(r"^imgzip:send:[a-f0-9]{12}:(before|after|both)$"))
async def send_segments(cq: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    _, _, token, segment = cq.data.split(":", 3)
    if await state.get_state() != States.choosing.state or data.get("selection") != token or data.get("mode") != "split":
        await cq.answer("按钮已过期或文件正在处理。请返回图片工具重新操作。", show_alert=True)
        return
    position, total = data["position"], len(data["names"])
    if segment not in ("before", "after", "both") or (position == total and segment != "before"):
        await cq.answer("切点后没有图片。", show_alert=True)
        return
    workdir = data["workdir"]
    await state.set_state(States.sending)
    stem = Path(data["name"]).stem[:100]
    plans = []
    if segment in ("before", "both"):
        plans.append((Path(workdir) / f"{token}-before.zip", 0, position, f"{stem}-前段-{position}张.zip"))
    if segment in ("after", "both"):
        plans.append((Path(workdir) / f"{token}-after.zip", position, total, f"{stem}-后段-{total - position}张.zip"))
    paired_source = Path(workdir) / f"paired-{token_hex(6)}.txt"
    txt_plans = [(path.with_suffix(".txt"), start, stop) for path, start, stop, _ in plans]
    sent = 0
    reservation = None
    delivered = False
    try:
        await cq.answer()
        if not await _credits(cq.from_user.id):
            raise ValueError("没有剩余次数，请先购买图片处理次数。")
        if not await _active(state, workdir, States.sending):
            return
        await cq.message.answer("⏳ 正在按切点打包图片。")
        paired_counts = []
        if data.get("paired_txt"):
            if data["local"]:
                remote = await asyncio.wait_for(bot.get_file(data["paired_txt"], request_timeout=120), 125)
                cached = Path(remote.file_path or "")
                if not cached.is_absolute() or not cached.is_file():
                    raise ValueError("机器人无法读取对应 TXT 的本地路径。")
                await asyncio.to_thread(_stage_shared_file, cached, paired_source)
            else:
                await bot.download(data["paired_txt"], destination=paired_source, timeout=120)
            if not 0 < paired_source.stat().st_size <= settings.MAX_FILE_SIZE:
                raise ValueError("对应 TXT 为空或超过文件大小限制。请重新上传。")
            paired_counts = await asyncio.to_thread(
                image_zip_split.write_paired_txt, paired_source, txt_plans, data["names"], position,
            )
        max_output = LOCAL_MAX_OUTPUT if data["local"] else image_zip_split.MAX_OUTPUT_BYTES
        await asyncio.to_thread(image_zip_split.write_segments, data["source"], [p[:3] for p in plans], data["expanded"], max_output)
        if not await _active(state, workdir, States.sending):
            return
        reservation = await asyncio.to_thread(billing.reserve_use, cq.from_user.id, "split")
        for index, (path, start, stop, filename) in enumerate(plans):
            if not await _active(state, workdir, States.sending):
                return
            timeout = 900 if data["local"] else 180
            await asyncio.wait_for(bot.send_document(cq.message.chat.id, FSInputFile(path, filename=filename),
                                                     caption=f"第 {start + 1:,}–{stop:,} 张，共 {stop - start:,} 张。",
                                                     request_timeout=timeout), timeout + 30)
            sent += 1
            if paired_counts and await _active(state, workdir, States.sending):
                label = "前段" if start == 0 else "后段"
                if paired_counts[index]:
                    txt_name = f"{stem}-{label}-{paired_counts[index]}行.txt"
                    await asyncio.wait_for(bot.send_document(cq.message.chat.id, FSInputFile(txt_plans[index][0], filename=txt_name),
                                            caption=f"对应{label} TXT，共 {paired_counts[index]:,} 行。", request_timeout=120), 150)
                else:
                    await cq.message.answer(f"对应{label} TXT 没有剩余行。")
        delivered = await _active(state, workdir, States.sending)
    except Exception as exc:
        if await _active(state, workdir, States.sending):
            if not isinstance(exc, ValueError):
                logger.exception("Image archive splitting failed")
            detail = str(exc) if isinstance(exc, ValueError) else "打包或发送失败，请重试。"
            await cq.message.answer(f"⚠️ 已发送 {sent} 段。{detail}", parse_mode=None,
                                    reply_markup=_job_keyboard(data))
    finally:
        try:
            release_image_cache(workdir, paired_source.name)
            for path in [paired_source, *(p[0] for p in plans), *(p[0] for p in txt_plans)]:
                path.unlink(missing_ok=True)
        finally:
            await _finish_image_job(cq, state, workdir, reservation, delivered, States.choosing)
