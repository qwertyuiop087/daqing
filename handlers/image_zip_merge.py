"""Telegram ZIP merge using the shared image-tool entitlement."""
import asyncio
import logging
import zipfile
from contextlib import suppress
from pathlib import Path
from secrets import token_hex
from threading import Event

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import settings
from handlers.image_zip_split import (
    BUSY, LOCAL_MAX_EXPANDED, LOCAL_MAX_UPLOAD, MB, _buy_keyboard, _can_use, _category_keyboard, _stage_shared_file,
)
from services import image_zip_billing as billing, image_zip_split, zip_merge
from services.file_ops import sanitize_filename
from states import ImageZipMergeStates as States
from utils import telegram_retry
from utils.helpers import cleanup_state, get_workdir, release_image_cache

router = Router(name="image_zip_merge")
router.message.filter(F.chat.type == "private")
logger = logging.getLogger(__name__)
MAX_ARCHIVES = 20
LOCAL_MERGE_OUTPUT = 1900 * MB
MERGE_SLOTS = asyncio.Semaphore(2)


def _limits(local):
    if local:
        return LOCAL_MAX_UPLOAD, LOCAL_MAX_UPLOAD, LOCAL_MAX_EXPANDED, LOCAL_MERGE_OUTPUT
    return settings.MAX_ZIP_SIZE, settings.MAX_ZIP_BATCH_TOTAL_SIZE, settings.MAX_ZIP_BATCH_TOTAL_SIZE, image_zip_split.MAX_OUTPUT_BYTES


def _buttons(token, naming=False):
    actions = [("用默认文件名", "default"), ("继续上传", "more")] if naming else [
        ("开始合并", "start"), ("移除最后一份", "remove"),
    ]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"zipmerge:{token}:{action}") for label, action in actions],
        [InlineKeyboardButton(text="取消", callback_data="cancel")],
    ])


def _output_name(raw):
    raw = raw.strip()
    if raw.casefold().endswith(".zip"):
        raw = raw[:-4].strip()
    if (not raw or len(raw) > 80 or len(raw.encode("utf-8")) > 240 or raw.startswith(".") or raw.endswith(".")
            or sanitize_filename(raw) != raw or zip_merge.WINDOWS_RESERVED.match(raw)):
        raise ValueError("请输入 1–80 字的文件名，例如 合并结果.zip。")
    return raw + ".zip"


def _progress_label(files):
    count = len(files)
    return f"已收 {count}/{MAX_ARCHIVES} 份 ZIP。" + ("发完后点「开始合并」。" if count >= 2 else "至少需要 2 份。")


async def _active(state, workdir, stage):
    return await state.get_state() == stage.state and (await state.get_data()).get("workdir") == workdir


@router.callback_query(F.data == "imgzip:merge:new")
async def start_zip_merge(cq: CallbackQuery, state: FSMContext):
    if not cq.message or cq.message.chat.type != "private" or cq.message.chat.id != cq.from_user.id:
        await cq.answer("请在机器人私聊中合并 ZIP。", show_alert=True)
        return
    usable = await _can_use(cq.from_user.id)
    if await state.get_state() in BUSY:
        await cq.answer("当前图片任务正在处理。", show_alert=True)
        return
    if not usable:
        await cq.answer("图片会员未生效且无剩余次数。", show_alert=True)
        await cq.message.answer("请先开通 VIP 月卡。", reply_markup=_buy_keyboard())
        return
    await cleanup_state(state)
    token = token_hex(8)
    local = bool(settings.TELEGRAM_LOCAL_API_URL)
    await state.set_data({"workdir": get_workdir(cq.from_user.id), "merge_token": token, "zip_sources": [], "local": local})
    await state.set_state(States.collecting)
    await cq.answer()
    upload, total, _, output = _limits(local)
    await cq.message.answer(
        f"请上传 2–{MAX_ARCHIVES} 份 ZIP，可以一次多选。单份最多 {upload // MB:,} MB，合计最多 {total // MB:,} MB。\n"
        f"按发送顺序合并为一份，输出上限 {output // MB:,} MB。合并前可自定义文件名。",
        reply_markup=_buttons(token),
    )


