"""Administrator database and phone library backups."""
import asyncio
import logging
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from threading import Event

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from states import AdminStates

router = Router()
logger = logging.getLogger(__name__)
_uploads = {}
_busy = False
PART = re.compile(r"^daqing-([a-f0-9]{12})-(\d{5})-of-(\d{5})\.dqpart$")
EXPORT_TIMEOUT = 2 * 60 * 60
PART_UPLOAD_TIMEOUT = 90
PART_UPLOAD_BUDGET = 300
PART_UPLOAD_ATTEMPTS = 3

async def _wait_with_progress(task, status, label):
    started = asyncio.get_running_loop().time()
    while not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=15)
        except asyncio.TimeoutError:
            elapsed = int(asyncio.get_running_loop().time() - started)
            if elapsed >= EXPORT_TIMEOUT:
                raise TimeoutError(f"导出超过 {EXPORT_TIMEOUT // 3600} 小时，已停止等待。请检查数据库和服务器负载后重试。")
            minutes, seconds = divmod(elapsed, 60)
            await status.edit_text(f"⏳ {label}仍在处理，已运行 {minutes} 分 {seconds} 秒。")
    return task.result()

def _admin(uid):
    from utils.roles import is_admin
    return bool(uid and is_admin(uid))

async def _send_parts(bot, chat_id, paths, caption):
    await bot.send_message(chat_id, caption)
    for p in paths:
        await bot.send_document(chat_id, FSInputFile(str(p)), request_timeout=600)

@router.callback_query(F.data == "admin:full_export")
@router.message(Command("导出全部数据"))
async def full_export(event):
    global _busy
    user = event.from_user
    if not _admin(user.id):
        if isinstance(event, CallbackQuery): await event.answer("没有权限", show_alert=True)
        return
    if _busy:
        if isinstance(event, CallbackQuery): await event.answer("已有备份任务运行中", show_alert=True)
        else: await event.answer("已有备份任务运行中")
        return
    _busy = True
    msg = event.message if isinstance(event, CallbackQuery) else event
    try:
        if isinstance(event, CallbackQuery): await event.answer()
        status = await msg.answer("⏳ 正在导出用户、余额、会员、账单、订单、设置等业务数据…撞库号码库不包含在此备份中。")
        from database import engine
        from services.full_backup import export_database, split_archive
        folder = Path(tempfile.mkdtemp(prefix="dq_backup_"))
        archive = folder / "database.dqbackup"
        task = asyncio.create_task(asyncio.to_thread(export_database, engine, archive))
        manifest = await _wait_with_progress(task, status, "正在流式导出全部数据")
        token = uuid.uuid4().hex[:12]
        parts = await asyncio.to_thread(lambda: list(split_archive(archive, folder, token)))
        await status.edit_text(f"✅ 业务数据备份完成，共 {sum(x['rows'] for x in manifest['tables'].values()):,} 条记录，分 {len(parts)} 段发送。")
        await _send_parts(msg.bot, user.id, parts, "💾 业务数据备份分卷，请保存全部文件后再导入。撞库号码库请用「导出撞库数据」单独备份。")
    except Exception as exc:
        await msg.answer(f"⚠️ 导出失败：{str(exc)[:300]}")
    finally:
        _busy = False
        if 'folder' in locals(): await asyncio.to_thread(shutil.rmtree, folder, True)

async def _edit_imdb_progress(status, text):
    try:
        await status.edit_text(text, parse_mode=None)
    except TelegramAPIError:
        # A failed status edit must not interrupt data delivery.
        logger.warning("Could not update phone export status", exc_info=True)
        return False
    return True


class _ExportInputFile(FSInputFile):
    def __init__(self, path, on_progress):
        super().__init__(str(path))
        self.on_progress = on_progress

    async def read(self, bot):
        read_bytes = 0
        self.on_progress(read_bytes)
        async for chunk in super().read(bot):
            read_bytes += len(chunk)
            self.on_progress(read_bytes)
            yield chunk


