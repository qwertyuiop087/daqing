"""图片工具 → 定制图（Telegram 对话流程）。"""
import asyncio
import json
import logging
import re
from contextlib import suppress
from datetime import date
from pathlib import Path
from secrets import token_hex
from threading import Event

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

import letter_service
from config import settings
from database import to_beijing, utcnow
from services import letter_payment
from states import ImageZipMergeStates, ImageZipSplitStates, LetterStates
from utils import telegram_retry
from utils.helpers import cleanup_state, get_workdir
from utils.keyboards import cancel_kb
from utils.payment_wake import wake_payment_loop

router = Router(name="image_letter")
router.message.filter(F.chat.type == "private")
logger = logging.getLogger(__name__)

LETTER_DPI = 200
PREVIEW_DIR = Path(__file__).resolve().parents[1] / "letter_previews"
PREVIEW_LABELS = {"classic": "律师函模板", "redhead": "红头文件版", "double": "双红线版", "minimal": "简约公文版"}
RENDER_SLOTS = asyncio.Semaphore(2)
UPLOAD_SLOTS = asyncio.Semaphore(2)
ALLOWED_EXT = (".csv", ".xlsx", ".xlsm", ".txt")
BUSY_STATES = {
    ImageZipSplitStates.receiving.state,
    ImageZipSplitStates.sending.state,
    ImageZipMergeStates.running.state,
    LetterStates.receiving.state,
    LetterStates.generating.state,
}


def _done_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="继续生成", callback_data="imgzip:letter:new"),
         InlineKeyboardButton(text="返回图片工具", callback_data="menu:image_zip_split")],
    ])


def _letter_payment_keyboard(price, available_channels, quote):
    rows = []
    for channel, label in letter_payment.CHANNEL_NAMES.items():
        if channel in available_channels:
            rows.append([InlineKeyboardButton(
                text=f"{label}支付 · {letter_payment.format_price(price)} USDT",
                callback_data=f"letter:pay:{channel}:{quote}",
            )])
    rows.append([InlineKeyboardButton(text="返回图片工具", callback_data="menu:image_zip_split")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _letter_return_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="返回图片工具", callback_data="menu:image_zip_split")],
    ])


def _template_keyboard(templates, token):
    rows = [[InlineKeyboardButton(text=t["label"], callback_data=f"letter:tpl:{token}:{i}")]
            for i, t in enumerate(templates)]
    rows.append([InlineKeyboardButton(text="❌ 取消", callback_data="cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _send_preview(message, path, caption, keyboard):
    if path and path.is_file():
        try:
            await message.answer_photo(FSInputFile(path), caption=caption, reply_markup=keyboard, parse_mode=None)
            return
        except TelegramAPIError:
            logger.warning("Could not send letter template preview")
        caption += "\n预览图暂不可用，仍可使用下方按钮。"
    await message.answer(caption, reply_markup=keyboard, parse_mode=None)


async def _show_templates(message, state, data):
    templates = data["templates"]
    token = token_hex(8)
    await state.update_data(template_token=token, template=None)
    await state.set_state(LetterStates.choosing_template)
    builtins = (len(templates) == len(PREVIEW_LABELS)
                and {tpl["style"]: tpl["label"] for tpl in templates} == PREVIEW_LABELS)
    caption = f"✅ 已收到 {data['row_count']:,} 条名单。点版式看大图。"
    path = PREVIEW_DIR / "overview.jpg" if builtins else None
    await _send_preview(message, path, caption, _template_keyboard(templates, token))


def _date_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="今天", callback_data="letter:date:today")],
        [InlineKeyboardButton(text="❌ 取消", callback_data="cancel")],
    ])


def _urls_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="跳过（不填写网址）", callback_data="letter:urls:skip")],
        [InlineKeyboardButton(text="❌ 取消", callback_data="cancel")],
    ])


def _order_keyboard(token):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="姓名在前", callback_data=f"letter:order:{token}:name"),
         InlineKeyboardButton(text="手机号在前", callback_data=f"letter:order:{token}:phone")],
        [InlineKeyboardButton(text="❌ 取消", callback_data="cancel")],
    ])


