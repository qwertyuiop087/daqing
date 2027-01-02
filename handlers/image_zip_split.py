"""Telegram workflow for cutting an image ZIP at a selected picture."""
import asyncio
import json
import logging
import os
import re
import shutil
import time
import zipfile
from decimal import Decimal
from pathlib import Path
from secrets import token_hex

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import settings
from database import SessionLocal, beijing_str, utcnow
from services import image_zip_billing as billing, image_zip_payment, image_zip_split, letter_payment
from services.file_ops import sanitize_filename
from states import ImageZipMergeStates, ImageZipSplitStates as States, LetterStates
from utils import telegram_retry
from utils.helpers import cleanup_state, get_workdir, release_image_cache
from utils.keyboards import cancel_kb


router = Router(name="image_zip_split")
logger = logging.getLogger(__name__)
MB = 1024**2
LOCAL_MAX_UPLOAD = 2 * 1024**3
LOCAL_MAX_OUTPUT = 1000 * MB
LOCAL_MAX_EXPANDED = 4 * 1024**3
BUSY = {States.receiving.state, States.sending.state, LetterStates.receiving.state, LetterStates.generating.state,
        ImageZipMergeStates.running.state}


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
        [InlineKeyboardButton(text="图片拆包", callback_data="imgzip:mode:split")],
        [InlineKeyboardButton(text="图片 ZIP 分包", callback_data="imgzip:mode:batch")],
        [InlineKeyboardButton(text="ZIP 合并", callback_data="imgzip:merge:new")],
        [InlineKeyboardButton(text="提取姓名手机号", callback_data="imgzip:mode:extract")],
        [InlineKeyboardButton(text="定制图", callback_data="imgzip:letter:new")],
        [InlineKeyboardButton(text="我的次数", callback_data="imgzip:mine"),
         InlineKeyboardButton(text="VIP 月卡", callback_data="vip:quote:full")],
        [InlineKeyboardButton(text="返回主菜单", callback_data="menu:home")],
    ])


def _buy_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="开通 VIP 月卡", callback_data="vip:quote:full"),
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
        change = ("不扣次数" if row["type"] == "使用" and row["delta"] == 0 else
                  f"{row['delta']:+,} 次" if row["delta"] is not None else "次数未知")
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


async def _can_use(user_id):
    credits, expiry = await asyncio.to_thread(billing.access, user_id)
    return credits > 0 or bool(expiry and expiry > utcnow())


async def _finish_image_job(message, state, workdir, reservation, delivered, retry_state, action):
    settled = True
    if reservation:
        try:
            settled = await asyncio.to_thread(billing.settle_use, reservation, delivered)
        except Exception:
            settled = False
            logger.exception("Could not settle image processing reservation")
    elif delivered:
        try:
            await asyncio.to_thread(billing.record_unlimited_use, state.key.user_id, action)
        except Exception:
            logger.exception("Could not record VIP image processing")
    if not await _active(state, workdir, States.sending):
        return
    if delivered:
        await cleanup_state(state)
        detail = ("图片会员权益，本次不扣次数。" if reservation is None else
                  "已扣 1 次。" if settled else "次数结算暂不可确认，请查看次数余额。")
        await message.answer(f"✅ 处理完成。{detail} 临时文件已清理。", reply_markup=_category_keyboard())
    else:
        await state.set_state(retry_state)
        if reservation:
            detail = "本次未完成，已退回 1 次。" if settled else "退回暂未确认，系统会回收超时的次数预留。"
            await message.answer(detail)


async def _require_upload_credit(message):
    if await _can_use(message.from_user.id):
        return True
    await message.answer("图片会员未生效且无剩余次数，本文件未接收。请开通 VIP 月卡。", reply_markup=_buy_keyboard())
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
    credits, expiry = await asyncio.to_thread(billing.access, user.id, user.username or "", user.first_name)
    if await state.get_state() in BUSY:
        await cq.answer("当前图片包正在处理。", show_alert=True)
        return
    await cleanup_state(state)
    await state.set_state(States.paywall)
    await cq.answer()
    status = f"{beijing_str(expiry)} 到期 · 不限次数" if expiry and expiry > utcnow() else "未开通 / 已到期"
    letter_price = await asyncio.to_thread(letter_payment.get_price)
    await cq.message.answer(f"🖼 图片工具\n图片会员：{status}\n剩余次数：{credits:,} 次\n"
                            "图片会员有效期内使用不扣次数，已有次数也可继续使用。\n"
                            f"定制图单次：{letter_payment.format_price(letter_price)} USDT（VIP 月卡也不含；0 为免费）。",
                            reply_markup=_category_keyboard())


