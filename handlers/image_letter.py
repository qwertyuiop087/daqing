"""图片工具 → 律师函生成（Telegram 对话流程）。"""
import asyncio
import json
import logging
import re
from datetime import date
from pathlib import Path
from secrets import token_hex

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

import letter_service
from config import settings
from database import to_beijing, utcnow
from services import image_zip_billing as billing
from states import ImageZipSplitStates, LetterStates
from utils.helpers import cleanup_state, get_workdir
from utils.keyboards import cancel_kb

router = Router(name="image_letter")
router.message.filter(F.chat.type == "private")
logger = logging.getLogger(__name__)

LETTER_DPI = 200
RENDER_SLOTS = asyncio.Semaphore(2)
ALLOWED_EXT = (".csv", ".xlsx", ".xlsm", ".txt")
BUSY_STATES = {
    ImageZipSplitStates.receiving.state,
    ImageZipSplitStates.sending.state,
    LetterStates.receiving.state,
    LetterStates.generating.state,
}


def _paywall_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="开通 VIP 月卡", callback_data="vip:quote:full"),
         InlineKeyboardButton(text="我的次数", callback_data="imgzip:mine")],
        [InlineKeyboardButton(text="返回图片工具", callback_data="menu:image_zip_split")],
    ])


def _done_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="继续生成", callback_data="imgzip:letter:new"),
         InlineKeyboardButton(text="我的次数", callback_data="imgzip:mine")],
        [InlineKeyboardButton(text="返回图片工具", callback_data="menu:image_zip_split")],
    ])