async def _ask_order(message: Message, state: FSMContext, urls: list[str]):
    token = token_hex(8)
    await state.update_data(urls=urls, order_token=token)
    await state.set_state(LetterStates.choosing_order)
    await message.answer("请选择名单里姓名和手机号的顺序：", reply_markup=_order_keyboard(token))


async def _letter_access(user_id: int):
    price = await asyncio.to_thread(letter_payment.get_price)
    if price <= 0:
        return price, True
    return price, await asyncio.to_thread(letter_payment.has_ticket, user_id)


def _today_bj() -> date:
    """服务器按北京时间取“今天”（Railway 默认 UTC）。"""
    return to_beijing(utcnow()).date()


def _date_text(d: date) -> str:
    return f"{d.year} 年 {d.month:02d} 月 {d.day:02d} 日"


def _urls_prompt(date_text: str) -> str:
    return (
        f"发函日期：{date_text}\n"
        "请输入联系网址或联系信息，最多两个，用空格隔开；内容不限，直接发送即可。\n"
        "无需填写可回复“跳过”。"
    )


@router.callback_query(F.data == "imgzip:letter:new")
async def start_letter(cq: CallbackQuery, state: FSMContext):
    if not cq.message or cq.message.chat.type != "private" or cq.message.chat.id != cq.from_user.id:
        await cq.answer("请在机器人私聊中使用。", show_alert=True)
        return
    price, has_ticket = await _letter_access(cq.from_user.id)
    if price > 0 and not has_ticket:
        available = await asyncio.to_thread(letter_payment.channels)
        await cq.answer()
        await cq.message.answer(
            f"💰 定制图 · 单次 {letter_payment.format_price(price)} USDT\n\n"
            "当前没有可用的定制图次数，请先支付一次。\n"
            "图片会员/VIP 月卡不包含定制图，需要单独购买次数。\n"
            "支付成功后返回图片工具，重新点击「定制图」即可继续。"
            + ("" if available else "\n收款渠道暂未配置，请联系管理员。"),
            reply_markup=_letter_payment_keyboard(price, available, token_hex(12)),
            parse_mode=None,
        )
        return
    await cleanup_state(state)
    await state.set_data({"workdir": get_workdir(cq.from_user.id)})
    await state.set_state(LetterStates.waiting_file)
    await cq.answer()
    price_line = ("当前定制图免费（后台设置 0）。" if price <= 0 else
                  f"定制图单次：{letter_payment.format_price(price)} USDT。图片会员/VIP 月卡不包含定制图。"
                  "已检测到已支付次数，本次生成扣 1 次；发送失败会自动退回。")
    await cq.message.answer(
        "📄 定制图\n\n"
        f"请上传 .csv / .xlsx / .txt 名单，每批最多 {letter_service.MAX_ROWS:,} 条，文件最多 {letter_service.MAX_UPLOAD_BYTES // 1024**2} MB。\n"
        "名单必须包含：银行卡、姓名、身份证、金额、手机号（五列缺一不可）。\n"
        "缺少字段或有多余列会提示你修改后重新上传。\n"
        "没有表头也可以。Excel 的身份证号和银行卡号须从原始数据按文本导入。\n"
        "生成前可选择姓名/手机号顺序并输入自定义名称（用于压缩包和名单文件名）。\n"
        "生成带律所抬头、联系单位、地址、信用代码和盖章的律师函；大批量结果会按包陆续发送。\n"
        + price_line,
        reply_markup=cancel_kb(),
    )


