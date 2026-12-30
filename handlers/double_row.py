"""把一行一个手机号的文本名单批量转换成一行两个手机号。"""
import html
import io
import os

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from config import settings
from services.file_ops import decode_bytes, read_file, sanitize_filename
from states import DoubleRowStates
from utils.drops import maybe_drop
from utils.helpers import (
    cleanup_state,
    ensure_member,
    get_workdir,
    send_files_in_batches,
)
from utils.keyboards import finish_upload_kb, menu_kb

router = Router(name="double_row")

SUPPORTED_EXTS = (".txt", ".text", ".csv", ".log", ".dat")


class TooManyPhonesError(ValueError):
    """Raised when the batch would exceed the configured phone limit."""


class EmptyPhoneListError(ValueError):
    """Raised when an uploaded text file contains no non-blank lines."""


def _limit_mb() -> int:
    return settings.MAX_FILE_SIZE // 1024 // 1024


def _pair_content(content: str, max_phones: int) -> tuple[list[str], int, int]:
    """Pair adjacent non-blank lines; return output rows, phones, blank lines."""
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
        if phone_count > max_phones:
            raise TooManyPhonesError

        if pending_phone is None:
            pending_phone = phone
        else:
            paired_rows.append(f"{pending_phone} {phone}")
            pending_phone = None

    if pending_phone is not None:
        paired_rows.append(pending_phone)
    if not phone_count:
        raise EmptyPhoneListError
    return paired_rows, phone_count, blank_count


def _unique_output_name(name: str, used_names: set[str]) -> str:
    """Avoid overwriting when different uploads have the same filename."""
    stem, ext = os.path.splitext(name)
    candidate = name
    suffix = 2
    while candidate.casefold() in used_names:
        candidate = f"{stem}_{suffix}{ext}"
        suffix += 1
    used_names.add(candidate.casefold())
    return candidate


@router.callback_query(F.data == "menu:double_row")
async def menu_double_row(cq: CallbackQuery, state: FSMContext):
    if not await ensure_member(cq):
        return
    await state.update_data(workdir=get_workdir(cq.from_user.id), files=[])
    await state.set_state(DoubleRowStates.waiting_files)
    await cq.answer()
    await cq.message.edit_text(
        "📱 <b>单转双排</b>\n\n"
        "上传一份或多份纯文本手机号名单，每个非空行放一个手机号。\n"
        "每个文件会独立转换：相邻两个号码按原顺序放到同一行，中间用一个空格分隔。\n"
        "不同文件不会互相拼接；空白行会跳过，号码为奇数时该文件最后一个号码单独保留一行。\n\n"
        f"支持 TXT / TEXT / CSV / LOG / DAT；单个文件最大 {_limit_mb()}MB，"
        f"最多上传 {settings.MAX_UPLOAD_FILES} 个。所有文件合计最多处理 "
        f"{settings.MAX_DOUBLE_ROW_PHONES:,} 个非空行。\n"
        "上传完成后点击「✅ 完成上传」。",
        reply_markup=finish_upload_kb("double_row"),
    )


@router.message(DoubleRowStates.waiting_files, F.document)
async def double_row_got_file(message: Message, state: FSMContext, bot: Bot):
    doc = message.document
    original_name = doc.file_name or "手机号.txt"
    name = sanitize_filename(original_name)
    stem, ext = os.path.splitext(name)
    if len(name) > 150:
        name = f"{stem[:150 - len(ext)]}{ext}"
    if not name.lower().endswith(SUPPORTED_EXTS):
        await message.answer("⚠️ 请上传 TXT / TEXT / CSV / LOG / DAT 纯文本文件。")
        return
    if doc.file_size and doc.file_size > settings.MAX_FILE_SIZE:
        await message.answer(f"⚠️ 单个文件超过 {_limit_mb()}MB 上限，请拆分后再上传。")
        return

    data = await state.get_data()
    files: list[tuple[str, str]] = data.get("files", [])
    if len(files) >= settings.MAX_UPLOAD_FILES:
        await message.answer(
            f"⚠️ 最多上传 {settings.MAX_UPLOAD_FILES} 个文件，请点击「✅ 完成上传」。",
            reply_markup=finish_upload_kb("double_row"),
        )
        return

    index = len(files) + 1
    input_path = os.path.join(data["workdir"], f"double_row_input_{index}_{name}")
    progress = await message.answer(
        f"⏳ 正在接收第 {index} 个文件：<code>{html.escape(name)}</code>…"
    )
    try:
        telegram_file = await bot.get_file(doc.file_id)
        await bot.download_file(telegram_file.file_path, destination=input_path)
    except Exception as exc:
        await progress.edit_text(f"⚠️ 下载失败：{html.escape(str(exc)[:160])}")
        return

    files.append((name, input_path))
    await state.update_data(files=files)
    await progress.edit_text(
        f"✅ 已接收第 <b>{len(files)}</b> 个文件：<code>{html.escape(name)}</code>\n"
        "可继续上传，或点击「✅ 完成上传」开始转换。",
        reply_markup=finish_upload_kb("double_row"),
    )


