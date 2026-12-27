"""Telegram workflow for cutting an image ZIP at a selected picture."""
import asyncio
import logging
import zipfile
from pathlib import Path
from secrets import token_hex

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import settings
from services import image_zip_split
from services.file_ops import sanitize_filename
from states import ImageZipSplitStates as States
from utils.helpers import cleanup_state, ensure_member, get_workdir
from utils.keyboards import cancel_kb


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
    buttons.append([InlineKeyboardButton(text="查看图片序号", callback_data="imgzip:list")])
    buttons.append([InlineKeyboardButton(text="取消", callback_data="cancel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def _active(state, workdir, expected):
    return await state.get_state() == expected.state and (await state.get_data()).get("workdir") == workdir


@router.callback_query(F.data == "menu:image_zip_split")
async def menu_image_zip(cq: CallbackQuery, state: FSMContext):
    if not await ensure_member(cq):
        return
    if await state.get_state() in BUSY:
        await cq.answer("当前图片包正在处理。", show_alert=True)
        return
    await cleanup_state(state)
    await state.set_data({"workdir": get_workdir(cq.from_user.id)})
    await state.set_state(States.waiting_zip)
    await cq.answer()
    limit = LOCAL_MAX_UPLOAD if settings.TELEGRAM_LOCAL_API_URL else settings.MAX_ZIP_SIZE
    await cq.message.answer(
        f"🖼 <b>图片拆包</b>\n\n先上传一个图片 ZIP（最多 {limit // 1024**2} MB）。\n"
        "再发手机号、图片文件名或序号定位。前段包含切点图片，后段从下一张开始。\n"
        "图片按 ZIP 内原顺序排列。",
        reply_markup=cancel_kb(),
    )


@router.message(States.waiting_zip, F.document)
async def receive_zip(message: Message, state: FSMContext, bot: Bot):
    if not await ensure_member(message):
        return
    document = message.document
    name = sanitize_filename(document.file_name or "图片.zip")
    local = bool(settings.TELEGRAM_LOCAL_API_URL)
    limit = LOCAL_MAX_UPLOAD if local else settings.MAX_ZIP_SIZE
    expanded = LOCAL_MAX_EXPANDED if local else settings.MAX_ZIP_BATCH_TOTAL_SIZE
    if not name.lower().endswith(".zip") or (document.file_size or 0) > limit:
        await message.answer(f"请发送一个不超过 {limit // 1024**2} MB 的 ZIP 文件。")
        return
    workdir = (await state.get_data()).get("workdir")
    if not workdir or await state.get_state() != States.waiting_zip.state:
        return
    source = Path(workdir) / "source.zip"
    await state.set_state(States.receiving)
    try:
        await message.answer("⏳ 正在接收 ZIP 并读取图片目录，大文件需要一些时间。")
        if local:
            remote = await asyncio.wait_for(bot.get_file(document.file_id, request_timeout=900), 960)
            source = Path(remote.file_path or "")
            if not source.is_absolute() or not source.is_file():
                raise ValueError("机器人无法读取本地 Bot API 的文件路径，请检查共享目录配置。")
        else:
            await bot.download(document, destination=source, timeout=120)
        if source.stat().st_size > limit:
            raise ValueError(f"ZIP 超过 {limit // 1024**2} MB。")
        names = await asyncio.to_thread(image_zip_split.image_names, source, expanded)
    except Exception as exc:
        if not local:
            source.unlink(missing_ok=True)
        if await _active(state, workdir, States.receiving):
            await state.set_state(States.waiting_zip)
            if not isinstance(exc, (ValueError, zipfile.BadZipFile, TimeoutError)):
                logger.exception("Could not receive image archive")
            detail = str(exc) if isinstance(exc, ValueError) else "ZIP 接收或读取失败，请检查压缩包后重试。"
            await message.answer(f"⚠️ {detail}", parse_mode=None)
        return
    if await _active(state, workdir, States.receiving):
        await state.update_data(source=str(source), name=name, names=names, expanded=expanded, local=local)
        await state.set_state(States.choosing)
        await message.answer(f"✅ 已收到 {name}，共 {len(names):,} 张图片。请输入手机号、图片文件名或序号。",
                             parse_mode=None, reply_markup=_keyboard())


@router.callback_query(States.choosing, F.data == "imgzip:list")
async def send_index(cq: CallbackQuery, state: FSMContext, bot: Bot):
    names = (await state.get_data()).get("names", [])
    await cq.answer()
    content = "".join(f"{index}\t{name}\n" for index, name in enumerate(names, 1))
    await bot.send_document(cq.message.chat.id, BufferedInputFile(content.encode("utf-8"), filename="图片序号.txt"))


@router.message(States.choosing, F.text)
async def pick_image(message: Message, state: FSMContext):
    data = await state.get_data()
    names = data.get("names", [])
    matches = image_zip_split.find_images(names, message.text or "")
    if not matches:
        await message.answer("没找到对应图片。请换个手机号或查看图片序号。", reply_markup=_keyboard())
        return
    if len(matches) > 1:
        options = "\n".join(f"{i} · {names[i - 1][:120]}" for i in matches[:8])
        extra = "\n其余匹配请看图片序号。" if len(matches) > 8 else ""
        await message.answer(f"找到了 {len(matches)} 张，请发送要切的图片序号。\n{options}{extra}",
                             parse_mode=None, reply_markup=_keyboard())
        return
    position = matches[0]
    token = token_hex(6)
    await state.update_data(position=position, selection=token)
    await message.answer(f"切点是第 {position:,} 张：{names[position - 1][:250]}\n请选择要哪一段。",
                         parse_mode=None, reply_markup=_keyboard(token, position, len(names) - position))


@router.callback_query(F.data.startswith("imgzip:send:"))
async def send_segments(cq: CallbackQuery, state: FSMContext, bot: Bot):
    if not await ensure_member(cq):
        return
    data = await state.get_data()
    _, _, token, segment = cq.data.split(":", 3)
    if await state.get_state() != States.choosing.state or data.get("selection") != token:
        await cq.answer("按钮已过期，或文件正在处理。", show_alert=True)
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
    sent = 0
    try:
        await cq.answer()
        await cq.message.answer("⏳ 正在按切点打包图片。")
        max_output = LOCAL_MAX_OUTPUT if data["local"] else image_zip_split.MAX_OUTPUT_BYTES
        await asyncio.to_thread(image_zip_split.write_segments, data["source"], [p[:3] for p in plans], data["expanded"], max_output)
        for path, start, stop, filename in plans:
            if not await _active(state, workdir, States.sending):
                return
            timeout = 900 if data["local"] else 180
            await asyncio.wait_for(bot.send_document(cq.message.chat.id, FSInputFile(path, filename=filename),
                                                     caption=f"第 {start + 1:,}–{stop:,} 张，共 {stop - start:,} 张。",
                                                     request_timeout=timeout), timeout + 30)
            sent += 1
        if await _active(state, workdir, States.sending):
            await state.update_data(selection=None)
            await cq.message.answer("✅ 图片拆包完成。继续发手机号或序号，可以在同一个 ZIP 里再切一次。",
                                    reply_markup=_keyboard())
    except Exception as exc:
        if await _active(state, workdir, States.sending):
            if not isinstance(exc, ValueError):
                logger.exception("Image archive splitting failed")
            detail = str(exc) if isinstance(exc, ValueError) else "打包或发送失败，请重试。"
            await cq.message.answer(f"⚠️ 已发送 {sent} 段。{detail}", parse_mode=None,
                                    reply_markup=_keyboard(token, position, total - position))
    finally:
        for path, *_ in plans:
            path.unlink(missing_ok=True)
        if await _active(state, workdir, States.sending):
            await state.set_state(States.choosing)