@router.callback_query(F.data == "admin:imdb_export")
@router.message(Command("导出撞库数据"))
async def imdb_export(event):
    user = event.from_user
    if not _admin(user.id):
        if isinstance(event, CallbackQuery):
            await event.answer("没有权限", show_alert=True)
        return
    msg = event.message if isinstance(event, CallbackQuery) else event
    if isinstance(event, CallbackQuery):
        await event.answer()

    from database import SessionLocal, PhoneProfile, count_phone_profiles
    import sqlalchemy as sa

    loop = asyncio.get_running_loop()
    started = loop.time()
    cancel = Event()
    progress = {"scanned": 0, "sent": (0, 0), "stage": "统计号码总数"}
    status = await msg.answer("⏳ 正在统计号码库总数，随后按苹果、安卓逐段发送。")
    total = None

    async def send_part(path, label, size):
        deadline = min(loop.time() + PART_UPLOAD_BUDGET, started + EXPORT_TIMEOUT)
        try:
            for attempt in range(1, PART_UPLOAD_ATTEMPTS + 1):
                timeout = min(PART_UPLOAD_TIMEOUT, deadline - loop.time())
                if cancel.is_set() or timeout <= 0:
                    raise TimeoutError(f"{label}超过上传时限")

                progress["stage"] = f"{label}（第 {attempt}/{PART_UPLOAD_ATTEMPTS} 轮）"
                progress["upload"] = (0, size)

                def report(read_bytes):
                    progress["upload"] = (read_bytes, size)

                try:
                    await asyncio.wait_for(
                        msg.bot.send_document(user.id, _ExportInputFile(path, report), request_timeout=PART_UPLOAD_TIMEOUT),
                        timeout=timeout,
                    )
                    return
                except TelegramRetryAfter as exc:
                    delay = exc.retry_after
                    reason = f"Telegram 限流，要求等待 {delay} 秒"
                except (TelegramNetworkError, TelegramServerError, TimeoutError):
                    delay = attempt * 3
                    reason = "上传连接异常或 Telegram 响应超时"

                progress["upload"] = None
                if attempt == PART_UPLOAD_ATTEMPTS or loop.time() + delay >= deadline:
                    raise RuntimeError(f"{label}失败。{reason}")
                progress["stage"] = f"{label}，{reason}，将在 {delay} 秒后重试"
                await asyncio.sleep(delay)
        finally:
            progress["upload"] = None

    def export_and_send():
        limit = 19 * 1024 * 1024
        with tempfile.TemporaryDirectory(prefix="dq_imdb_export_") as folder, SessionLocal() as session:
            if session.get_bind().dialect.name == "postgresql":
                session.execute(sa.text("SET LOCAL statement_timeout = '7200000ms'"))

            def deliver(kind, label, part, batch, batch_bytes):
                if cancel.is_set():
                    raise TimeoutError("导出已结束")
                path = Path(folder) / f"imdb-{label}-{part:04d}.txt"
                path.write_bytes(batch)
                label_text = f"发送{kind}第 {part} 段"
                future = asyncio.run_coroutine_threadsafe(send_part(path, label_text, batch_bytes), loop)
                try:
                    future.result(timeout=PART_UPLOAD_BUDGET + 10)
                except TimeoutError:
                    future.cancel()
                    raise TimeoutError(f"{label_text}超时") from None
                files, rows = progress["sent"]
                progress["sent"] = (files + 1, rows + batch.count(b"\n"))
                path.unlink()

            for kind, label in (("苹果", "apple"), ("安卓", "android")):
                if cancel.is_set():
                    raise TimeoutError("导出已结束")
                progress["stage"] = f"读取{kind}号码"
                query = sa.select(PhoneProfile.phone).where(PhoneProfile.kind == kind)
                result = session.execute(query.execution_options(yield_per=2000)).scalars()
                part = 1
                batch = bytearray()
                try:
                    for phone in result:
                        if cancel.is_set():
                            raise TimeoutError("导出已结束")
                        line = (phone + "\n").encode("utf-8")
                        if len(batch) + len(line) > limit:
                            deliver(kind, label, part, batch, len(batch))
                            part += 1
                            batch.clear()
                            progress["stage"] = f"读取{kind}号码"
                        batch.extend(line)
                        progress["scanned"] += 1
                finally:
                    result.close()
                if batch:
                    deliver(kind, label, part, batch, len(batch))

    def get_totals():
        with SessionLocal() as session:
            if session.get_bind().dialect.name == "postgresql":
                session.execute(sa.text("SET LOCAL statement_timeout = '7200000ms'"))
            return count_phone_profiles(session)["total"]

    async def wait_for_phase(worker):
        task = asyncio.create_task(asyncio.to_thread(worker))
        try:
            while True:
                remaining = EXPORT_TIMEOUT - (loop.time() - started)
                if remaining <= 0:
                    raise TimeoutError("导出超过 2 小时")
                done, _ = await asyncio.wait({task}, timeout=min(5, remaining))
                if done:
                    return task.result()

                scanned = progress["scanned"]
                files, rows = progress["sent"]
                minutes, seconds = divmod(int(loop.time() - started), 60)
                lines = ["📤 撞库号码库导出中", f"阶段：{progress['stage']}"]
                if upload := progress.get("upload"):
                    read_bytes, size = upload
                    if read_bytes < size:
                        lines.append(f"上传已读取：{read_bytes / 1024**2:.1f} / {size / 1024**2:.1f} MB")
                    else:
                        lines.append("文件已读完，等待 Telegram 确认收件")
                if total is not None and total > 0:
                    percent = min(99.9, scanned * 100 / total)
                    filled = int(percent // 10)
                    bar = "█" * filled + "░" * (10 - filled)
                    lines.extend((f"{bar} {percent:.1f}%", f"已扫描：{scanned:,} / {total:,} 条"))
                lines.extend((f"已发送：{files} 段、{rows:,} 条", f"用时：{minutes} 分 {seconds} 秒"))
                await _edit_imdb_progress(status, "\n".join(lines))
        finally:
            if not task.done():
                cancel.set()
                task.add_done_callback(_consume_export_result)

    try:
        total = await wait_for_phase(get_totals)
        await wait_for_phase(export_and_send)
    except Exception as exc:
        logger.exception("Phone library export failed")
        files, rows = progress["sent"]
        summary = f"⚠️ 撞库数据导出中断。已发送 {files} 段、{rows:,} 条。\n{str(exc)[:240]}"
    else:
        files, rows = progress["sent"]
        summary = f"✅ 撞库数据导出完成 100%\n已发送 {files} 段、{rows:,} 条。每段最多 19 MB。"
    if not await _edit_imdb_progress(status, summary):
        await msg.answer(summary, parse_mode=None)


def _consume_export_result(task):
    if not task.cancelled():
        task.exception()


@router.callback_query(F.data == "admin:imdb_apple_delete")
@router.message(Command("删除苹果号码"))
async def apple_delete_start(event, state: FSMContext):
    from utils.helpers import cleanup_state, get_workdir
    from utils.keyboards import cancel_kb

    callback = isinstance(event, CallbackQuery)
    if not _admin(event.from_user.id):
        if callback:
            await event.answer("没有权限。", show_alert=True)
        return
    if await state.get_state() == AdminStates.imdb_apple_delete_running.state:
        if callback:
            await event.answer("正在删除，请稍等。", show_alert=True)
        else:
            await event.answer("正在删除，请稍等。")
        return
    await cleanup_state(state)
    await state.set_data({"workdir": get_workdir(event.from_user.id)})
    await state.set_state(AdminStates.imdb_apple_delete_upload)
    if callback:
        await event.answer()
    message = event.message if callback else event
    await message.answer("请上传一份 TXT 名单，一行一个号码。确认后只删除号码库中标为苹果的匹配记录。",
                         reply_markup=cancel_kb())


def _apple_delete_keyboard(token):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="确认删除苹果号码", callback_data=f"admin:imdb_apple_apply:{token}")],
        [InlineKeyboardButton(text="取消", callback_data="cancel")],
    ])