@router.callback_query(F.data.regexp(r"^letter:pay:(dali|okpay):[a-f0-9]{24}$"))
async def letter_pay(cq: CallbackQuery, state: FSMContext):
    if not cq.message or cq.message.chat.type != "private" or cq.message.chat.id != cq.from_user.id:
        await cq.answer("请在机器人私聊中使用。", show_alert=True)
        return
    if await state.get_state() in BUSY_STATES:
        await cq.answer("当前任务正在处理。", show_alert=True)
        return
    _, _, channel, quote = cq.data.split(":")
    await cq.answer("正在创建支付订单…")
    try:
        order = await asyncio.to_thread(letter_payment.start_order, cq.from_user.id, channel, quote)
    except ValueError as exc:
        await cq.message.answer(str(exc), reply_markup=_letter_return_keyboard())
        return
    except Exception:
        logger.exception("Could not create letter payment order")
        await cq.message.answer("创建支付订单失败，请稍后重试。", reply_markup=_letter_return_keyboard())
        return
    if order.status in ("paid", "used"):
        await cq.answer("订单已支付，可返回图片工具重新打开定制图。", show_alert=True)
        return
    if not order.pay_url:
        await cq.message.answer("已有支付订单正在生成，请稍后再试。", reply_markup=_letter_return_keyboard())
        return
    wake_payment_loop()
    wallet_name = letter_payment.CHANNEL_NAMES["okpay" if order.coin == "okpay" else "dali"]
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="去支付", url=order.pay_url)],
        [InlineKeyboardButton(text="我已支付，查询状态", callback_data=f"letter:check:{order.order_id}")],
        [InlineKeyboardButton(text="返回图片工具", callback_data="menu:image_zip_split")],
    ])
    await cq.message.answer(
        f"定制图订单 · {wallet_name}\n"
        f"应付：{order.amount} USDT\n"
        f"订单号：{order.order_id}\n"
        "付款后自动到账；返回图片工具 → 定制图 即可继续。",
        reply_markup=keyboard, parse_mode=None,
    )


@router.callback_query(F.data.regexp(r"^letter:check:letterpay_[a-f0-9]{24}$"))
async def letter_check_payment(cq: CallbackQuery):
    if not cq.message or cq.message.chat.type != "private" or cq.message.chat.id != cq.from_user.id:
        await cq.answer("请在机器人私聊中查询订单。", show_alert=True)
        return
    order_id = cq.data.rsplit(":", 1)[-1]
    order = await asyncio.to_thread(letter_payment.find_order, cq.from_user.id, order_id)
    if order is None:
        await cq.answer("订单不存在。", show_alert=True)
        return
    if order.status == "used":
        await cq.answer("这次定制图次数已使用。", show_alert=True)
        return
    if order.status == "paid":
        await cq.answer("已支付，可返回图片工具重新打开定制图。", show_alert=True)
        return
    if order.status == "link_failed":
        await cq.answer("支付链接生成失败，请返回重新下单。", show_alert=True)
        return
    await cq.answer("正在查询支付状态…")
    try:
        paid, amount, txid = await asyncio.to_thread(letter_payment.query_payment, order)
        if paid:
            notice = await asyncio.to_thread(letter_payment.confirm_order, order.order_id, amount, txid)
            if not notice:
                await cq.message.answer("订单已支付，可返回图片工具重新打开定制图。",
                                        reply_markup=_letter_return_keyboard())
            else:
                await cq.message.answer(notice, parse_mode="HTML", reply_markup=_letter_return_keyboard())
            return
        if order.status == "timeout":
            await cq.message.answer("订单已超时。若已付款，请联系管理员核对。",
                                    reply_markup=_letter_return_keyboard())
        else:
            await cq.message.answer("暂未查到付款，请完成支付后再查询。")
    except Exception:
        logger.exception("Could not check letter payment order")
        await cq.message.answer("暂时无法查询订单，请稍后再试。")


