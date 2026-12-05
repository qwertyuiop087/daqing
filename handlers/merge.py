"""合并多个 TXT 文件。"""
import os

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from config import settings
from services.file_ops import decode_bytes, merge_texts, read_file, sanitize_filename
from states import MergeStates
from utils.helpers import cleanup_state, ensure_member, get_workdir, user_lock
from utils.drops import maybe_drop
from utils.keyboards import cancel_kb, finish_upload_kb, menu_kb, merge_skip_filename_kb

router = Router(name="merge")


@router.callback_query(F.data == "menu:merge")
async def menu_merge(cq: CallbackQuery, state: FSMContext):
    if not await ensure_member(cq):
        return
    await state.update_data(workdir=get_workdir(cq.from_user.id), files=[], total_lines=0)
    await state.set_state(MergeStates.waiting_files)
    await cq.answer()
    await cq.message.edit_text(
        f"📚 <b>合并文本</b>\n\n"
        f"请发送要合并的 TXT 文件（可多选，最多 {settings.MAX_UPLOAD_FILES} 个），\n"
        f"上传完成后点击「✅ 完成上传」。\n\n"
        f"每发一个文件会自动显示行数；上传完可自定义导出文件名。\n\n"
        f"💬 <b>不想发文件？</b>点下面的「✍️ 用消息合并」，\n"
        f"一条条把内容发过来，攒完自动合成一个 txt。",
        reply_markup=finish_upload_kb("merge", MERGE_MSG_BUTTON),
    )


# ---------------- 用消息合并（不用上传文件） ----------------

MERGE_MSG_BUTTON = [("✍️ 用消息合并", "merge:msgs")]
MERGE_MSG_MAX = 2000          # 最多收多少条消息
MERGE_MSG_BYTES = 8 * 1024 * 1024   # 文本总量上限（字符数）


def _merge_msg_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✅ 合并成 txt", callback_data="merge:msgs:done")
    b.button(text="🗑 清空重发", callback_data="merge:msgs:reset")
    b.button(text="❌ 取消", callback_data="cancel")
    b.adjust(2, 1)
    return b.as_markup()


@router.callback_query(F.data == "merge:msgs")
async def merge_msgs_start(cq: CallbackQuery, state: FSMContext):
    """进入「用消息合并」：一条条发文字，最后合成一个 txt。

    重复进来**不清空**：之前收的内容保留着继续加（以前会静默清零，
    用户看到「已收 10 条」下一句变「已收 5 条」，以为丢数据）。
    """
    if not await ensure_member(cq):
        return
    data = await state.get_data()
    messages: list[str] = list(data.get("messages") or [])
    chars = int(data.get("msg_chars") or 0)
    # 从「上传文件」切过来时把 files 清掉，避免两种来源混在一起
    await state.update_data(
        workdir=data.get("workdir") or get_workdir(cq.from_user.id),
        messages=messages,
        msg_chars=chars,
        files=[],
    )
    await state.set_state(MergeStates.waiting_messages)
    await cq.answer()
    if messages:
        head = f"已经收着 <b>{len(messages)}</b> 条（{sum(m.count(chr(10)) + 1 for m in messages)} 行），继续发就行。"
    else:
        head = "把你想要的内容<b>一条一条发过来</b>（每条消息会单独占一行）："
    text = (
        f"✍️ <b>用消息合并</b>\n\n{head}\n\n"
        "• 发多少条都行，最多 2000 条\n"
        "• 发完后点下面的「✅ 合并成 txt」\n"
        "• 发错了可以点「🗑 清空重发」\n\n"
        "进度会在这条消息上实时更新，不会刷屏 👀"
    )
    try:
        await cq.message.edit_text(text, reply_markup=_merge_msg_kb())
        await state.update_data(msg_ui=cq.message.message_id)
    except Exception:
        sent = await cq.message.answer(text, reply_markup=_merge_msg_kb())
        try:
            await state.update_data(msg_ui=sent.message_id)
        except Exception:
            pass