@router.message(AdminStates.imdb_apple_delete_upload, F.document)
async def apple_delete_receive(message: Message, state: FSMContext):
    from config import settings
    from services.file_ops import sanitize_filename

    if not _admin(message.from_user.id) or await state.get_state() != AdminStates.imdb_apple_delete_upload.state:
        return
    document = message.document
    if document.file_size and document.file_size > settings.MAX_FILE_SIZE:
        await message.answer(f"文件过大，单份最多 {settings.MAX_FILE_SIZE // 1024**2} MB。")
        return
    name = sanitize_filename(document.file_name or "号码.txt")
    if not name.lower().endswith((".txt", ".text", ".log")):
        await message.answer("请上传一行一个号码的 TXT 文本。")
        return
    data = await state.get_data()
    workdir = data.get("workdir")
    if not workdir:
        await message.answer("请重新选择「删除苹果号码」。")
        return
    path = Path(workdir) / "apple-delete.txt"
    await state.set_state(AdminStates.imdb_apple_delete_download)
    try:
        await message.bot.download(document, destination=path, timeout=120)
        if not 0 < path.stat().st_size <= settings.MAX_FILE_SIZE:
            raise ValueError("文件为空或超过上传大小限制")
    except Exception:
        path.unlink(missing_ok=True)
        if (await state.get_data()).get("workdir") == workdir:
            await state.set_state(AdminStates.imdb_apple_delete_upload)
            await message.answer("⚠️ 文件未收齐、为空或过大，请重发一份 TXT 名单。")
        return
    if (await state.get_data()).get("workdir") != workdir:
        return
    token = uuid.uuid4().hex[:12]
    await state.update_data(apple_delete_token=token)
    await state.set_state(AdminStates.imdb_apple_delete_confirm)
    await message.answer(f"已收到 {name}。确认后会删除匹配的苹果记录，安卓记录会保留。",
                         parse_mode=None, reply_markup=_apple_delete_keyboard(token))