@router.message(States.collecting, F.document)
async def receive_merge_file(message: Message, state: FSMContext):
    data = await state.get_data()
    if await state.get_state() != States.collecting.state or not data.get("workdir"):
        return
    document = message.document
    name = document.file_name or ""
    if not name.lower().endswith(".zip"):
        await message.answer("请上传 .zip 文件。")
        return
    files = data["zip_sources"]
    if any(item["message"] == message.message_id for item in files):
        return
    upload, total, _, _ = _limits(data["local"])
    size = document.file_size or 0
    if size > upload or sum(item["size"] for item in files) + size > total:
        await message.answer("这份 ZIP 超过单文件或本批上传大小上限，未加入。")
        return
    if len(files) >= MAX_ARCHIVES:
        await message.answer(f"本批最多接收 {MAX_ARCHIVES} 份 ZIP。", reply_markup=_buttons(data["merge_token"]))
        return
    files = sorted([*files, {"message": message.message_id, "id": document.file_id, "size": size,
                            "name": sanitize_filename(name)}], key=lambda item: item["message"])
    await state.update_data(zip_sources=files)
    if message.media_group_id:
        await asyncio.sleep(.4)
        if not await _active(state, data["workdir"], States.collecting):
            return
        files = (await state.get_data())["zip_sources"]
        if not files or files[-1]["message"] != message.message_id:
            return
    await message.answer(_progress_label(files), reply_markup=_buttons(data["merge_token"]))


@router.callback_query(F.data.regexp(r"^zipmerge:[a-f0-9]{16}:(start|remove|default|more)$"))
async def merge_menu(cq: CallbackQuery, state: FSMContext, bot: Bot):
    if not cq.message or cq.message.chat.type != "private" or cq.message.chat.id != cq.from_user.id:
        await cq.answer("请在机器人私聊中操作。", show_alert=True)
        return
    _, token, action = cq.data.split(":")
    data = await state.get_data()
    current = await state.get_state()
    expected = States.collecting if action in {"start", "remove"} else States.naming
    if token != data.get("merge_token") or current != expected.state:
        await cq.answer("这个按钮已过期或任务正在合并。", show_alert=True)
        return
    files = data["zip_sources"]
    if action == "start":
        if len(files) < 2:
            await cq.answer("至少上传 2 份 ZIP。", show_alert=True)
            return
        await state.set_state(States.naming)
        await cq.answer()
        await cq.message.answer("发送自定义文件名，例如「今日图片.zip」，或点击「用默认文件名」。",
                                reply_markup=_buttons(token, naming=True))
    elif action in {"remove", "more"}:
        if action == "remove":
            files = files[:-1]
            await state.update_data(zip_sources=files)
        await state.set_state(States.collecting)
        await cq.answer()
        await cq.message.answer(_progress_label(files), reply_markup=_buttons(token))
    else:
        await cq.answer()
        stem = Path(files[0]["name"]).stem[:70].encode("utf-8")[:214].decode("utf-8", errors="ignore")
        name = f"{stem}-合并.zip" if stem and not stem.startswith(".") else "合并结果.zip"
        await _run_merge(cq.message, cq.from_user.id, state, bot, data, name)


@router.message(States.naming, F.text, ~F.text.startswith("/"))
async def merge_custom_name(message: Message, state: FSMContext, bot: Bot):
    try:
        name = _output_name(message.text)
    except ValueError as exc:
        await message.answer(str(exc), parse_mode=None)
        return
    await _run_merge(message, message.from_user.id, state, bot, await state.get_data(), name)


@router.message(States.naming, F.document)
async def merge_naming_file(message: Message, state: FSMContext):
    data = await state.get_data()
    if token := data.get("merge_token"):
        await message.answer("要添加 ZIP，请先点「继续上传」。", reply_markup=_buttons(token, naming=True))


async def _download_source(bot, file_id, path, local):
    if local:
        file = await asyncio.wait_for(bot.get_file(file_id, request_timeout=1800), 1830)
        cached = Path(file.file_path or "")
        if not cached.is_absolute() or not cached.is_file():
            raise ValueError("机器人无法读取本地 Bot API 的 ZIP 文件，请检查共享目录。")
        if cached.stat().st_size > LOCAL_MAX_UPLOAD:
            raise ValueError("上传的 ZIP 超过单文件大小上限。")
        await asyncio.to_thread(_stage_shared_file, cached, path)
    else:
        await bot.download(file_id, destination=path, timeout=180)


async def _merge_one(merger, path, stopped, workdir):
    worker = asyncio.create_task(asyncio.to_thread(merger.append, path, lambda: stopped.is_set() or not workdir.is_dir()))
    try:
        await asyncio.shield(worker)
    except asyncio.CancelledError:
        stopped.set()
        await asyncio.gather(worker, return_exceptions=True)
        raise


async def _status(message, text):
    if isinstance(message, Message):
        with suppress(TelegramAPIError):
            await message.edit_text(text, parse_mode=None)


