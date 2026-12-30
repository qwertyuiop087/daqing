"""空号检测：上传号码 → 批量检测 → 分成活跃号/空号/沉默号/风险号导出。"""
import asyncio
import os
import re
import time

from aiogram import Bot, F, Router
from aiogram.filters import BaseFilter, Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, Message

from config import settings
from database import SessionLocal, delete_config, get_config, set_config
from services.file_ops import decode_bytes
from states import PhoneCheckStates
from utils.helpers import cleanup_state, ensure_member, get_workdir
from utils.keyboards import cancel_kb, menu_kb
from utils.phone_db import extract_phones

router = Router(name="phone_check")
reply_router = Router(name="phone_check_reply")
_RESULT_CODE = re.compile(r"([a-zA-Z0-9]{7})_")


@router.callback_query(F.data == "menu:phonecheck")
async def menu_phone_check(cq: CallbackQuery, state: FSMContext):
    if not await ensure_member(cq):
        return

    # 检查小号是否登录
    with SessionLocal() as session:
        alt_user_id = get_config(session, "alt_user_id", "")

    if not alt_user_id:
        await cq.answer()
        await cq.message.edit_text(
            "🔍 <b>空号检测</b>\n\n"
            "⚠️ 小号未登录，无法使用空号检测。\n\n"
            "请联系管理员在管理面板登录小号。",
            reply_markup=menu_kb(cq.from_user.id),
        )
        return

    await state.update_data(workdir=get_workdir(cq.from_user.id))
    await state.set_state(PhoneCheckStates.waiting_file)
    await cq.answer()
    await cq.message.edit_text(
        "🔍 <b>空号检测</b>\n\n"
        "请发送号码列表，<b>一行一个</b>（可直接发文本消息，或上传 TXT 文件）。\n\n"
        f"单次最多处理 <b>{settings.MAX_PHONES}</b> 个号码。",
        reply_markup=cancel_kb(),
    )


@router.message(PhoneCheckStates.waiting_file)
async def phone_check_got(message: Message, state: FSMContext, bot: Bot):
    text = None
    if message.text:
        text = message.text
    elif message.document and (message.document.file_name or "").lower().endswith((".txt", ".text")):
        if message.document.file_size and message.document.file_size > settings.MAX_FILE_SIZE:
            await message.answer(
                f"⚠️ 文件太大了！TXT 文件最大支持 {settings.MAX_FILE_SIZE // 1024 // 1024}MB。"
            )
            return
        data = await state.get_data()
        tmp = os.path.join(data["workdir"], "input.txt")
        file = await bot.get_file(message.document.file_id)
        await bot.download_file(file.file_path, destination=tmp)
        text = decode_bytes(open(tmp, "rb").read())
    else:
        await message.answer("请发送号码文本（一行一个）或 TXT 文件。")
        return

    phones = extract_phones(text)
    if not phones:
        await message.answer("未识别到有效手机号，请重新发送。")
        return

    if len(phones) > settings.MAX_PHONES:
        await message.answer(
            f"号码数量过多（{len(phones)} 个），单次最多处理 {settings.MAX_PHONES} 个，请拆分后重试。"
        )
        return

    # 上游还在跑上一批：先别收钱，也别排队
    from database import pending_phone_checks

    with SessionLocal() as session:
        waiting = pending_phone_checks(session, message.from_user.id)
    if waiting:
        await message.answer(
            "⏳ <b>上一批还在处理中</b>\n\n"
            f"还有 {len(waiting)} 个空号检测任务没回结果（任务码："
            + "、".join(f"<code>{c}</code>" for c in waiting[:3])
            + "）。\n\n"
            "上游系统忙的时候一批要跑几分钟，等它把结果发回来再提交下一批，"
            "避免重复提交。\n\n"
            "（只拦最近 1 小时内的任务，更早没回结果会自动忽略）",
            reply_markup=menu_kb(message.from_user.id),
        )
        await cleanup_state(state)
        return

    # 生成临时文件
    import random
    import string
    random_code = ''.join(random.choices(string.ascii_letters + string.digits, k=7))
    data = await state.get_data()
    out_path = os.path.join(data["workdir"], f"{random_code}_号码检测.txt")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(phones))

    # 查小号ID（先确认能不能发，再收钱、再写映射）
    with SessionLocal() as session:
        alt_user_id = get_config(session, "alt_user_id", "")

    if not alt_user_id:
        await message.answer("⚠️ 小号未登录，请联系管理员在管理面板登录小号。")
        await cleanup_state(state)
        return

    uid = message.from_user.id
    with SessionLocal() as session:
        set_config(session, f"phone_check_code:{random_code}", f"{uid}:{int(time.time())}")

    # 发给小号，caption 标记是 phone_check
    progress_msg = await message.answer(f"⏳ 正在提交 {len(phones)} 个号码…")
    try:
        await bot.send_document(
            chat_id=int(alt_user_id),
            document=FSInputFile(out_path),
            caption="phone_check",
        )
    except Exception as e:
        with SessionLocal() as session:
            delete_config(session, f"phone_check_code:{random_code}")
        await progress_msg.edit_text(
            f"⚠️ 提交失败：{str(e)[:120]}\n\n请稍后重试。"
        )
        await cleanup_state(state)
        return

    await progress_msg.edit_text(
        f"✅ 已提交 {len(phones)} 个号码，正在检测…\n"
        "检测完成后会自动把结果发给你，请稍等。"
    )
    await cleanup_state(state)