@router.callback_query(F.data.startswith("admin:imdb_apple_apply:"))
async def apple_delete_apply(cq: CallbackQuery, state: FSMContext):
    from handlers.wash import _import_lock, _invalidate_profile_total
    from services import im_prewash
    from services.phone_restore import delete_apple_phones_from_file
    from utils.helpers import cleanup_state

    data = await state.get_data()
    token = cq.data.rsplit(":", 1)[-1]
    if (not _admin(cq.from_user.id) or await state.get_state() != AdminStates.imdb_apple_delete_confirm.state
            or token != data.get("apple_delete_token")):
        await cq.answer("这条确认已失效或没有权限。", show_alert=True)
        return
    await state.set_state(AdminStates.imdb_apple_delete_running)
    await cq.answer("正在处理名单")
    try:
        async with _import_lock():
            if (await state.get_data()).get("apple_delete_token") != token:
                return
            submitted, removed = await asyncio.to_thread(delete_apple_phones_from_file, Path(data["workdir"]) / "apple-delete.txt")
    except UnicodeError:
        await cq.message.answer("⚠️ 文件编码不正确，本次没有删除。请保存为 UTF-8 后重新上传。")
    except ValueError as exc:
        await cq.message.answer(f"⚠️ {exc}", parse_mode=None)
    except Exception:
        logger.exception("Apple number deletion failed")
        await cq.message.answer("⚠️ 删除失败，本次数据库事务已回滚。")
    else:
        if removed:
            im_prewash.invalidate_library_cache()
            _invalidate_profile_total()
        await cq.message.answer(f"✅ 已处理 {submitted:,} 行，实际删除 {removed:,} 条苹果号码。")
    finally:
        if (await state.get_data()).get("apple_delete_token") == token:
            await cleanup_state(state)


@router.callback_query(F.data == "admin:full_import")
@router.message(Command("导入全部数据"))
async def full_import_start(event, state: FSMContext):
    if not _admin(event.from_user.id):
        if isinstance(event, CallbackQuery): await event.answer("没有权限", show_alert=True)
        return
    if isinstance(event, CallbackQuery): await event.answer()
    await state.set_state(AdminStates.full_import)
    await state.update_data(full_backup_parts=[])
    msg = event.message if isinstance(event, CallbackQuery) else event
    await msg.answer("📥 请上传完整数据备份的全部 .dqpart 分卷，可一次多选或逐个发送。全部发完后发送 /完成备份。导入会覆盖用户、余额、会员、账单、订单、设置等业务数据；撞库号码库会保留现状。")