async def _send_result(bot, user_id, output, name, summary, local):
    timeout = 1800 if local else 180
    for attempt in range(8):
        try:
            await asyncio.wait_for(bot.send_document(user_id, FSInputFile(output, filename=name), caption=summary,
                                                     request_timeout=timeout), timeout + 30)
            return
        except (TelegramRetryAfter, TelegramBadRequest) as exc:
            retry_after = telegram_retry.retry_after_seconds(exc)
            if retry_after is None or attempt == 7:
                raise
            await asyncio.sleep(retry_after + 1)


async def _run_merge(message, user_id, state, bot, data, name):
    workdir = data.get("workdir")
    if not workdir or not await _active(state, workdir, States.naming):
        return
    await state.set_state(States.running)
    root = Path(workdir)
    source, output = root / "source.zip", root / "combined.zip"
    stopped = Event()
    reservation = None
    delivered = uncertain = False
    try:
        local = data["local"]
        upload, total, expanded, output_limit = _limits(local)
        files = data["zip_sources"]
        status = await message.answer(f"⏳ ZIP 合并已开始，共 {len(files)} 份。")
        async with MERGE_SLOTS:
            if not await _active(state, workdir, States.running):
                return
            reservation = await asyncio.to_thread(billing.reserve_processing, user_id, "zip_merge")
            billing.track_active_use(reservation)
            downloaded = 0
            with zip_merge.BoundedOutput(output, output_limit) as destination, zipfile.ZipFile(
                destination, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1,
            ) as archive:
                merger = zip_merge.ZipMerger(archive, expanded)
                for index, item in enumerate(files, 1):
                    if not await _active(state, workdir, States.running):
                        return
                    await _status(status, f"正在合并第 {index}/{len(files)} 份 ZIP · 已加入 {merger.files:,} 个文件。")
                    try:
                        await _download_source(bot, item["id"], source, local)
                        size = source.stat().st_size
                        downloaded += size
                        if size > upload or downloaded > total:
                            raise ValueError("实际下载大小超过本批上传上限。")
                        await _merge_one(merger, source, stopped, root)
                    except (ValueError, zipfile.BadZipFile, NotImplementedError) as exc:
                        detail = str(exc) if isinstance(exc, ValueError) else "ZIP 损坏或压缩方式不受支持。"
                        raise ValueError(f"第 {index} 份 ZIP：{detail}") from exc
                    finally:
                        release_image_cache(workdir, source.name)
                        source.unlink(missing_ok=True)
            if not merger.files:
                raise ValueError("这些 ZIP 中没有可合并的文件。")
        if not await _active(state, workdir, States.running):
            return
        await _status(status, f"已合并 {merger.files:,} 个文件，正在发送。")
        if not await _active(state, workdir, States.running):
            return
        summary = f"已合并 {len(files)} 份 ZIP · 共 {merger.files:,} 个文件。"
        if merger.renamed:
            summary += f" 已为 {merger.renamed:,} 个重名条目调整名称。"
        try:
            await _send_result(bot, user_id, output, name, summary, local)
        except (TimeoutError, TelegramNetworkError):
            uncertain = True
            raise ValueError("发送结果未确认，请先查看聊天记录。") from None
        delivered = True
    except Exception as exc:
        if await _active(state, workdir, States.running):
            if not isinstance(exc, ValueError):
                logger.exception("ZIP merge failed")
            await message.answer(f"⚠️ {str(exc) if isinstance(exc, ValueError) else '合并或发送失败，请重试。'}", parse_mode=None)
    finally:
        stopped.set()
        with suppress(OSError):
            output.unlink(missing_ok=True)
        settled = True
        try:
            if reservation is not None:
                settled = await asyncio.to_thread(billing.settle_use, reservation, delivered)
            elif delivered:
                await asyncio.to_thread(billing.record_unlimited_use, user_id, "zip_merge")
        except Exception:
            settled = False
            logger.exception("ZIP merge usage settlement failed")
        finally:
            billing.release_active_use(reservation)
        if await _active(state, workdir, States.running):
            if delivered or uncertain:
                await cleanup_state(state)
            else:
                await state.set_state(States.naming)
            if delivered:
                detail = ("图片会员权益，本次不扣次数。" if reservation is None else
                          "已扣 1 次。" if settled else "次数结算暂不可确认。")
                await message.answer(f"✅ ZIP 合并完成。{detail}", reply_markup=_category_keyboard())
            elif reservation is not None:
                await message.answer("本次未确认送达，已退回 1 次。" if settled else "退回暂未确认。",
                                     reply_markup=None if uncertain else _buttons(data["merge_token"], naming=True))