@router.message(Command("空号任务", "pc_tasks"))
async def phone_check_tasks_cmd(message: Message):
    """管理员：查看/清理「还没回结果」的空号检测任务。

    用法：
      /空号任务        看列表
      /空号任务 清除    清掉全部（客户马上就能继续提交）
    """
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        return

    import time as _time

    from database import AppConfig

    args = (message.text or "").split(maxsplit=1)
    action = args[1].strip().lower() if len(args) > 1 else ""

    prefix = "phone_check_code:"
    rows = []
    with SessionLocal() as session:
        for row in session.query(AppConfig).filter(AppConfig.key.like(prefix + "%")).all():
            code = (row.key or "")[len(prefix):]
            raw = str(row.value or "")
            uid, _, ts = raw.partition(":")
            age = ""
            if ts.isdigit():
                mins = int((_time.time() - int(ts)) / 60)
                age = f"{mins} 分钟前" if mins < 60 else f"{mins // 60} 小时前"
            else:
                age = "老格式（无时间）"
            rows.append((code, uid or "?", age))

    if action in ("清除", "清空", "clear", "clean"):
        with SessionLocal() as session:
            for row in session.query(AppConfig).filter(AppConfig.key.like(prefix + "%")).all():
                delete_config(session, row.key)
        await message.answer(
            f"🧹 已清空 {len(rows)} 个待回任务记录。\n客户现在可以立刻提交新的空号检测。"
        )
        return

    if not rows:
        await message.answer("✅ 没有待回结果的空号检测任务（1 小时内的）。")
        return

    lines = [f"📋 <b>空号检测待回任务：{len(rows)} 个</b>", ""]
    for code, uid, age in rows[:20]:
        lines.append(f"· <code>{code}</code> · 用户 {uid} · {age}")
    if len(rows) > 20:
        lines.append(f"… 还有 {len(rows) - 20} 个")
    lines += ["", "清理全部：<code>/空号任务 清除</code>"]
    await message.answer("\n".join(lines), parse_mode="HTML")


async def _send_document_retry(bot, chat_id: int, document, caption: str, attempts: int = 3):
    """把结果文件发给用户，带重试。成功返回 Telegram 的 Message（失败返回 None）。

    返回 Message 是为了**事后实查**：机器人可以拿 message_id 去跟 Telegram 核对
    「这条消息还在不在」，而不是只看我们自己服务器上的记录。
    调用方按布尔值用也没问题（Message 为真、None 为假）。
    """
    from aiogram.exceptions import TelegramRetryAfter

    delay = 2.0
    for i in range(attempts):
        try:
            msg = await bot.send_document(
                chat_id=chat_id, document=document, caption=caption
            )
            # 正常返回 Message；万一上层包了一层返回 None，也按「发成功」处理
            # （没抛异常就是发出去了），否则会把成功当失败去退款/告警。
            return msg if msg is not None else True
        except TelegramRetryAfter as e:
            wait = float(getattr(e, "retry_after", 5)) + 1
            print(f"⏳ Telegram 限流，{wait:.0f}s 后重试发送给 {chat_id}")
            await asyncio.sleep(wait)
        except Exception as e:
            if i == attempts - 1:
                print(f"❌ 发送给 {chat_id} 最终失败: {e}")
                # 网络抖动发不出去：排进补发队列，别让客户白等
                try:
                    from utils import outbox as _outbox

                    _outbox.enqueue(
                        chat_id,
                        document,
                        caption,
                        tag=f"{chat_id}",
                    )
                except Exception as exc:
                    print(f"[outbox] 入队异常：{exc}")
                return None
            await asyncio.sleep(delay)
            delay *= 2
    return None


class PhoneCheckResultFilter(BaseFilter):
    async def __call__(self, message: Message):
        if not message.from_user or not message.document:
            return False
        filename = message.document.file_name or ""
        if not any(label in filename for label in ("活跃号", "空号", "沉默号", "风险号")):
            return False
        match = _RESULT_CODE.search(f"{filename} {message.caption or ''}")
        if not match:
            return False
        with SessionLocal() as session:
            alt_id = get_config(session, "alt_user_id", "").strip()
            if not alt_id.isdigit() or message.from_user.id != int(alt_id):
                return False
            code = match.group(1)
            task = get_config(session, f"phone_check_code:{code}", "")
        return {"code": code, "task": task} if task.split(":")[0].isdigit() else False


@reply_router.message(F.document, PhoneCheckResultFilter())
async def phone_check_reply(message: Message, bot: Bot, code: str, task: str):
    uid, _, timestamp = task.partition(":")
    timestamp = timestamp.split(":")[0] or str(int(time.time()))
    doc = message.document
    sent = await _send_document_retry(
        bot, int(uid), doc.file_id, f"✅ 你的空号检测已完成！\n文件：{doc.file_name or '结果文件'}",
    )
    if sent:
        with SessionLocal() as session:
            if get_config(session, f"phone_check_code:{code}", "") == task:
                set_config(session, f"phone_check_code:{code}", f"{uid}:{timestamp}:done")
