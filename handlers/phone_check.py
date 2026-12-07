"""空号检测：上传号码 → 批量检测 → 分成活跃号/空号/沉默号/风险号导出。"""
import asyncio
import os

import requests
from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, Message

from config import settings
from database import SessionLocal, get_config, set_config
from services.file_ops import decode_bytes
from states import PhoneCheckStates
from utils.helpers import cleanup_state, ensure_member, get_workdir, send_files_in_batches
from utils.drops import maybe_drop
from utils.keyboards import cancel_kb, menu_kb
from utils.phone_db import extract_phones

router = Router(name="phone_check")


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

    # 价格与余额：进页面就说清楚，别等提交了才知道要扣钱
    from database import get_wash_balance, get_wash_svc_prices

    with SessionLocal() as session:
        per_wan = float(get_wash_svc_prices(session).get("PC", 12.0) or 0.0)
        balance = get_wash_balance(session, cq.from_user.id)

    if per_wan > 0:
        affordable = int(balance / per_wan * 10000) if per_wan else 0
        price_line = (
            f"💰 计费：<b>{per_wan:g} 元 / 1 万个号</b>（按提交号码数收费）\n"
            f"　 例：1 万个号 ¥{per_wan:g}，5 万个号 ¥{per_wan * 5:g}\n"
            f"　 当前余额 ¥{balance:.4f}，最多可检测约 <b>{affordable:,}</b> 个号码\n\n"
        )
    else:
        price_line = "💰 当前免费（管理员未设置单价）\n\n"

    await state.update_data(workdir=get_workdir(cq.from_user.id))
    await state.set_state(PhoneCheckStates.waiting_file)
    await cq.answer()
    await cq.message.edit_text(
        "🔍 <b>空号检测</b>\n\n"
        "请发送号码列表，<b>一行一个</b>（可直接发文本消息，或上传 TXT 文件）。\n\n"
        f"{price_line}"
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
            "避免重复扣费。\n\n"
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

    # ---- 计费：空号检测按「元/万号」收费（默认 5 元/万） ----
    from database import WashOrder, add_wash_balance, deduct_wash_balance, get_wash_balance
    from database import get_wash_svc_prices

    uid = message.from_user.id
    with SessionLocal() as session:
        per_wan = float(get_wash_svc_prices(session).get("PC", 12.0) or 0.0)
        balance = get_wash_balance(session, uid)
    cost = round(per_wan * len(phones) / 10000.0, 4)

    if cost > 0 and balance < cost:
        await message.answer(
            "⚠️ 余额不足！\n\n"
            f"提交号码：{len(phones):,} 个\n"
            f"本次费用：¥{cost:.4f}（{per_wan:g} 元/万号）\n"
            f"当前余额：¥{balance:.4f}",
            reply_markup=menu_kb(uid),
        )
        await cleanup_state(state)
        return

    paid = False
    if cost > 0:
        with SessionLocal() as session:
            if not deduct_wash_balance(session, uid, cost):
                await message.answer("⚠️ 扣费失败（余额不足），请充值后重试。", reply_markup=menu_kb(uid))
                await cleanup_state(state)
                return
            session.add(
                WashOrder(
                    user_id=uid,
                    filename=f"空号检测 {len(phones)}个号码",
                    row_count=len(phones),
                    cost=cost,
                    type="deduct",
                )
            )
            session.commit()
        paid = True

    # 扣完再读一次余额，直接回显给用户，避免「到底扣没扣」的疑惑
    after_balance = balance
    if cost > 0:
        with SessionLocal() as session:
            after_balance = get_wash_balance(session, uid)
        print(
            f"[phonecheck] {uid} 空号检测 {len(phones):,} 个 → 扣 ¥{cost:.4f}，"
            f"余额 ¥{after_balance:.4f}"
        )

    # 扣费成功后才登记任务映射；发不出去就删掉，
    # 否则这条记录会让用户被「上一批还在处理中」白白挡一小时
    import time as _t2

    with SessionLocal() as session:
        set_config(
            session,
            f"phone_check_code:{random_code}",
            f"{uid}:{int(_t2.time())}",
        )

    def _drop_task() -> None:
        try:
            from database import delete_config

            with SessionLocal() as session:
                delete_config(session, f"phone_check_code:{random_code}")
        except Exception as exc:
            print(f"[phonecheck] 清理任务映射失败：{exc}")

    def _refund(reason: str) -> None:
        """提交失败时把钱退回去。"""
        if not paid:
            return
        try:
            with SessionLocal() as session:
                add_wash_balance(session, uid, cost)
                session.add(
                    WashOrder(
                        user_id=uid,
                        filename=reason,
                        row_count=-len(phones),
                        cost=-cost,
                        type="refund",
                    )
                )
                session.commit()
        except Exception as exc:
            print(f"[phonecheck] 退款失败：{exc}")

    # 发给小号，caption 标记是 phone_check
    progress_msg = await message.answer(f"⏳ 正在提交 {len(phones)} 个号码…")
    try:
        await bot.send_document(
            chat_id=int(alt_user_id),
            document=FSInputFile(out_path),
            caption="phone_check",
        )
    except Exception as e:
        _refund("空号检测提交失败退款")
        _drop_task()   # 关键：发送没成功，这条任务不算存在
        await progress_msg.edit_text(
            f"⚠️ 提交失败：{str(e)[:120]}\n\n费用已原路退回，可以直接重试。"
        )
        await cleanup_state(state)
        return

    await progress_msg.edit_text(
        f"✅ 已提交 {len(phones)} 个号码，正在检测…\n"
        + (f"💰 本次费用 ¥{cost:.4f}，扣后余额 ¥{after_balance:.4f}\n" if cost > 0 else "")
        + 
        "检测完成后会自动把结果发给你，请稍等。"
    )
    await maybe_drop(message, "空号检测")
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

    from database import AppConfig, delete_config, get_config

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