def _template_keyboard(templates):
    rows = [[InlineKeyboardButton(text=t["label"], callback_data=f"letter:tpl:{i}")]
            for i, t in enumerate(templates)]
    rows.append([InlineKeyboardButton(text="❌ 取消", callback_data="cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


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
    await message.answer("请选择名单.txt 的姓名和手机号列顺序：", reply_markup=_order_keyboard(token))


async def _can_use(user_id: int) -> bool:
    credits, expiry = await asyncio.to_thread(billing.access, user_id)
    return credits > 0 or bool(expiry and expiry > utcnow())


def _today_bj() -> date:
    """服务器按北京时间取“今天”（Railway 默认 UTC）。"""
    return to_beijing(utcnow()).date()


def _date_text(d: date) -> str:
    return f"{d.year} 年 {d.month:02d} 月 {d.day:02d} 日"


def _urls_prompt(date_text: str) -> str:
    return (
        f"发函日期：{date_text}\n"
        "如需添加联系网址，请发送管理员已登记的网址，最多两个，用空格隔开。\n"
        "无需网址可回复“跳过”。"
    )


@router.callback_query(F.data == "imgzip:letter:new")
async def start_letter(cq: CallbackQuery, state: FSMContext):
    if not cq.message or cq.message.chat.type != "private" or cq.message.chat.id != cq.from_user.id:
        await cq.answer("请在机器人私聊中使用。", show_alert=True)
        return
    if await state.get_state() in BUSY_STATES:
        await cq.answer("当前任务正在处理。", show_alert=True)
        return
    if not await _can_use(cq.from_user.id):
        await cq.answer("图片会员未生效且无剩余次数。", show_alert=True)
        await cq.message.answer("请先开通 VIP 月卡，然后再使用律师函生成。", reply_markup=_paywall_keyboard())
        return
    if await state.get_state() in BUSY_STATES:
        await cq.answer("当前任务正在处理。", show_alert=True)
        return
    await cleanup_state(state)
    await state.set_data({"workdir": get_workdir(cq.from_user.id)})
    await state.set_state(LetterStates.waiting_file)
    await cq.answer()
    await cq.message.answer(
        "📄 律师函生成\n\n"
        f"请上传 .csv / .xlsx / .txt 名单，每批最多 {letter_service.MAX_ROWS} 条，文件最多 2 MB。\n"
        "名单必须包含：银行卡、姓名、身份证、金额、手机号（五列缺一不可）。\n"
        "缺少字段或有多余列会提示你修改后重新上传。\n"
        "没有表头也可以。Excel 的身份证号和银行卡号须从原始数据按文本导入。\n"
        "默认生成未盖章草稿。\n"
        "图片会员不限次数，使用已有次数时整批扣 1 次。",
        reply_markup=cancel_kb(),
    )


@router.message(LetterStates.waiting_file, F.document)
async def letter_upload(message: Message, state: FSMContext, bot: Bot):
    if not await _can_use(message.from_user.id):
        await message.answer("图片会员未生效且无剩余次数。请先开通 VIP 月卡。", reply_markup=_paywall_keyboard())
        return
    doc = message.document
    name = doc.file_name or ""
    suffix = Path(name).suffix.lower()
    if suffix not in ALLOWED_EXT:
        await message.answer("请上传 .csv / .xlsx / .txt 名单文件。")
        return
    if (doc.file_size or 0) > min(settings.MAX_FILE_SIZE, letter_service.MAX_UPLOAD_BYTES):
        await message.answer("名单文件最大 2 MB。")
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
        rows = await asyncio.to_thread(letter_service.load_upload_rows, path)
        if not await _is_active(state, workdir, LetterStates.receiving):
            return
        templates = letter_service.scan_templates()
        if not templates:
            raise ValueError("没有可用版式，请联系管理员。")
        rows_path = Path(workdir) / "rows.json"
        rows_path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        await state.update_data(rows_path=str(rows_path), row_count=len(rows), templates=templates)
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
    await message.answer(
        f"✅ 已收到 {len(rows)} 条名单。\n请选择模板：",
        reply_markup=_template_keyboard(templates),
        parse_mode=None,
    )


@router.message(LetterStates.waiting_file, F.text, ~F.text.startswith("/"))
async def letter_wait_file_text(message: Message):
    await message.answer("请上传名单文件（.csv / .xlsx / .txt）。", reply_markup=cancel_kb())


@router.callback_query(F.data.regexp(r"^letter:tpl:\d+$"), StateFilter(LetterStates.choosing_template))
async def letter_pick_template(cq: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("rows_path"):
        await cq.answer("任务已过期，请重新开始。", show_alert=True)
        return
    templates = data.get("templates", [])
    idx = int(cq.data.rsplit(":", 1)[-1])
    if idx >= len(templates):
        await cq.answer("模板已变化，请重新上传名单。", show_alert=True)
        return
    tpl = templates[idx]
    await state.update_data(template=tpl)
    await state.set_state(LetterStates.waiting_creditor)
    await cq.answer()
    await cq.message.answer(
        f"已选择模板：{tpl['label']}。\n请输入债权机构名称（本批所有函件统一使用）：",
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
async def letter_order(cq: CallbackQuery, state: FSMContext, bot: Bot):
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
    await state.set_state(LetterStates.generating)
    await state.update_data(order_token=None)
    try:
        await cq.answer()
    except TelegramAPIError:
        logger.warning("Could not acknowledge letter callback")
    await _generate_job(cq.message, cq.from_user.id, state, bot,
                        "phone_first" if choice == "phone" else "name_first", data)


@router.message(LetterStates.waiting_urls, F.text, ~F.text.startswith("/"))
async def letter_urls_text(message: Message, state: FSMContext, bot: Bot):
    text = (message.text or "").strip()
    if text.lower() in ("跳过", "略过", "默认", "skip", "不填"):
        urls: list[str] = []
    else:
        tokens = [t for t in re.split(r"\s+", text) if t]
        if len(tokens) > 2:
            await message.answer("最多两个网址，请用空格隔开重新发送。")
            return
        data = await state.get_data()
        try:
            urls = letter_service.approved_urls(message.from_user.id, data.get("creditor", ""), tokens)
        except ValueError as exc:
            await message.answer(str(exc), parse_mode=None)
            return
    await _ask_order(message, state, urls)


async def _is_active(state, workdir, expected):
    return await state.get_state() == expected.state and (await state.get_data()).get("workdir") == workdir


async def _generate_job(message: Message, user_id: int, state: FSMContext, bot: Bot, order: str, data):
    workdir = data["workdir"]
    reservation = None
    delivered = uncertain = False
    zip_path = None
    try:
        if not await _is_active(state, workdir, LetterStates.generating):
            return
        await message.answer("⏳ 正在处理，按顺序生成文件…")
        async with RENDER_SLOTS:
            if not await _is_active(state, workdir, LetterStates.generating):
                return
            reservation = await asyncio.to_thread(billing.reserve_processing, user_id, "letter")
            rows = await asyncio.to_thread(_read_saved_rows, Path(data["rows_path"]))
            max_output = 1000 * 1024**2 if settings.TELEGRAM_LOCAL_API_URL else letter_service.MAX_ZIP_OUTPUT
            zip_path, summary = await asyncio.to_thread(
                letter_service.generate_zip, rows, data["template"], Path(workdir),
                data.get("creditor", ""), data.get("date_text", ""), data.get("urls", []),
                dpi=LETTER_DPI, order=order, user_id=user_id, max_output=max_output,
                cancelled=lambda: not Path(workdir).is_dir(),
            )
        if not await _is_active(state, workdir, LetterStates.generating):
            return
        await message.answer("⏳ 正在发送压缩包…")
        if not await _is_active(state, workdir, LetterStates.generating):
            return
        try:
            await asyncio.wait_for(bot.send_document(
                chat_id=user_id, document=FSInputFile(zip_path, filename=zip_path.name),
                caption=summary, parse_mode=None, request_timeout=900,
            ), 930)
        except (TimeoutError, TelegramNetworkError):
            uncertain = True
            raise ValueError("发送结果未确认，请先查看聊天记录。此次任务已结束。") from None
        delivered = True
    except Exception as exc:
        if await _is_active(state, workdir, LetterStates.generating):
            if isinstance(exc, ValueError):
                detail = str(exc)
            else:
                logger.exception("Letter generation failed")
                detail = "生成或发送失败，请重试。"
            await message.answer(f"⚠️ {detail}", parse_mode=None)
    finally:
        if zip_path is not None:
            try:
                zip_path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove a temporary letter ZIP")
        settled = True
        try:
            if reservation is not None:
                settled = await asyncio.to_thread(billing.settle_use, reservation, delivered)
            elif delivered:
                await asyncio.to_thread(billing.record_unlimited_use, user_id, "letter")
        except Exception:
            settled = False
            logger.exception("Could not settle letter generation")
        if await _is_active(state, workdir, LetterStates.generating):
            if delivered:
                await cleanup_state(state)
                detail = ("图片会员权益，本次不扣次数。" if reservation is None else
                          "已扣 1 次。" if settled else "次数结算暂不可确认，请查看次数余额。")
                await message.answer(f"✅ 文件已发送。{detail}", reply_markup=_done_keyboard())
            else:
                if uncertain:
                    await cleanup_state(state)
                if reservation is not None:
                    await message.answer("本次未确认送达，已退回 1 次。" if settled
                                         else "退回暂未确认，系统会回收超时的次数预留。")
                if not uncertain:
                    await _ask_order(message, state, data.get("urls", []))


def _read_saved_rows(path):
    return json.loads(path.read_text(encoding="utf-8"))