@router.message(AdminStates.full_import, Command("完成备份"))
async def full_import_done(message: Message, state: FSMContext):
    if not _admin(message.from_user.id) or await state.get_state() != "AdminStates:full_import": return
    data = await state.get_data(); names = data.get("full_backup_parts", [])
    groups = {}
    for name in names:
        m = PART.match(Path(name).name)
        if m: groups.setdefault(m.group(1), []).append((int(m.group(2)), int(m.group(3)), name))
    valid = [
        (key, parts) for key, parts in groups.items()
        if all(total == len(parts) for _, total, _ in parts)
        and sorted(index for index, _, _ in parts) == list(range(1, len(parts) + 1))
    ]
    if len(groups) != 1 or len(valid) != 1:
        await message.answer("⚠️ 分卷不完整或混有多份备份，请补齐后再发 /完成备份。"); return
    token, parts = valid[0]; folder = Path(tempfile.mkdtemp(prefix="dq_restore_")); archive=folder/'database.dqbackup'
    try:
        with archive.open('wb') as out:
            for _,_,p in sorted(parts):
                with open(p,'rb') as f: shutil.copyfileobj(f,out,1024*1024)
        from database import engine
        from services.full_backup import inspect_backup, export_database, restore_database
        manifest=await asyncio.to_thread(inspect_backup,engine,archive)
        await message.answer(f"✅ 备份校验通过：{sum(v['rows'] for v in manifest['tables'].values()):,} 条记录。正在恢复前备份当前数据库…")
        safety=folder/'before_restore.dqbackup'
        await asyncio.to_thread(export_database,engine,safety)
        safety_parts=await asyncio.to_thread(lambda:list(__import__('services.full_backup',fromlist=['split_archive']).split_archive(safety,folder,uuid.uuid4().hex[:12])))
        await _send_parts(message.bot,message.from_user.id,safety_parts,"🛟 这是覆盖恢复前自动生成的当前数据库备份，请保存好这些分卷。")
        status=await message.answer("⚠️ 即将覆盖全部机器人业务数据，撞库号码库将保留。恢复期间数据库表会暂时锁定。",reply_markup=__import__('aiogram').types.InlineKeyboardMarkup(inline_keyboard=[[__import__('aiogram').types.InlineKeyboardButton(text='确认覆盖恢复',callback_data='admin:full_restore:'+token)],[__import__('aiogram').types.InlineKeyboardButton(text='取消',callback_data='admin:full_restore_cancel')]]))
        _uploads[token]={'archive':str(archive),'safety':str(safety),'owner':message.from_user.id,'folder':str(folder),'message':status.message_id}
    except Exception as exc:
        await message.answer(f"⚠️ 备份校验失败，当前数据库未修改：{str(exc)[:300]}")
        await asyncio.to_thread(shutil.rmtree,folder,True)

@router.message(AdminStates.full_import, F.document)
async def collect_backup_part(message: Message, state: FSMContext):
    if not _admin(message.from_user.id):
        return
    name = Path(message.document.file_name or '').name
    if not PART.fullmatch(name):
        await message.answer("⚠️ 文件名不是可识别的 .dqpart 备份分卷。")
        return
    folder = Path(tempfile.mkdtemp(prefix='dq_upload_'))
    path = folder / name
    try:
        await message.bot.download(message.document, destination=path, timeout=120)
    except Exception:
        logger.exception("Could not download backup part %s", name)
        await asyncio.to_thread(shutil.rmtree, folder, True)
        await message.answer(f"⚠️ 分卷 {name} 下载失败，请重新发送这一份。")
        return
    data = await state.get_data()
    parts = data.get('full_backup_parts', [])
    if await state.get_state() != AdminStates.full_import.state or any(Path(part).name == name for part in parts):
        await asyncio.to_thread(shutil.rmtree, folder, True)
        await message.answer(f"分卷 {name} 已接收或上传会话已结束。")
        return
    await state.update_data(full_backup_parts=[*parts, str(path)])
    await message.answer(f"✅ 已收下分卷 {len(parts) + 1}：{name}")

@router.callback_query(F.data.startswith("admin:full_restore:"))
async def full_restore(cq: CallbackQuery):
    token=cq.data.rsplit(':',1)[-1]; item=_uploads.get(token)
    if not item or cq.from_user.id != item['owner'] or not _admin(cq.from_user.id): await cq.answer('无效或已过期',show_alert=True); return
    await cq.answer('正在恢复')
    await cq.message.edit_text('⏳ 正在完整覆盖恢复数据库，请勿重启机器人…')
    try:
        from database import engine
        from services.full_backup import restore_database
        manifest=await asyncio.to_thread(restore_database,engine,item['archive'])
        await cq.message.edit_text(f"✅ 全部数据恢复完成，共 {sum(v['rows'] for v in manifest['tables'].values()):,} 条记录。恢复前备份已保存在服务器临时目录，建议立即下载保存。")
    except Exception as exc:
        await cq.message.edit_text(f"⚠️ 恢复失败，数据库事务已回滚：{str(exc)[:300]}。恢复前备份：{Path(item['safety']).name}")
    finally:
        _uploads.pop(token,None)

@router.callback_query(F.data == 'admin:full_restore_cancel')
async def full_restore_cancel(cq: CallbackQuery):
    await cq.answer('已取消'); await cq.message.edit_text('已取消，数据库未修改。')


