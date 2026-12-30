"""Administrator database and phone library backups."""
import asyncio
import logging
import re
import shutil
import tempfile
import uuid
from pathlib import Path

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, Message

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
        status = await msg.answer("⏳ 正在导出用户、余额、会员、账单、订单、设置等业务数据…")
        from database import engine
        from services.full_backup import export_database, split_archive
        folder = Path(tempfile.mkdtemp(prefix="dq_backup_"))
        archive = folder / "database.dqbackup"
        task = asyncio.create_task(asyncio.to_thread(export_database, engine, archive))
        manifest = await _wait_with_progress(task, status, "正在流式导出全部数据")
        token = uuid.uuid4().hex[:12]
        parts = await asyncio.to_thread(lambda: list(split_archive(archive, folder, token)))
        await status.edit_text(f"✅ 业务数据备份完成，共 {sum(x['rows'] for x in manifest['tables'].values()):,} 条记录，分 {len(parts)} 段发送。")
        await _send_parts(msg.bot, user.id, parts, "💾 业务数据备份分卷，请保存全部文件后再导入。")
    except Exception as exc:
        await msg.answer(f"⚠️ 导出失败：{str(exc)[:300]}")
    finally:
        _busy = False
        if 'folder' in locals(): await asyncio.to_thread(shutil.rmtree, folder, True)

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
    await msg.answer("📥 请上传完整数据备份的全部 .dqpart 分卷，可一次多选或逐个发送。全部发完后发送 /完成备份。导入会覆盖用户、余额、会员、账单、订单、设置等业务数据。")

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
        from services.full_backup import inspect_backup, export_database
        manifest=await asyncio.to_thread(inspect_backup,engine,archive)
        await message.answer(f"✅ 备份校验通过：{sum(v['rows'] for v in manifest['tables'].values()):,} 条记录。正在恢复前备份当前数据库…")
        safety=folder/'before_restore.dqbackup'
        await asyncio.to_thread(export_database,engine,safety)
        safety_parts=await asyncio.to_thread(lambda:list(__import__('services.full_backup',fromlist=['split_archive']).split_archive(safety,folder,uuid.uuid4().hex[:12])))
        await _send_parts(message.bot,message.from_user.id,safety_parts,"🛟 这是覆盖恢复前自动生成的当前数据库备份，请保存好这些分卷。")
        status=await message.answer("⚠️ 即将覆盖全部机器人业务数据。恢复期间数据库表会暂时锁定。",reply_markup=__import__('aiogram').types.InlineKeyboardMarkup(inline_keyboard=[[__import__('aiogram').types.InlineKeyboardButton(text='确认覆盖恢复',callback_data='admin:full_restore:'+token)],[__import__('aiogram').types.InlineKeyboardButton(text='取消',callback_data='admin:full_restore_cancel')]]))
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