@router.callback_query(DoubleRowStates.waiting_files, F.data == "double_row:done")
async def double_row_done(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    data = await state.get_data()
    files: list[tuple[str, str]] = data.get("files", [])
    if not files:
        await cq.message.edit_text(
            "⚠️ 请先上传文件。",
            reply_markup=finish_upload_kb("double_row"),
        )
        return

    progress = await cq.message.edit_text("⏳ 正在批量转换…")
    out_dir = os.path.join(data["workdir"], "double_row_out")
    os.makedirs(out_dir, exist_ok=True)

    outputs: list[tuple[str, str]] = []
    errors: list[str] = []
    used_names: set[str] = set()
    total_phones = 0
    total_rows = 0
    total_blanks = 0
    odd_files = 0
    skipped_files = 0

    for index, (name, path) in enumerate(files):
        try:
            content = decode_bytes(read_file(path))
            paired_rows, phone_count, blank_count = _pair_content(
                content, settings.MAX_DOUBLE_ROW_PHONES - total_phones
            )
            stem = os.path.splitext(name)[0][:90]
            output_name = _unique_output_name(
                sanitize_filename(f"{stem}_单转双排.txt"), used_names
            )
            output_path = os.path.join(out_dir, output_name)
            with open(output_path, "w", encoding="utf-8", newline="\n") as output:
                output.write("\n".join(paired_rows) + "\n")
        except TooManyPhonesError:
            errors.append(
                f"<code>{html.escape(name[:80])}</code>：超出本次合计 "
                f"{settings.MAX_DOUBLE_ROW_PHONES:,} 个手机号上限，未生成此文件。"
            )
            skipped_files = len(files) - index - 1
            if skipped_files:
                errors.append(f"其余 {skipped_files} 个文件因达到本次上限而未处理。")
            break
        except EmptyPhoneListError:
            errors.append(f"<code>{html.escape(name[:80])}</code>：没有非空手机号行。")
            continue
        except Exception as exc:
            errors.append(
                f"<code>{html.escape(name[:80])}</code>：处理失败，"
                f"{html.escape(str(exc)[:100])}"
            )
            continue

        outputs.append((output_path, output_name))
        total_phones += phone_count
        total_rows += len(paired_rows)
        total_blanks += blank_count
        if phone_count % 2:
            odd_files += 1

    if outputs:
        report = (
            "✅ <b>单转双排完成</b>\n\n"
            f"成功转换：{len(outputs)} / {len(files)} 个文件\n"
            f"手机号：{total_phones:,} 个 ｜ 输出：{total_rows:,} 行"
        )
        if odd_files:
            report += f"\n其中 {odd_files} 个文件的末尾号码单独保留一行。"
        if total_blanks:
            report += f"\n已跳过空白行：{total_blanks:,} 行。"
        await progress.edit_text(report + "\n开始发送结果：")
        await send_files_in_batches(cq.message, outputs)
        await maybe_drop(cq.message, "单转双排")
    else:
        await progress.edit_text("⚠️ 没有文件转换成功。")

    if errors:
        for start in range(0, len(errors), 4):
            await cq.message.answer("⚠️ 未处理的文件：\n" + "\n".join(errors[start:start + 4]))

    await cq.message.answer("✅ 完成！", reply_markup=menu_kb(cq.from_user.id))
    await cleanup_state(state)


@router.message(DoubleRowStates.waiting_files)
async def double_row_reject_non_file(message: Message):
    await message.answer("请上传 TXT / TEXT / CSV / LOG / DAT 文件。")
