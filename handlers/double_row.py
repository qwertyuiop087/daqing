"""把一行一个手机号的文本名单转换成一行两个手机号。"""
import html
import io
import os

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, Message

from config import settings
from services.file_ops import decode_bytes, read_file, sanitize_filename
from states import DoubleRowStates
from utils.drops import maybe_drop
from utils.helpers import cleanup_state, ensure_member, get_workdir
from utils.keyboards import cancel_kb, menu_kb

router = Router(name="double_row")

SUPPORTED_EXTS = (".txt", ".text", ".csv", ".log", ".dat")


def _limit_mb() -> int:
    return settings.MAX_FILE_SIZE // 1024 // 1024


@router.callback_query(F.data == "menu:double_row")
async def menu_double_row(cq: CallbackQuery, state: FSMContext):
    if not await ensure_member(cq):
        return
    await state.update_data(workdir=get_workdir(cq.from_user.id))
    await state.set_state(DoubleRowStates.waiting_file)
    await cq.answer()
    await cq.message.edit_text(
        "📱 <b>单转双排</b>\n\n"
        "上传一份纯文本手机号名单，每个非空行放一个手机号。\n"
        "我会按原顺序把相邻两个号码放到同一行，中间用一个空格分隔。\n\n"
        "支持 TXT / TEXT / CSV / LOG / DAT，单个文件最大 "
        f"{_limit_mb()}MB。空白行会跳过；号码为奇数时，最后一个号码单独保留一行。\n"
        f"单次最多处理 {settings.MAX_PHONES:,} 个非空行。",
        reply_markup=cancel_kb(),
    )


@router.message(DoubleRowStates.waiting_file, F.document)
async def double_row_got_file(message: Message, state: FSMContext, bot: Bot):
    doc = message.document
    original_name = doc.file_name or "手机号.txt"
    name = sanitize_filename(original_name)
    if not name.lower().endswith(SUPPORTED_EXTS):
        await message.answer("⚠️ 请上传 TXT / TEXT / CSV / LOG / DAT 纯文本文件。")
        return
    if doc.file_size and doc.file_size > settings.MAX_FILE_SIZE:
        await message.answer(
            f"⚠️ 文件超过 {_limit_mb()}MB 上限，请拆分后再上传。"
        )
        return

    data = await state.get_data()
    workdir = data.get("workdir") or get_workdir(message.from_user.id)
    input_path = os.path.join(workdir, f"double_row_input_{name}")
    progress = await message.answer(
        f"⏳ 正在读取 <code>{html.escape(name)}</code> 并转换…"
    )

    try:
        telegram_file = await bot.get_file(doc.file_id)
        await bot.download_file(telegram_file.file_path, destination=input_path)
        content = decode_bytes(read_file(input_path))
    except Exception as exc:
        await progress.edit_text(
            f"⚠️ 文件读取失败：{html.escape(str(exc)[:160])}"
        )
        return

    paired_rows: list[str] = []
    pending_phone: str | None = None
    phone_count = 0
    blank_count = 0
    for raw_line in io.StringIO(content, newline=None):
        phone = raw_line.strip()
        if not phone:
            blank_count += 1
            continue

        phone_count += 1
        if phone_count > settings.MAX_PHONES:
            await progress.edit_text(
                f"⚠️ 文件中非空行超过上限 {settings.MAX_PHONES:,} 行，"
                "没有生成结果。请拆分文件后再上传。"
            )
            return

        if pending_phone is None:
            pending_phone = phone
        else:
            paired_rows.append(f"{pending_phone} {phone}")
            pending_phone = None

    if pending_phone is not None:
        paired_rows.append(pending_phone)
    if not phone_count:
        await progress.edit_text("⚠️ 文件里没有手机号内容，请检查后重新上传。")
        return

    stem = os.path.splitext(name)[0][:100]
    output_name = sanitize_filename(f"{stem}_单转双排.txt")
    output_path = os.path.join(workdir, f"double_row_output_{output_name}")
    try:
        with open(output_path, "w", encoding="utf-8", newline="\n") as output:
            output.write("\n".join(paired_rows) + "\n")
    except OSError as exc:
        await progress.edit_text(
            f"⚠️ 保存转换结果失败：{html.escape(str(exc)[:160])}"
        )
        return

    odd_note = "\n最后一个手机号已单独保留一行。" if phone_count % 2 else ""
    blank_note = f"\n已跳过空白行：{blank_count:,} 行。" if blank_count else ""
    await progress.edit_text(
        "✅ <b>单转双排完成</b>\n\n"
        f"输入手机号：{phone_count:,} 个\n"
        f"输出行数：{len(paired_rows):,} 行"
        f"{odd_note}{blank_note}"
    )
    await message.answer_document(
        FSInputFile(output_path, filename=output_name),
        caption="转换结果（UTF-8 TXT）",
    )
    await maybe_drop(message, "单转双排")
    await message.answer("✅ 完成！", reply_markup=menu_kb(message.from_user.id))
    await cleanup_state(state)


@router.message(DoubleRowStates.waiting_file)
async def double_row_reject_non_file(message: Message):
    await message.answer("请上传 TXT / TEXT / CSV / LOG / DAT 文件。")