@router.message(LetterStates.waiting_file, F.document)
async def letter_upload(message: Message, state: FSMContext, bot: Bot):
    price, has_ticket = await _letter_access(message.from_user.id)
    if price > 0 and not has_ticket:
        await message.answer("定制图需要先支付一次，请返回图片工具重新打开定制图。",
                             reply_markup=_letter_return_keyboard())
        return
    doc = message.document
    name = doc.file_name or ""
    suffix = Path(name).suffix.lower()
    if suffix not in ALLOWED_EXT:
        await message.answer("请上传 .csv / .xlsx / .txt 名单文件。")
        return
    limit = letter_service.MAX_UPLOAD_BYTES
    if (doc.file_size or 0) > limit:
        await message.answer(f"名单文件最大 {limit // 1024**2} MB。")
        return
    data = await state.get_data()
    workdir = data.get("workdir")
    if not workdir or await state.get_state() != LetterStates.waiting_file.state:
        return
    await state.set_state(LetterStates.receiving)
    path = Path(workdir) / f"upload{suffix}"
    stored = False
    try:
        await message.answer("⏳ 正在读取名单…")
        await bot.download(doc, destination=path, timeout=120)
        if path.stat().st_size > limit:
            raise ValueError(f"名单文件最大 {limit // 1024**2} MB。")
        if not await _is_active(state, workdir, LetterStates.receiving):
            return
        templates = letter_service.scan_templates()
        if not templates:
            raise ValueError("没有可用版式，请联系管理员。")
        rows_path = Path(workdir) / "rows.jsonl"
        async with UPLOAD_SLOTS:
            if not await _is_active(state, workdir, LetterStates.receiving):
                return
            row_count = await asyncio.to_thread(_save_upload_rows, path, rows_path)
        if not await _is_active(state, workdir, LetterStates.receiving):
            return
        await state.update_data(rows_path=str(rows_path), row_count=row_count, templates=templates)
        await state.set_state(LetterStates.choosing_template)
        stored = True
    except ValueError as exc:
        if await _is_active(state, workdir, LetterStates.receiving):
            await message.answer(f"⚠️ {exc}", parse_mode=None, reply_markup=cancel_kb())
    except Exception:
        logger.exception("Could not read letter list")
        if await _is_active(state, workdir, LetterStates.receiving):
            await message.answer("⚠️ 读取名单失败，请检查文件格式后重试。", parse_mode=None)
    finally:
        path.unlink(missing_ok=True)
        if not stored and await _is_active(state, workdir, LetterStates.receiving):
            await state.set_state(LetterStates.waiting_file)
    if not stored:
        return
    await _show_templates(message, state, await state.get_data())


@router.message(LetterStates.waiting_file, F.text, ~F.text.startswith("/"))
async def letter_wait_file_text(message: Message):
    await message.answer("请上传名单文件（.csv / .xlsx / .txt）。", reply_markup=cancel_kb())


@router.callback_query(F.data.regexp(r"^letter:tpl:[a-f0-9]{16}:[0-9]{1,4}$"))
async def letter_pick_template(cq: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    _, _, token, index = cq.data.split(":")
    if (not data.get("rows_path") or data.get("template_token") != token
            or await state.get_state() != LetterStates.choosing_template.state):
        await cq.answer("任务已过期，请重新开始。", show_alert=True)
        return
    templates = data.get("templates", [])
    idx = int(index)
    if idx >= len(templates):
        await cq.answer("模板已变化，请重新上传名单。", show_alert=True)
        return
    tpl = templates[idx]
    token = token_hex(8)
    await state.update_data(template=tpl, template_token=token)
    await state.set_state(LetterStates.previewing_template)
    await cq.answer()
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="使用这个模板", callback_data=f"letter:preview:use:{token}")],
        [InlineKeyboardButton(text="返回模板列表", callback_data=f"letter:preview:back:{token}")],
        [InlineKeyboardButton(text="取消", callback_data="cancel")],
    ])
    await _send_preview(cq.message, PREVIEW_DIR / f"{tpl['style']}.jpg",
                        f"{tpl['label']} · 示例预览", keyboard)