@router.callback_query(F.data.in_({"imgzip:mode:split", "imgzip:mode:extract", "imgzip:mode:batch"}))
async def select_image_mode(cq: CallbackQuery, state: FSMContext):
    allowed = await _can_use(cq.from_user.id)
    if await state.get_state() in BUSY:
        await cq.answer("当前图片包正在处理。", show_alert=True)
        return
    if not allowed:
        await cq.answer("图片会员未生效且无剩余次数。", show_alert=True)
        await cq.message.answer("请先开通 VIP 月卡，然后再上传。", reply_markup=_buy_keyboard())
        return
    mode = cq.data.rsplit(":", 1)[-1]
    await cleanup_state(state)
    await state.set_data({"workdir": get_workdir(cq.from_user.id), "mode": mode})
    await state.set_state(States.waiting_zip)
    await cq.answer()
    limit = LOCAL_MAX_UPLOAD if settings.TELEGRAM_LOCAL_API_URL else settings.MAX_ZIP_SIZE
    if mode == "batch":
        await cq.message.answer(
            f"请上传一个图片 ZIP 或 RAR（最多 {limit // MB:,} MB）。\n"
            "可以按每包图片张数或文件大小分包，保留压缩包内的图片顺序和原文件名。",
            reply_markup=cancel_kb(),
        )
        return
    if mode == "extract":
        await cq.message.answer(f"请上传一份图片 ZIP 或 RAR（最多 {limit // 1024**2} MB）。\n"
                                "从图片文件名提取姓名和手机号，上传后选择哪一列在前。",
                                reply_markup=cancel_kb())
        return
    await cq.message.answer(
        f"🖼 <b>图片拆包</b>\n\n先上传一个图片 ZIP 或 RAR（最多 {limit // 1024**2} MB）。\n"
        "再发手机号、图片文件名或序号定位。前段包含切点图片，后段从下一张开始。\n"
        "每次可再上传一份对应 TXT，按手机号匹配后随图片一起拆。\n"
        "拆包发完会清理文件，上传后闲置 8 分钟也会自动清理。",
        reply_markup=cancel_kb(),
    )


@router.message(States.paywall, F.document)
async def image_paywall_document(message: Message):
    if await _require_upload_credit(message):
        await message.answer("请先选择要使用的图片功能。", reply_markup=_category_keyboard())


@router.callback_query(F.data.regexp(r"^imgzip:(?:shop$|(?:plan|buy|pay):)"))
async def retired_image_purchase(cq: CallbackQuery):
    await cq.answer("图片次数已停售，已有次数仍可使用。", show_alert=True)
    await cq.message.answer("开通 VIP 月卡可不限次数使用图片拆包、分包和提取功能（定制图单次计费）。",
                            reply_markup=_buy_keyboard())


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


