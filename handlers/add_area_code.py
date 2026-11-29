"""加区号：给 txt / csv 里的手机号加国家码（支持多文件，区号可选可自填）。"""
import asyncio
import os
import re
import time

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import settings
from services.file_ops import decode_bytes, read_file, sanitize_filename
from states import AddAreaCodeStates
from utils.drops import maybe_drop
from utils.helpers import cleanup_state, ensure_member, get_workdir, user_lock
from utils.keyboards import cancel_kb, finish_upload_kb, menu_kb

router = Router(name="add_area_code")

_SUPPORTED = (".txt", ".text", ".csv")
_CN_PHONE_RE = re.compile(r"(?<![\d+])(1[3-9]\d{9})(?![\d])")
# 非 +86 的号码格式千差万别（美国 10 位、英国 10~11 位、越南 9~10 位……），
# 用一个宽松窗口：6~15 位连续数字，且前后都不挨着数字。18 位身份证因此不会被误伤。
_GENERIC_PHONE_RE = re.compile(r"(?<![\d+])(\d{6,15})(?![\d])")

# (区号, 旗帜, 国家/地区) —— 第一页是最常用的，第二页是其余热门
POPULAR_CODES: list[tuple[str, str, str]] = [
    ("86", "🇨🇳", "中国"),
    ("852", "🇭🇰", "香港"),
    ("853", "🇲🇴", "澳门"),
    ("886", "🇹🇼", "台湾"),
    ("65", "🇸🇬", "新加坡"),
    ("60", "🇲🇾", "马来西亚"),
    ("62", "🇮🇩", "印尼"),
    ("63", "🇵🇭", "菲律宾"),
    ("66", "🇹🇭", "泰国"),
    ("84", "🇻🇳", "越南"),
    ("81", "🇯🇵", "日本"),
    ("82", "🇰🇷", "韩国"),
    ("1", "🇺🇸", "美国/加拿大"),
    ("44", "🇬🇧", "英国"),
    ("61", "🇦🇺", "澳洲"),
    ("7", "🇷🇺", "俄罗斯"),
    ("971", "🇦🇪", "阿联酋"),
    ("966", "🇸🇦", "沙特"),
    ("91", "🇮🇳", "印度"),
    ("880", "🇧🇩", "孟加拉"),
    ("92", "🇵🇰", "巴基斯坦"),
    ("90", "🇹🇷", "土耳其"),
    ("33", "🇫🇷", "法国"),
    ("49", "🇩🇪", "德国"),
    ("39", "🇮🇹", "意大利"),
    ("34", "🇪🇸", "西班牙"),
    ("31", "🇳🇱", "荷兰"),
    ("48", "🇵🇱", "波兰"),
    ("380", "🇺🇦", "乌克兰"),
    ("55", "🇧🇷", "巴西"),
    ("52", "🇲🇽", "墨西哥"),
    ("27", "🇿🇦", "南非"),
    ("234", "🇳🇬", "尼日利亚"),
    ("20", "🇪🇬", "埃及"),
    ("254", "🇰🇪", "肯尼亚"),
    ("255", "🇹🇿", "坦桑尼亚"),
]
PAGE_SIZE = 18