@router.callback_query(F.data.regexp(r"^letter:preview:(use|back):[a-f0-9]{16}$"))
async def letter_confirm_template(cq: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    _, _, action, token = cq.data.split(":")
    if (not data.get("template") or data.get("template_token") != token
            or await state.get_state() != LetterStates.previewing_template.state):
        await cq.answer("这张预览已过期，请使用最新的选项。", show_alert=True)
        return
    if action == "back":
        await state.set_state(LetterStates.choosing_template)
        await cq.answer()
        await _show_templates(cq.message, state, data)
        return
    await state.set_state(LetterStates.waiting_creditor)
    await cq.answer()
    await cq.message.answer(
        f"已选择模板：{data['template']['label']}。\n请输入债权机构名称（本批所有函件统一使用）：",
        reply_markup=cancel_kb(),
        parse_mode=None,
    )


@router.message(LetterStates.waiting_creditor, F.text, ~F.text.startswith("/"))
async def letter_creditor(message: Message, state: FSMContext):
    creditor = (message.text or "").strip()
    if not creditor or len(creditor) > 100 or any(ord(ch) < 32 for ch in creditor):
        await message.answer("请输入 1–100 字的债权机构名称，使用一行。")
        return
    await state.update_data(creditor=creditor)
    await state.set_state(LetterStates.waiting_date)
    await message.answer(
        f"债权机构：{creditor}\n"
        "右下角日期用今天吗？回复“今天”使用当天日期，或直接发送自定义日期"
        "（如 2027-01-05 / 2027年1月5日）。",
        reply_markup=_date_keyboard(), parse_mode=None,
    )


@router.callback_query(F.data == "letter:date:today", StateFilter(LetterStates.waiting_date))
async def letter_date_today(cq: CallbackQuery, state: FSMContext):
    date_text = _date_text(_today_bj())
    await state.update_data(date_text=date_text)
    await state.set_state(LetterStates.waiting_urls)
    await cq.answer()
    await cq.message.answer(_urls_prompt(date_text), reply_markup=_urls_keyboard(), parse_mode=None)


@router.message(LetterStates.waiting_date, F.text, ~F.text.startswith("/"))
async def letter_date_text(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if text.lower() in ("今天", "今日", "当天", "默认", "today"):
        d = _today_bj()
    else:
        d = letter_service.parse_date(text)
        if d is None:
            await message.answer("日期格式不对。请回复“今天”，或发送如 2027-01-05 / 2027年1月5日。",
                                 reply_markup=_date_keyboard())
            return
    date_text = _date_text(d)
    await state.update_data(date_text=date_text)
    await state.set_state(LetterStates.waiting_urls)
    await message.answer(_urls_prompt(date_text), reply_markup=_urls_keyboard())


@router.callback_query(F.data == "letter:urls:skip", StateFilter(LetterStates.waiting_urls))
async def letter_urls_skip(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    await _ask_order(cq.message, state, [])


@router.callback_query(F.data.regexp(r"^letter:order:[a-f0-9]{16}:(name|phone)$"))
async def letter_order(cq: CallbackQuery, state: FSMContext):
    if not cq.message or cq.message.chat.type != "private" or cq.message.chat.id != cq.from_user.id:
        await cq.answer("请在机器人私聊中使用。", show_alert=True)
        return
    _, _, token, choice = cq.data.split(":")
    data = await state.get_data()
    workdir = data.get("workdir")
    if not workdir or token != data.get("order_token") or not await _is_active(state, workdir, LetterStates.choosing_order):
        await cq.answer("该任务正在处理或已结束。", show_alert=True)
        return
    # MemoryStorage updates synchronously here, before the first network await.
    await state.update_data(order_token=None,
                            order="phone_first" if choice == "phone" else "name_first")
    await state.set_state(LetterStates.waiting_name)
    try:
        await cq.answer()
    except TelegramAPIError:
        logger.warning("Could not acknowledge letter callback")
    await cq.message.answer(
        "请输入自定义名称（用于压缩包和名单文件名），例如：大晴。\n"
        "直接发送名称即可，回复“默认”使用“律师函”。",
        reply_markup=cancel_kb(),
    )


@router.message(LetterStates.waiting_name, F.text, ~F.text.startswith("/"))
async def letter_batch_name(message: Message, state: FSMContext, bot: Bot):
    text = (message.text or "").strip()
    data = await state.get_data()
    workdir = data.get("workdir")
    if not workdir or not await _is_active(state, workdir, LetterStates.waiting_name):
        await message.answer("该任务已经结束，请重新开始。", parse_mode=None)
        return
    if not text:
        await message.answer("名称不能为空，请重新发送，或回复“默认”。", reply_markup=cancel_kb())
        return
    order = data.get("order") or "name_first"
    batch_name = letter_service.clean_batch_name(text)
    await state.update_data(batch_name=batch_name, order=None)
    await state.set_state(LetterStates.generating)
    data = await state.get_data()
    await _generate_job(message, message.from_user.id, state, bot, order, data)


@router.message(LetterStates.waiting_urls, F.text, ~F.text.startswith("/"))
async def letter_urls_text(message: Message, state: FSMContext, bot: Bot):
    text = (message.text or "").strip()
    if text.lower() in ("跳过", "略过", "默认", "skip", "不填"):
        urls: list[str] = []
    else:
        tokens = [t for t in re.split(r"\s+", text) if t]
        urls = [" ".join(tokens)] if len(tokens) > 2 else tokens
        urls = letter_service.validate_contact_urls(urls)
    await _ask_order(message, state, urls)


async def _is_active(state, workdir, expected):
    return await state.get_state() == expected.state and (await state.get_data()).get("workdir") == workdir


def _save_upload_rows(path, destination):
    rows = letter_service.load_upload_rows(path)
    with destination.open("w", encoding="utf-8", newline="\n") as output:
        for row in rows:
            output.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    return len(rows)


def _iter_saved_rows(path):
    with path.open(encoding="utf-8") as source:
        for line in source:
            yield json.loads(line)


async def _next_letter_part(parts, stopped):
    async with RENDER_SLOTS:
        task = asyncio.create_task(asyncio.to_thread(next, parts, None))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            stopped.set()
            result, = await asyncio.gather(task, return_exceptions=True)
            if isinstance(result, letter_service.LetterPart):
                result.path.unlink(missing_ok=True)
            raise


async def _letter_progress(status, state, workdir, stats, total, stopped):
    while True:
        await asyncio.sleep(15)
        if not await _is_active(state, workdir, LetterStates.generating):
            stopped.set()
            return
        try:
            await status.edit_text(f"定制图 · 已生成 {stats['generated']:,}/{total:,} 张\n"
                                   f"已发送 {stats['sent_rows']:,} 张 · {stats['sent_parts']:,} 包。")
        except TelegramAPIError:
            pass


async def _send_part_roster(bot, user_id, part, workdir):
    if not part.roster_name:
        return
    path = Path(workdir) / part.roster_name
    try:
        path.write_bytes(part.roster)
        for attempt in range(6):
            try:
                await asyncio.wait_for(bot.send_document(
                    chat_id=user_id, document=FSInputFile(path, filename=part.roster_name),
                    caption=f"名单 · 第 {part.first}–{part.last} 条",
                    parse_mode=None, request_timeout=900,
                ), 930)
                return
            except (TelegramRetryAfter, TelegramBadRequest) as exc:
                retry_after = telegram_retry.retry_after_seconds(exc)
                if retry_after is None or attempt == 5:
                    raise
                await asyncio.sleep(retry_after + 1)
    except (TimeoutError, TelegramNetworkError):
        logger.warning("Could not send part roster")
    except Exception:
        logger.exception("Could not send part roster")
    finally:
        path.unlink(missing_ok=True)


async def _send_letter_part(bot, user_id, part, state, workdir):
    for attempt in range(8):
        if not await _is_active(state, workdir, LetterStates.generating):
            return False
        try:
            await asyncio.wait_for(bot.send_document(
                chat_id=user_id, document=FSInputFile(part.path, filename=part.path.name),
                caption=part.summary, parse_mode=None, request_timeout=900,
            ), 930)
            await _send_part_roster(bot, user_id, part, workdir)
            return True
        except (TelegramRetryAfter, TelegramBadRequest) as exc:
            retry_after = telegram_retry.retry_after_seconds(exc)
            if retry_after is None or attempt == 7:
                raise
            await asyncio.sleep(retry_after + 1)


async def _generate_job(message: Message, user_id: int, state: FSMContext, bot: Bot, order: str, data):
    workdir = data["workdir"]
    letter_order_id = None
    price = 0
    delivered = uncertain = False
    parts = rows = progress_task = None
    stopped = Event()
    stats = {"generated": 0, "sent_rows": 0, "sent_parts": 0}
    total = data["row_count"]
    try:
        if not await _is_active(state, workdir, LetterStates.generating):
            return
        price = await asyncio.to_thread(letter_payment.get_price)
        if price > 0:
            letter_order_id = await asyncio.to_thread(letter_payment.reserve_ticket, user_id)
        status = await message.answer(f"⏳ 定制图已开始处理，共 {total:,} 条。完成一包就发送一包。")
        if not await _is_active(state, workdir, LetterStates.generating):
            return
        rows = _iter_saved_rows(Path(data["rows_path"]))
        max_output = 250 * 1024**2 if settings.TELEGRAM_LOCAL_API_URL else letter_service.MAX_ZIP_OUTPUT
        batch_name = data.get("batch_name") or "律师函"
        parts = letter_service.iter_letter_parts(
            rows, total, data["template"], Path(workdir), data.get("creditor", ""), data.get("date_text", ""),
            data.get("urls", []), dpi=LETTER_DPI, order=order, batch_name=batch_name,
            user_id=user_id, max_output=max_output,
            cancelled=lambda: stopped.is_set() or not Path(workdir).is_dir(),
            progress=lambda count: stats.update(generated=count),
        )
        if isinstance(status, Message):
            progress_task = asyncio.create_task(_letter_progress(status, state, workdir, stats, total, stopped))
        while await _is_active(state, workdir, LetterStates.generating):
            part = await _next_letter_part(parts, stopped)
            if part is None:
                delivered = stats["sent_rows"] == total
                break
            try:
                if not await _is_active(state, workdir, LetterStates.generating):
                    return
                if not await _send_letter_part(bot, user_id, part, state, workdir):
                    return
                stats.update(sent_rows=part.last, sent_parts=stats["sent_parts"] + 1)
                if part.last == total:
                    delivered = True
                    break
            except (TimeoutError, TelegramNetworkError):
                uncertain = True
                raise ValueError("本包发送结果未确认，请先查看聊天记录。此次任务已结束。") from None
            finally:
                try:
                    part.path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove a temporary letter ZIP")
    except Exception as exc:
        if await _is_active(state, workdir, LetterStates.generating):
            if isinstance(exc, ValueError):
                detail = str(exc)
            else:
                logger.exception("Letter generation failed")
                detail = "生成或发送失败，请重试。"
            sent = f"已确认发送 {stats['sent_rows']:,} 条、{stats['sent_parts']:,} 包。" if stats["sent_parts"] else ""
            await message.answer(f"⚠️ {sent}{detail}", parse_mode=None)
    finally:
        stopped.set()
        if progress_task:
            progress_task.cancel()
            with suppress(asyncio.CancelledError):
                await progress_task
        try:
            if parts is not None:
                parts.close()
        except OSError:
            logger.warning("Could not remove a partial letter ZIP")
        finally:
            if rows is not None:
                rows.close()
        settled = True
        try:
            if letter_order_id is not None:
                settled = await asyncio.to_thread(letter_payment.settle_ticket, letter_order_id, delivered)
        except Exception:
            settled = False
            logger.exception("Could not settle letter payment ticket")
        if await _is_active(state, workdir, LetterStates.generating):
            if delivered:
                await cleanup_state(state)
                detail = ("本次免费。" if price <= 0 else
                          "已扣 1 次定制图次数。" if settled else "定制图次数结算暂不可确认，请查看订单。")
                await message.answer(
                    f"✅ 文件已发送。共 {stats['sent_rows']:,} 张、{stats['sent_parts']:,} 包。{detail}",
                    reply_markup=_done_keyboard(),
                )
            else:
                if uncertain:
                    await cleanup_state(state)
                if letter_order_id is not None:
                    await message.answer("本批未完整送达，已退回定制图次数。" if settled
                                         else "退回暂未确认，请在订单记录中核对。")
                if not uncertain:
                    await _ask_order(message, state, data.get("urls", []))