@router.message(States.waiting_zip, F.document.file_name.regexp(r"(?is)^.+\.(?:zip|rar)$"))
async def receive_zip(message: Message, state: FSMContext, bot: Bot):
    if not await _require_upload_credit(message):
        return
    document = message.document
    name = sanitize_filename(document.file_name or "图片.zip")
    is_rar = name.lower().endswith(".rar")
    local = bool(settings.TELEGRAM_LOCAL_API_URL)
    limit = LOCAL_MAX_UPLOAD if local else settings.MAX_ZIP_SIZE
    expanded = LOCAL_MAX_EXPANDED if local else settings.MAX_ZIP_BATCH_TOTAL_SIZE
    if not (name.lower().endswith(".zip") or is_rar) or (document.file_size or 0) > limit:
        await message.answer(f"请发送一个不超过 {limit // 1024**2} MB 的 ZIP 或 RAR 文件。")
        return
    current = await state.get_data()
    workdir = current.get("workdir")
    if not workdir or await state.get_state() != States.waiting_zip.state:
        return
    source = Path(workdir) / ("source.rar" if is_rar else "source.zip")
    await state.set_state(States.receiving)
    try:
        await message.answer("⏳ 正在接收 ZIP 或 RAR 并读取图片目录，大文件需要一些时间。")
        if local:
            remote = await asyncio.wait_for(bot.get_file(document.file_id, request_timeout=1800), 1830)
            cached = Path(remote.file_path or "")
            if not cached.is_absolute() or not cached.is_file():
                raise ValueError("机器人无法读取本地 Bot API 的文件路径，请检查共享目录配置。")
            if cached.stat().st_size > limit:
                raise ValueError(f"压缩包超过 {limit // 1024**2} MB。")
            await asyncio.to_thread(_stage_shared_file, cached, source)
        else:
            await bot.download(document, destination=source, timeout=120)
        if source.stat().st_size > limit:
            raise ValueError(f"压缩包超过 {limit // 1024**2} MB。")
        if is_rar:
            await message.answer("⏳ 正在把 RAR 转成图片 ZIP，大文件需要一些时间。")
            zip_source = Path(workdir) / "source.zip"
            await asyncio.to_thread(image_zip_split.rar_to_zip, source, zip_source)
            if local:
                release_image_cache(workdir, source.name)
            try:
                source.unlink(missing_ok=True)
            except OSError:
                pass
            source = zip_source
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
            detail = str(exc) if isinstance(exc, ValueError) else "ZIP/RAR 接收或读取失败，请检查压缩包后重试。"
            await message.answer(f"⚠️ {detail}", parse_mode=None)
        return
    if await _active(state, workdir, States.receiving):
        await state.update_data(source=str(source), name=name, names=names, expanded=expanded, local=local)
        if current.get("mode") == "extract":
            await state.set_state(States.choosing_extract)
            await message.answer(f"✅ 已收到 {name}，共 {len(names):,} 张图片。请选择姓名和手机号的列顺序。",
                                 parse_mode=None, reply_markup=_extract_keyboard(workdir))
            return
        if current.get("mode") == "batch":
            await state.set_state(States.choosing_batch)
            await state.update_data(batch_mode="count")
            await _show_batch_options(message, await state.get_data(), "count")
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
        await message.answer("当前功能只接收图片 ZIP 或 RAR。")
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
        await message.answer("✅ 已登记对应 TXT，等待图片 ZIP 或 RAR。", reply_markup=keyboard)


@router.callback_query(StateFilter(States.waiting_zip, States.receiving, States.choosing), F.data == "imgzip:drop_txt")
async def drop_paired_txt(cq: CallbackQuery, state: FSMContext):
    if (await state.get_data()).get("mode") != "split":
        await cq.answer("当前没有对应 TXT。", show_alert=True)
        return
    await state.update_data(paired_txt=None)
    await cq.answer("已移除对应 TXT，可以发送新文件。", show_alert=True)


@router.message(StateFilter(States.waiting_zip, States.receiving, States.choosing, States.choosing_extract, States.choosing_batch), F.document)
async def invalid_image_document(message: Message):
    if await _require_upload_credit(message):
        await message.answer("每次只接收一份图片 ZIP 或 RAR。按切点拆包时可另外发送一份对应 TXT。")


@router.message(States.sending, F.document)
async def image_zip_busy(message: Message):
    await message.answer("当前图片包正在拆包或发送。请等本次完成后再上传新文件。")


def _batch_token(data):
    return Path(data["workdir"]).name.rsplit("_", 1)[-1]


def _batch_max_output(data):
    return LOCAL_MAX_OUTPUT if data["local"] else image_zip_split.MAX_OUTPUT_BYTES