@router.message(MergeStates.waiting_messages, F.text)
async def merge_msgs_collect(message: Message, state: FSMContext, bot: Bot):
    """收集每条文本消息（空行也保留，方便排版）。"""
    text = message.text or ""
    async with user_lock(message.from_user.id):
        data = await state.get_data()
        messages: list[str] = list(data.get("messages") or [])
        chars = int(data.get("msg_chars") or 0)

        if len(messages) >= MERGE_MSG_MAX:
            await message.answer(
                f"⚠️ 已经收满 {MERGE_MSG_MAX} 条了，先点「✅ 合并成 txt」导出吧。",
                reply_markup=_merge_msg_kb(),
            )
            return
        if chars + len(text) > MERGE_MSG_BYTES:
            await message.answer(
                "⚠️ 内容太多了（超过 8MB 文本），先导出一次再继续。",
                reply_markup=_merge_msg_kb(),
            )
            return

        messages.append(text)
        chars += len(text)
        await state.update_data(messages=messages, msg_chars=chars)
        count = len(messages)
        lines = sum(m.count("\n") + 1 for m in messages)
        ui_id = data.get("msg_ui")

    # 进度就地更新，不再每 5 条发一条新消息（以前会把聊天刷满）
    progress = (
        f"✍️ <b>用消息合并</b>\n\n"
        f"📥 已收 <b>{count}</b> 条（共 {lines} 行）\n"
        f"继续发，或点「✅ 合并成 txt」导出。"
    )
    if count % 5 == 0 or count == 1:
        edited = False
        if ui_id:
            try:
                await bot.edit_message_text(
                    chat_id=message.chat.id,
                    message_id=int(ui_id),
                    text=progress,
                    reply_markup=_merge_msg_kb(),
                )
                edited = True
            except Exception:
                edited = False
        if not edited:
            sent = await message.answer(progress, reply_markup=_merge_msg_kb())
            try:
                await state.update_data(msg_ui=sent.message_id)
            except Exception:
                pass


@router.callback_query(F.data == "merge:msgs:reset")
async def merge_msgs_reset(cq: CallbackQuery, state: FSMContext):
    await state.update_data(messages=[], msg_chars=0)
    await cq.answer("已清空，重新发吧")
    try:
        await cq.message.edit_text(
            "🗑 已清空，重新开始发内容吧。", reply_markup=_merge_msg_kb()
        )
        await state.update_data(msg_ui=cq.message.message_id)
    except Exception:
        pass