def codes_kb(page: int = 1) -> InlineKeyboardMarkup:
    """区号选择键盘：每页 18 个（3 列），另有「自己输入」与翻页。"""
    page = 1 if page < 1 else page
    pages = max(1, (len(POPULAR_CODES) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    chunk = POPULAR_CODES[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]

    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for code, flag, name in chunk:
        row.append(
            InlineKeyboardButton(
                text=f"{flag} +{code} {name}"[:22],
                callback_data=f"addcode:pick:{code}",
            )
        )
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    nav: list[InlineKeyboardButton] = []
    if pages > 1:
        if page > 1:
            nav.append(
                InlineKeyboardButton(text="‹ 上一页", callback_data=f"addcode:page:{page - 1}")
            )
        nav.append(
            InlineKeyboardButton(
                text=f"{page}/{pages}", callback_data="addcode:noop"
            )
        )
        if page < pages:
            nav.append(
                InlineKeyboardButton(text="下一页 ›", callback_data=f"addcode:page:{page + 1}")
            )
    if nav:
        rows.append(nav)

    rows.append(
        [InlineKeyboardButton(text="✏️ 自己输入区号", callback_data="addcode:manual")]
    )
    rows.append([InlineKeyboardButton(text="❌ 取消", callback_data="cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def normalize_code(raw: str) -> str | None:
    """把用户输入/按钮值规范成 `+852` 这种形式；不合法返回 None。

    接受：`852`、`+852`、`00852`、` 852 `、`+852 `。
    """
    s = (raw or "").strip().replace(" ", "")
    if not s:
        return None
    if s.startswith("+"):
        s = s[1:]
    elif s.startswith("00"):
        s = s[2:]
    if not s.isdigit():
        return None
    if not 1 <= len(s) <= 4:
        return None
    if (s.lstrip("0") or "") == "":
        return None
    return f"+{s.lstrip('0')}" if s.lstrip("0") else None


def _already_prefixed(raw: str, start: int, code: str) -> bool:
    """这一段号码前面是不是已经带了区号。

    判定从严到宽：
    · 紧挨着 `+` → 已经带了（`+85291234567`）；
    · `00<code>` → 国际冠码写法（`0085291234567`）；
    · +86 时额外保留老规则：前面裸写的 `86` 也算（`869123456789`）。
    其它区号只在有 `+` / `00` 时才认为已带，否则照加一遍，避免号码里恰好以区号开头
    （比如 +1 的美国号 `1415...`）被跳过。
    """
    head = raw[:start]
    if head.rstrip().endswith("+"):
        return True
    digits = code.lstrip("+")
    tail = re.sub(r"[\s\-()]", "", head)
    if not tail:
        return False
    if tail.endswith("00" + digits):
        return True
    if code == "+86":
        return tail.endswith(digits)
    return False


def apply_code(text: str, code: str = "+86") -> tuple[str, int]:
    """给每行里的手机号加区号，返回 (处理后全文, 有改动的行数)。

    +86 走原来的严格规则（11 位、1[3-9] 开头），跟以前完全一致；
    其它区号走 6~15 位宽松规则，因为各国号码长度差太多。
    """
    code = normalize_code(code) or "+86"
    cn = code == "+86"
    pattern = _CN_PHONE_RE if cn else _GENERIC_PHONE_RE

    out_lines = []
    changed_lines = 0
    for line in text.splitlines():
        raw = line.strip()
        if not raw:
            continue
        pieces = []
        last = 0
        changed = False
        for m in pattern.finditer(raw):
            phone = m.group(1)
            start = m.start(1)
            if start < last:
                continue
            if _already_prefixed(raw, start, code):
                continue
            # 号码自己就带国际冠码：00852xxxxxxxx
            if phone.startswith("00" + code.lstrip("+")):
                continue
            pieces.append(raw[last:start])
            pieces.append(f"{code}{phone}")
            last = start + len(phone)
            changed = True
        pieces.append(raw[last:])
        out_lines.append("".join(pieces))
        if changed:
            changed_lines += 1
    return "\n".join(out_lines), changed_lines


def add_plus86(text: str) -> tuple[str, int]:
    """兼容旧调用：等价于 apply_code(text, "+86")。"""
    return apply_code(text, "+86")


def _out_name(name: str, used: set) -> str:
    """输出文件名：原名 + _加区号.txt，重名自动加序号。"""
    base = os.path.splitext(name)[0] or "结果"
    candidate = f"{base}_加区号.txt"
    i = 2
    while candidate in used:
        candidate = f"{base}_加区号_{i}.txt"
        i += 1
    used.add(candidate)
    return candidate


def _status_text(files: list, total_lines: int, code: str = "+86") -> str:
    shown = "\n".join(
        f"· {name}（{lines:,} 行）" for name, _path, lines in files[:10]
    )
    if len(files) > 10:
        shown += f"\n… 还有 {len(files) - 10} 个文件"
    return (
        f"🌍 区号 <b>{code}</b> · 已收到 <b>{len(files)}</b> 个文件，"
        f"共 <b>{total_lines:,}</b> 行\n"
        f"{shown}\n\n"
        "继续发文件，全部发完点「✅ 完成上传」。\n"
        f"（单个文件最大 {settings.MAX_FILE_SIZE // 1024 // 1024}MB，最多 {settings.MAX_UPLOAD_FILES} 个）"
    )


def _upload_hint(code: str) -> str:
    return (
        f"🌍 <b>加区号（支持多文件）</b>\n\n"
        f"当前区号：<b>{code}</b>\n"
        "把要处理的文件一次性发过来，自动给里面的手机号加上这个区号。\n"
        "可以一次发多个，全部发完点「✅ 完成上传」。\n\n"
        "支持格式：<b>.txt / .csv</b>\n"
        f"单个文件最大 {settings.MAX_FILE_SIZE // 1024 // 1024}MB。\n\n"
        "想换区号：点下面的「🔁 换区号」。"
    )


def _upload_kb(code: str):
    return finish_upload_kb("addcode", extra=[("🔁 换区号", "addcode:back")])


@router.callback_query(F.data == "menu:addcode")
async def menu_add_code(cq: CallbackQuery, state: FSMContext):
    if not await ensure_member(cq):
        return
    await state.update_data(workdir=get_workdir(cq.from_user.id), files=[], total_lines=0)
    await state.set_state(AddAreaCodeStates.waiting_code)
    await cq.answer()
    await cq.message.edit_text(
        "🌍 <b>加区号 · 先选区号</b>\n\n"
        "点一个常用国家/地区，或者点「✏️ 自己输入区号」手动填。\n"
        "默认最常用的是 🇨🇳 <b>+86</b>。",
        reply_markup=codes_kb(1),
    )


@router.callback_query(F.data == "addcode:noop")
async def add_code_noop(cq: CallbackQuery):
    await cq.answer()


@router.callback_query(F.data.startswith("addcode:page:"))
async def add_code_page(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    try:
        page = int((cq.data or "").rsplit(":", 1)[-1])
    except ValueError:
        page = 1
    try:
        await cq.message.edit_reply_markup(reply_markup=codes_kb(page))
    except Exception:
        pass


@router.callback_query(F.data.startswith("addcode:pick:"))
async def add_code_pick(cq: CallbackQuery, state: FSMContext):
    code = normalize_code((cq.data or "").rsplit(":", 1)[-1]) or "+86"
    await state.update_data(code=code)
    await state.set_state(AddAreaCodeStates.waiting_file)
    await cq.answer(f"已选区号 {code}")
    try:
        await cq.message.edit_text(_upload_hint(code), reply_markup=_upload_kb(code))
    except Exception:
        await cq.message.answer(_upload_hint(code), reply_markup=_upload_kb(code))


@router.callback_query(F.data == "addcode:back")
async def add_code_back(cq: CallbackQuery, state: FSMContext):
    await state.set_state(AddAreaCodeStates.waiting_code)
    await cq.answer()
    try:
        await cq.message.edit_text(
            "🌍 <b>换区号</b>\n\n点一个常用国家/地区，或者自己输入。",
            reply_markup=codes_kb(1),
        )
    except Exception:
        pass


@router.callback_query(F.data == "addcode:manual")
async def add_code_manual(cq: CallbackQuery, state: FSMContext):
    await state.set_state(AddAreaCodeStates.waiting_code)
    await cq.answer()
    try:
        await cq.message.edit_text(
            "✏️ <b>自己输入区号</b>\n\n"
            "直接发数字就行，比如 <code>852</code>、<code>+81</code>、<code>0044</code>。\n"
            "支持 1~4 位国家码。",
            reply_markup=cancel_kb(),
        )
    except Exception:
        pass


@router.message(AddAreaCodeStates.waiting_code, F.text)
async def add_code_manual_text(message: Message, state: FSMContext):
    code = normalize_code(message.text or "")
    if not code:
        await message.answer(
            "⚠️ 区号不对，发 1~4 位数字，例如 <code>852</code> / <code>+86</code> / <code>0044</code>。",
            reply_markup=cancel_kb(),
        )
        return
    await state.update_data(code=code)
    await state.set_state(AddAreaCodeStates.waiting_file)
    await message.answer(_upload_hint(code), reply_markup=_upload_kb(code))


@router.message(AddAreaCodeStates.waiting_file, F.document)
async def add_code_got_file(message: Message, state: FSMContext, bot: Bot):
    doc = message.document
    fname = (doc.file_name or "").lower()

    if not fname.endswith(_SUPPORTED):
        await message.answer("⚠️ 只支持 txt / csv 文件。")
        return
    if doc.file_size and doc.file_size > settings.MAX_FILE_SIZE:
        await message.answer(
            f"⚠️ 文件太大了！单个文件最大支持 {settings.MAX_FILE_SIZE // 1024 // 1024}MB。"
        )
        return

    data = await state.get_data()
    files = list(data.get("files") or [])
    code = data.get("code") or "+86"
    if len(files) >= settings.MAX_UPLOAD_FILES:
        await message.answer(
            f"⚠️ 最多 {settings.MAX_UPLOAD_FILES} 个文件，请先点「✅ 完成上传」。",
            reply_markup=_upload_kb(code),
        )
        return

    workdir = data.get("workdir") or get_workdir(message.from_user.id)
    name = doc.file_name or f"file{len(files) + 1}.txt"
    safe = sanitize_filename(name)
    path = os.path.join(workdir, f"ac_{len(files) + 1}_{int(time.time() * 1000)}_{safe}")

    try:
        file = await bot.get_file(doc.file_id)
        await bot.download_file(file.file_path, destination=path)
        lines = len(decode_bytes(read_file(path)).splitlines())
    except Exception as e:
        await message.answer(f"⚠️ 文件接收失败：{str(e)[:100]}")
        return

    async with user_lock(message.from_user.id):
        data = await state.get_data()
        files = list(data.get("files") or [])
        files.append((name, path, lines))
        total_lines = sum(f[2] for f in files)
        await state.update_data(files=files, total_lines=total_lines, workdir=workdir)
        idx = len(files)

    await message.answer(
        f"✅ 已接收第 <b>{idx}</b> 个文件：<code>{name}</code>\n"
        f"　本文件：<b>{lines:,}</b> 行\n"
        f"　累计：{idx} 个文件 / <b>{total_lines:,}</b> 行\n"
        f"　区号：<b>{data.get('code') or '+86'}</b>\n\n"
        "可继续发送，全部发完点「✅ 完成上传」。",
        reply_markup=_upload_kb(data.get("code") or "+86"),
    )


@router.callback_query(AddAreaCodeStates.waiting_file, F.data == "addcode:done")
async def add_code_done_cb(cq: CallbackQuery, state: FSMContext, bot: Bot):
    await cq.answer()
    await _do_add_code(cq.message, state, bot)


@router.message(AddAreaCodeStates.waiting_file, F.text)
async def add_code_done_text(message: Message, state: FSMContext, bot: Bot):
    """发文字「完成」也能触发处理。"""
    if (message.text or "").strip() in ("完成", "done", "ok", "OK", "好"):
        await _do_add_code(message, state, bot)


async def _do_add_code(message: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    files = list(data.get("files") or [])
    workdir = data.get("workdir") or get_workdir(message.from_user.id)
    code = normalize_code(data.get("code") or "") or "+86"

    if not files:
        await message.answer(
            "⚠️ 还没收到文件，请先发送要处理的 txt / csv。",
            reply_markup=_upload_kb(code),
        )
        return

    progress = await message.answer(f"⏳ 正在给 {len(files)} 个文件加 <b>{code}</b> …")

    out_dir = os.path.join(workdir, "out")
    os.makedirs(out_dir, exist_ok=True)

    used_names: set = set()
    sent = 0
    skipped = 0
    failed = 0
    total_lines = 0
    total_added = 0

    for name, path, _lines in files:
        try:
            text = decode_bytes(read_file(path))
        except Exception as e:
            failed += 1
            await message.answer(f"⚠️ <code>{name}</code> 读取失败：{str(e)[:80]}")
            continue

        new_text, added = apply_code(text, code)
        had_lines = len(new_text.splitlines())
        total_lines += had_lines
        total_added += added

        if added == 0:
            skipped += 1
            await message.answer(
                f"⚠️ <code>{name}</code>：没找到需要加区号的号码"
                f"（可能已经带了 {code}），已跳过。"
            )
            continue

        out_name = _out_name(name, used_names)
        out_path = os.path.join(out_dir, out_name)
        try:
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(new_text)
            await message.answer_document(
                FSInputFile(out_path, filename=out_name),
                caption=f"✅ {name}\n{had_lines:,} 行 · 加区号 {code} · {added:,} 个",
            )
            sent += 1
        except Exception as e:
            failed += 1
            await message.answer(f"⚠️ <code>{name}</code> 输出失败：{str(e)[:80]}")
        await asyncio.sleep(0.5)  # 连发多个文件，间隔一下避免限流

    summary = (
        f"✅ <b>加区号完成</b>\n\n"
        f"区号：<b>{code}</b>\n"
        f"文件数：<b>{len(files)}</b> 个（成功 {sent} · 跳过 {skipped} · 失败 {failed}）\n"
        f"总行数：<b>{total_lines:,}</b> 行\n"
        f"加了区号：<b>{total_added:,}</b> 行"
    )
    try:
        await progress.edit_text(summary)
    except Exception:
        await message.answer(summary)

    if sent:
        await maybe_drop(message, "加区号")
    await message.answer("完成，结果已发送。", reply_markup=menu_kb(message.from_user.id))
    await cleanup_state(state)