async def _show_batch_options(message, data, mode, *, custom=False):
    token = _batch_token(data)

    def button(label, action):
        return InlineKeyboardButton(text=label, callback_data=f"imgzip:batch:{token}:{action}")

    max_mb = _batch_max_output(data) // MB
    if mode == "size":
        presets = (100, 250, 500, 1000) if data["local"] else (5, 10, 19, 40)
        shortcuts = [button(f"{n} MB", f"m{n}") for n in presets]
        rows = [shortcuts[:2], shortcuts[2:], [button("自定义大小", "custom-size")],
                [button("切回按张数分包", "count")]]
        detail = (f"请输入大小，例如 10 MB 或 512 KB。单包最多 {max_mb:,} MB。" if custom else
                  f"请选择每包大小上限（最多 {max_mb:,} MB）。")
    else:
        shortcuts = [button(f"{n} 张", f"n{n}") for n in (50, 100, 200, 500)]
        rows = [shortcuts[:2], shortcuts[2:], [button("自定义张数", "custom-count")],
                [button("按大小分包", "size")]]
        detail = ("请输入每包最多多少张，例如 150。" if custom else "请选择每包最多多少张图片。")
        detail += f" 单包达到 {max_mb:,} MB 上限时会提前分包。"
    rows.append([InlineKeyboardButton(text="取消", callback_data="cancel")])
    await message.answer(
        f"已收到 {data['name']}，共 {len(data['names']):,} 张图片。\n{detail}\n"
        "图片会员不限次数，使用已有次数时整批扣 1 次。",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode=None,
    )


@router.callback_query(States.choosing_batch, F.data.regexp(
    r"^imgzip:batch:[a-zA-Z0-9_-]+:(?:count|size|custom-count|custom-size|[nm][0-9]{1,4})$",
))
async def image_batch_option(cq: CallbackQuery, state: FSMContext, bot: Bot):
    _, _, token, action = cq.data.split(":")
    data = await state.get_data()
    if not data.get("workdir") or token != _batch_token(data):
        await cq.answer("按钮已过期，请使用本次上传后的选项。", show_alert=True)
        return
    await cq.answer()
    if action in {"count", "size", "custom-count", "custom-size"}:
        mode = action.removeprefix("custom-")
        await state.update_data(batch_mode=mode)
        await _show_batch_options(cq.message, data, mode, custom=action.startswith("custom-"))
        return
    mode = "count" if action[0] == "n" else "size"
    await _run_image_batch(cq.message, cq.from_user.id, state, bot, data, mode, action[1:])