@router.callback_query(F.data == "merge:msgs:done")
async def merge_msgs_done(cq: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    messages: list[str] = list(data.get("messages") or [])
    if not messages:
        await cq.answer("还没收到内容，先发几条消息吧。", show_alert=True)
        return
    await cq.answer()
    await _ask_merge_filename(cq.message, state)


@router.message(MergeStates.waiting_messages, F.document)
async def merge_msgs_reject_file(message: Message):
    await message.answer(
        "这里只收文字消息。要合并文件的话，先点「❌ 取消」再重新进合并文本。",
        reply_markup=_merge_msg_kb(),
    )


@router.message(MergeStates.waiting_files, F.document)
async def merge_got_file(message: Message, state: FSMContext, bot: Bot):
    doc = message.document
    if not (doc.file_name or "").lower().endswith((".txt", ".text")):
        await message.answer("⚠️ 只接受 TXT 文件。")
        return
    if doc.file_size and doc.file_size > settings.MAX_FILE_SIZE:
        await message.answer(f"⚠️ 单个文件过大，最大支持 {settings.MAX_FILE_SIZE // 1024 // 1024}MB。")
        return

    data = await state.get_data()
    files: list[tuple[str, str]] = data.get("files", [])
    if len(files) >= settings.MAX_UPLOAD_FILES:
        await message.answer(f"⚠️ 最多上传 {settings.MAX_UPLOAD_FILES} 个文件，请先点击「✅ 完成上传」。")
        return

    name = sanitize_filename(doc.file_name or "file.txt")
    # 用唯一路径存储（加序号前缀），避免同名文件互相覆盖导致内容重复/丢失
    path = os.path.join(data["workdir"], f"merge_{len(files) + 1}_{name}")
    file = await bot.get_file(doc.file_id)
    await bot.download_file(file.file_path, destination=path)

    # 读取当前文件并统计行数
    content = decode_bytes(read_file(path))
    lines = len(content.splitlines())

    # 行数增量累加：以前每收一个文件就把之前所有文件重读一遍，
    # 100 个 20MB 文件会白读 100GB；同时加用户锁，多选同时到达不会互相覆盖。
    async with user_lock(message.from_user.id):
        data = await state.get_data()
        files = list(data.get("files") or [])
        total_lines = int(data.get("total_lines") or 0) + lines
        files.append((name, path))
        await state.update_data(files=files, total_lines=total_lines)

    await message.answer(
        f"✅ 已接收第 <b>{len(files)}</b> 个文件：<code>{name}</code>\n"
        f"　本文件：<b>{lines}</b> 行\n"
        f"　累计：{len(files)} 个文件 / <b>{total_lines}</b> 行\n\n"
        f"可继续发送，发完点下方「✅ 完成上传」，\n"
        f"或直接发文字「完成」开始合并。",
        reply_markup=finish_upload_kb("merge"),
    )


@router.callback_query(MergeStates.waiting_files, F.data == "merge:done")
async def merge_done(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    await _ask_merge_filename(cq.message, state)


@router.message(MergeStates.waiting_files, F.text)
async def merge_text_done(message: Message, state: FSMContext):
    """用户直接发文字「完成」也能触发合并。"""
    text = (message.text or "").strip()
    if text in ("完成", "合并", "done", "ok", "OK", "好"):
        await _ask_merge_filename(message, state)


async def _ask_merge_filename(message: Message, state: FSMContext):
    """内容收齐后询问导出文件名（文件模式要 ≥2 个，消息模式 ≥1 条）。"""
    data = await state.get_data()
    files: list[tuple[str, str]] = data.get("files", [])
    messages: list[str] = data.get("messages") or []
    if not messages and len(files) < 2:
        await message.answer(
            "⚠️ 至少需要 2 个文件才能合并，请继续上传。",
            reply_markup=finish_upload_kb("merge"),
        )
        return
    await state.set_state(MergeStates.waiting_filename)
    hint = (
        f"（{len(messages)} 条消息）" if messages else f"（{len(files)} 个文件）"
    )
    await message.answer(
        f"📚 内容已收齐{hint}，请发送<b>导出文件名</b>：\n\n"
        "• 例如发「名单」→ 生成 <b>名单.txt</b>\n"
        "• 发「合并结果.txt」→ 就用你给的名字\n"
        "• 想直接用默认名，点下方「跳过」按钮",
        reply_markup=merge_skip_filename_kb(),
    )


@router.callback_query(MergeStates.waiting_filename, F.data == "merge:name:skip")
async def merge_filename_skip(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    await _do_merge(cq.message, state, filename="合并结果.txt")


@router.message(MergeStates.waiting_filename, F.text)
async def merge_filename_input(message: Message, state: FSMContext):
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("文件名不能为空，请重新发送。")
        return
    name = sanitize_filename(raw)
    if not name.lower().endswith((".txt", ".text")):
        name += ".txt"
    await _do_merge(message, state, filename=name)


async def _do_merge(message: Message, state: FSMContext, filename: str = "合并结果.txt"):
    """实际执行合并：直接拼接，导出为用户指定的文件名。

    两种来源：
    • files    —— 上传的多个 TXT，直接拼接；
    • messages —— 用户一条条发的文字，每条占一行。
    """
    data = await state.get_data()
    files: list[tuple[str, str]] = data.get("files", [])
    messages: list[str] = data.get("messages") or []

    if not messages and len(files) < 2:
        await message.answer("⚠️ 至少需要 2 个文件才能合并，请继续上传。", reply_markup=finish_upload_kb("merge"))
        return

    if messages:
        await message.answer(f"⏳ 正在把 {len(messages)} 条消息合并成 txt…")
        merged = "\n".join(messages)
    else:
        await message.answer(f"⏳ 正在合并 {len(files)} 个文件…")
        contents = [(name, decode_bytes(read_file(path))) for name, path in files]
        merged = merge_texts(contents, with_headers=False)

    # 输出到独立子目录，避免和用户上传的同名文件冲突
    out_dir = os.path.join(data["workdir"], "out")
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, filename)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(merged)

    merged_lines = len(merged.splitlines())
    await message.answer_document(FSInputFile(out_path, filename=filename))
    await maybe_drop(message, "合并文本")
    if messages:
        summary = f"消息条数：{len(messages)} 条"
    else:
        summary = f"文件数：{len(files)} 个"
    await message.answer(
        f"✅ 完成！\n{summary}\n总行数：{merged_lines} 行",
        reply_markup=menu_kb(message.from_user.id),
    )
    await cleanup_state(state)