@router.message(States.choosing_batch, F.text, ~F.text.startswith("/"))
async def image_batch_custom(message: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    await _run_image_batch(message, message.from_user.id, state, bot, data, data.get("batch_mode", "count"), message.text)


def _batch_parameters(raw, mode, max_output):
    raw = raw.strip()
    if mode == "count":
        if re.fullmatch(r"[0-9]{1,5}", raw) and 1 <= int(raw) <= image_zip_split.MAX_ENTRIES:
            return {"count": int(raw)}
        raise ValueError(f"请输入 1–{image_zip_split.MAX_ENTRIES:,} 之间的图片张数。")
    match = re.fullmatch(r"([0-9]{1,6}(?:\.[0-9]{1,3})?)\s*(KB|MB|GB)?", raw, re.I)
    if match:
        unit = {"KB": 1024, "MB": MB, "GB": 1024 * MB}[match[2].upper() if match[2] else "MB"]
        size = int(Decimal(match[1]) * unit)
        if 1024 <= size <= max_output:
            return {"size": size}
    raise ValueError(f"请输入 1 KB–{max_output // MB:,} MB 之间的大小，例如 10 MB。")


async def _send_image_part(bot, chat_id, path, filename, caption, timeout):
    for attempt in range(8):
        try:
            await asyncio.wait_for(bot.send_document(
                chat_id, FSInputFile(path, filename=filename), caption=caption, request_timeout=timeout,
            ), timeout + 30)
            return
        except (TelegramRetryAfter, TelegramBadRequest) as exc:
            retry_after = telegram_retry.retry_after_seconds(exc)
            if retry_after is None or attempt == 7:
                raise
            await asyncio.sleep(retry_after + 1)


async def _run_image_batch(message, user_id, state, bot, data, mode, value):
    workdir = data.get("workdir")
    if not workdir or not await _active(state, workdir, States.choosing_batch):
        return
    max_output = _batch_max_output(data)
    try:
        limits = _batch_parameters(value, mode, max_output)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    await state.set_state(States.sending)
    path = Path(workdir) / "image-part.zip"
    reservation = None
    delivered = False
    sent = 0
    try:
        if not await _can_use(user_id):
            raise ValueError("图片会员未生效且无剩余次数。请开通 VIP 月卡。")
        with await asyncio.to_thread(zipfile.ZipFile, data["source"]) as archive:
            images, ranges = await asyncio.to_thread(
                image_zip_split.plan_batches, archive, data["expanded"], max_output, **limits,
            )
            if not await _active(state, workdir, States.sending):
                return
            reservation = await asyncio.to_thread(billing.reserve_processing, user_id, "batch")
            await message.answer(f"共 {len(ranges):,} 包，生成一包就发送一包。")
            stem = Path(data["name"]).stem[:100]
            width = max(2, len(str(len(ranges))))
            timeout = 1800 if data["local"] else 180
            for part, (start, stop) in enumerate(ranges, 1):
                if not await _active(state, workdir, States.sending):
                    return
                try:
                    await asyncio.to_thread(
                        image_zip_split.write_image_archive, archive, images[start:stop], path,
                        limits.get("size", max_output), stored=True,
                    )
                    if not await _active(state, workdir, States.sending):
                        return
                    filename = f"{stem}-{part:0{width}d}-{stop - start}张.zip"
                    await _send_image_part(bot, message.chat.id, path, filename,
                                           f"第 {part:,}/{len(ranges):,} 包，共 {stop - start:,} 张。", timeout)
                    sent += 1
                finally:
                    path.unlink(missing_ok=True)
                if sent < len(ranges):
                    await asyncio.sleep(2)
            delivered = True
    except Exception as exc:
        if await _active(state, workdir, States.sending):
            if not isinstance(exc, (ValueError, TimeoutError)):
                logger.exception("Could not batch image ZIP")
            retry_after = telegram_retry.retry_after_seconds(exc)
            detail = ("Telegram 发送限流，请稍后再试。" if retry_after is not None else
                      str(exc) if isinstance(exc, ValueError) else
                      "文件处理或发送超时，请重试。" if isinstance(exc, TimeoutError) else
                      "分包或发送失败，请重试。")
            await message.answer(f"⚠️ 已发送 {sent:,} 包。{detail}", parse_mode=None)
    finally:
        await _finish_image_job(message, state, workdir, reservation, delivered, States.choosing_batch, "batch")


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
        reservation = await asyncio.to_thread(billing.reserve_processing, cq.from_user.id, "extract")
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
        await _finish_image_job(cq.message, state, workdir, reservation, delivered, States.choosing_extract, "extract")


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
        if not await _can_use(cq.from_user.id):
            raise ValueError("图片会员未生效且无剩余次数。请开通 VIP 月卡。")
        if not await _active(state, workdir, States.sending):
            return
        await cq.message.answer("⏳ 正在按切点打包图片。")
        paired = data.get("paired_txt")
        if paired:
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
            await asyncio.to_thread(image_zip_split.write_paired_txt, paired_source, txt_plans, data["names"])
        max_output = LOCAL_MAX_OUTPUT if data["local"] else image_zip_split.MAX_OUTPUT_BYTES
        await asyncio.to_thread(image_zip_split.write_segments, data["source"], [p[:3] for p in plans], data["expanded"], max_output)
        if not await _active(state, workdir, States.sending):
            return
        reservation = await asyncio.to_thread(billing.reserve_processing, cq.from_user.id, "split")
        for index, (path, start, stop, filename) in enumerate(plans):
            if not await _active(state, workdir, States.sending):
                return
            timeout = 900 if data["local"] else 180
            await asyncio.wait_for(bot.send_document(cq.message.chat.id, FSInputFile(path, filename=filename),
                                                     caption=f"第 {start + 1:,}–{stop:,} 张，共 {stop - start:,} 张。",
                                                     request_timeout=timeout), timeout + 30)
            sent += 1
            if paired and await _active(state, workdir, States.sending):
                label = "前段" if start == 0 else "后段"
                count = stop - start
                txt_name = f"{stem}-{label}-{count}行.txt"
                await asyncio.wait_for(bot.send_document(
                    cq.message.chat.id, FSInputFile(txt_plans[index][0], filename=txt_name),
                    caption=f"对应{label} TXT，共 {count:,} 行，按拆包图片顺序排列。", request_timeout=120,
                ), 150)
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
            await _finish_image_job(cq.message, state, workdir, reservation, delivered, States.choosing, "split")
