"""洗数据：单独计费，按行数收费，转发到洗数据群处理。"""
import asyncio
import codecs
import html
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import string
import time
import uuid
from contextlib import closing
from weakref import WeakValueDictionary

from aiogram import Bot, F, Router
from aiogram.filters import BaseFilter, Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from config import WASH_SERVICES, settings
from database import (
    PaymentOrder,
    SessionLocal,
    WashOrder,
    add_wash_balance,
    calc_wash_cost,
    calc_wash_service_cost,
    get_wash_svc_prices,
    get_config,
    get_usdt_rate_async,
    get_wash_balance,
    get_wash_quota,
    get_washed_total,
)
from states import AdminStates, WashStates
from services import im_prewash, wash_history
from utils.dali_client import get_client
from utils.helpers import cleanup_state, get_workdir
from utils.keyboards import cancel_kb, menu_kb


class FromAltUserFilter(BaseFilter):
    """只匹配「小号」发来的消息。

    严格比较：alt_user_id 为空或不是纯数字时一律不匹配，
    避免配置异常（空值/带空格）时把普通用户的文件也当成回传结果吞掉。
    """
    async def __call__(self, message: Message) -> bool:
        if not message.from_user:
            return False
        with SessionLocal() as session:
            alt_user_id = (get_config(session, "alt_user_id", "") or "").strip()
        if not alt_user_id.isdigit():
            return False
        return message.from_user.id == int(alt_user_id)


_RESULT_CODE_RE = re.compile(r"([a-zA-Z0-9]{7})_")


class KnownResultCodeFilter(BaseFilter):
    """只认「结果编号确实存在」的文件。

    回传逻辑必须排在普通文件处理之前，但绝不能把别人的文件截胡：
    只要文件名/说明里的 7 位编号在数据库里查不到（用户自己发的、
    转发多次的、编号已过期的），就放行给后面的普通流程处理。
    """
    async def __call__(self, message: Message) -> bool:
        doc = message.document
        if not doc:
            return False
        text = (doc.file_name or "") + " " + (message.caption or "")
        m = _RESULT_CODE_RE.search(text)
        if not m:
            return False
        code = m.group(1)
        try:
            with SessionLocal() as session:
                if get_config(session, f"wash_code:{code}", ""):
                    return True
                if get_config(session, f"phone_check_code:{code}", ""):
                    return True
        except Exception:
            # 数据库异常时保持旧行为：仍按回传结果处理
            return True
        return False

router = Router(name="wash")

MIN_RECHARGE = 5.0     # 单笔充值下限（USDT）
MAX_RECHARGE = 10000.0  # 单笔充值上限（USDT）


def gen_wash_code() -> str:
    """生成 7 位随机码（字母+数字），用于群内文件名的隐私保护。"""
    return "".join(
        secrets.choice(string.ascii_letters + string.digits) for _ in range(7)
    )
# 专门处理小号回传文件的路由，要放到最前面注册，避免被其他文件 handler 拦截
wash_reply_router = Router(name="wash_reply")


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


_last_unmatched_alert = 0.0


async def _alert_unmatched(bot, filename: str, code: str) -> None:
    """结果文件匹配不到用户时私聊管理员，避免静默丢文件（10 分钟节流，防止被刷屏）。"""
    global _last_unmatched_alert
    import time as _time
    now = _time.time()
    if now - _last_unmatched_alert < 600:
        return
    _last_unmatched_alert = now
    admin_ids = set(settings.ADMIN_IDS) | set(settings.SUPER_ADMIN_IDS)
    if not admin_ids:
        return
    text = (
        "⚠️ <b>洗数据结果文件无法匹配用户</b>\n\n"
        f"文件：<code>{html.escape(filename)}</code>\n"
        f"随机码：<code>{html.escape(code)}</code>\n\n"
        "该文件没有转发给任何人，请检查 wash_code 映射是否丢失。"
    )
    for admin_id in admin_ids:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            pass


def _washed_original_name(filename: str) -> str:
    """还原给用户看的原文件名：去掉随机码前缀 + `_苹果_17903-安卓_10489` 尾巴。

    以前只剥 7 位前缀，客户会看到 `4klbOa_2.4_苹果_17903-苹果-10489.txt`
    这种内部名（既难看，也等于把「我们做了拆分」摆到台面上）。
    现在统一走 im_prewash.clean_stem，只留 `2.4`，再把扩展名补回来。
    """
    name = str(filename or "")
    try:
        from services import im_prewash

        stem = im_prewash.clean_stem(name)
    except Exception:
        import re as _re

        stem = _re.sub(r"^[a-zA-Z0-9]{5,10}_", "", name).strip() or name or "unnamed"
    ext = os.path.splitext(name)[1] or ".txt"
    if not stem or stem == "result":
        return name or f"unnamed{ext}"
    return f"{stem}{ext}"


def _delivery_key(doc, filename: str) -> str:
    """结果文件的去重键。

    优先用 Telegram 的 file_unique_id（内容指纹）：同一批里两个同名同大小
    的输入文件，洗回来的结果文件名和大小可能完全一样，用「名字|大小」
    会把第二个当成重复投递丢掉，用户付了钱却拿不到文件。
    """
    unique = getattr(doc, "file_unique_id", "") or ""
    if unique:
        return f"{filename}|{unique}"
    return f"{filename}|{getattr(doc, 'file_size', 0) or 0}"


def _delivery_key_size(filename: str, size) -> str:
    """补发扫描（wash_resend）使用的去重键：文件名 + 字节数。

    实时投递和补发扫描必须用同一套键，否则「发过了」在另一边查不到，
    同一个文件就会被发两遍——这就是之前「洗很多文件时重复发」的原因。
    """
    return f"{filename}|{int(size or 0)}"


def _delivery_row_key(code: str, key: str) -> str:
    """每个去重键单独存一行配置，避免并发投递时读-改-写互相覆盖。"""
    import hashlib

    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
    return f"wash_sent:{code}:{digest}"


def _delivery_keys(code: str) -> list:
    """旧格式：一个 JSON 列表。保留读取，兼容升级前已经记录过的任务。"""
    with SessionLocal() as session:
        raw = get_config(session, f"wash_sent:{code}", "")
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _remember_delivery(
    code: str, key: str, msg_id: int | None = None, chat_id: int | None = None
) -> None:
    from database import set_config

    row_key = _delivery_row_key(code, key)
    try:
        with SessionLocal() as session:
            if get_config(session, row_key, ""):
                return
            set_config(session, row_key, "1")
            # 再记一条人能看懂的日志：哪个结果文件、什么时候发出去的、消息 ID 是多少。
            # 去重键是 sha1 摘要，光看它没法回答「这份文件到底发了没」；
            # 存了 message_id 以后，/交付 还能拿它去 Telegram 实查那条消息还在不在。
            try:
                import time as _time

                set_config(
                    session,
                    f"wash_file:{code}:{row_key.rsplit(':', 1)[-1]}",
                    json.dumps(
                        {
                            "key": key,
                            "ts": _time.time(),
                            "ok": 1,
                            "msg_id": int(msg_id) if msg_id else 0,
                            "chat_id": int(chat_id) if chat_id else 0,
                        },
                        ensure_ascii=False,
                    ),
                )
            except Exception:
                pass
    except Exception:
        # 并发写同一个键时可能撞唯一约束，说明别的任务已经记过了，忽略即可
        pass


def _already_delivered(code: str, key: str) -> bool:
    if key in _delivery_keys(code):
        return True
    try:
        with SessionLocal() as session:
            return bool(get_config(session, _delivery_row_key(code, key), ""))
    except Exception:
        return False


# ---------------- 洗数据进度推送 ----------------
# 每个回传文件插一行 wash_prog:{码}:{hash}，用 COUNT 统计进度。
# 这样并发回传时不需要「读-改-写」计数器，不会丢数。

def _progress_mark_key(code: str, key: str) -> str:
    import hashlib

    return f"wash_prog:{code}:{hashlib.sha1(key.encode('utf-8')).hexdigest()[:16]}"


def _progress_count(code: str) -> int:
    from sqlalchemy import func

    from database import AppConfig

    try:
        with SessionLocal() as session:
            return int(
                session.scalar(
                    select(func.count())
                    .select_from(AppConfig)
                    .where(AppConfig.key.like(f"wash_prog:{code}:%"))
                )
                or 0
            )
    except Exception:
        return 0


def _progress_begin(code: str, total: int, chat_id: int, message_id: int) -> None:
    """登记本批任务的文件总数和进度消息位置。"""
    from database import set_config

    try:
        with SessionLocal() as session:
            set_config(session, f"wash_prog_total:{code}", str(int(total)))
            set_config(session, f"wash_prog_msg:{code}", f"{chat_id}:{message_id}")
    except Exception as e:
        print(f"[wash-progress] 登记进度失败: {e}")


def _progress_mark(code: str, key: str) -> None:
    from database import set_config

    row_key = _progress_mark_key(code, key)
    try:
        with SessionLocal() as session:
            if get_config(session, row_key, ""):
                return
            set_config(session, row_key, "1")
    except Exception:
        pass


async def _progress_tick(bot, code: str) -> None:
    """每回传一个文件刷新一次进度消息。任何异常都不能影响文件交付。"""
    try:
        with SessionLocal() as session:
            total = int(get_config(session, f"wash_prog_total:{code}", "0") or 0)
            meta = get_config(session, f"wash_prog_msg:{code}", "")
            report_meta = get_config(session, f"wash_meta:{code}", "")
        if total <= 0:
            # 升级前提交的老任务没有登记进度，打印一行方便排查
            print(f"[wash-progress] {code} 未登记进度（total={total}, meta={meta!r}）")
            return
        raw_done = _progress_count(code)
        done = min(raw_done, total)
        im_state = im_prewash.load_state(code)
        sources = (im_state or {}).get("sources")
        by_source = isinstance(sources, list)
        waiting_for_android = by_source and not im_state.get("finalized")
        if by_source:
            active = [source for source in sources if source.get("active", True)]
            total = len(active)
            raw_done = sum(bool(source.get("residual_sent")) for source in active)
            done = raw_done
        try:
            expected_results = int(
                (json.loads(report_meta) or {}).get("expected_results") or total
            )
        except Exception:
            expected_results = total
        delivered = _delivered_file_count(code)
        progress_label = "已完成" if by_source else "群端回传"
        waiting_for_outputs = delivered < expected_results
        finished = (
            raw_done >= total
            and not waiting_for_android
            and not waiting_for_outputs
        )
        if waiting_for_android and any(
            not source.get("residual_sent") and im_prewash.source_ready(source)
            for source in active
        ):
            _schedule_im_finalize(bot, code)
        if finished:
            if not by_source:
                _set_report_expected_results(code, delivered)
            _schedule_report(bot, code, delay=0 if by_source else REPORT_QUIET_SECONDS)
        else:
            report_task = _report_tasks.get(code)
            if report_task is not None and not report_task.done():
                report_task.cancel()
        if raw_done >= total and waiting_for_android:
            text = (
                "⏳ <b>洗数据处理中</b>\n\n"
                f"{progress_label}：<b>{done}/{total}</b>\n"
                "结果正在整理，请稍候。"
            )
        elif raw_done >= total and waiting_for_outputs:
            text = (
                "⏳ <b>洗数据正在发送结果</b>\n\n"
                f"已送达：<b>{delivered}/{expected_results}</b> 个文件\n"
                "剩余结果送达后会再发送完成报告。"
            )
        elif finished:
            text = (
                "✅ <b>洗数据已完成</b>\n\n"
                f"{progress_label}：<b>{done}/{total}</b>\n"
                f"已发送结果文件：<b>{delivered}</b> 个。"
            )
        else:
            text = (
                "⏳ <b>洗数据处理中</b>\n\n"
                f"进度：<b>{done}/{total}</b> "
                "请耐心等待。"
            )
        if ":" not in meta or meta == "0:0":
            return
        chat_id_s, msg_id_s = meta.split(":", 1)
        try:
            await bot.edit_message_text(
                chat_id=int(chat_id_s), message_id=int(msg_id_s), text=text
            )
        except Exception as e:
            # 内容没变 / 消息被删 都无所谓，进度只是辅助信息
            print(f"[wash-progress] 编辑失败（不影响交付）：{e}")
        print(f"[wash-progress] {code} 进度 {done}/{total}")
    except Exception as e:
        print(f"[wash-progress] 刷新进度失败: {e}")


# ---------------- 苹果 iMessage 预撞库：结果分别交付 ----------------
# 群洗回来的苹果原样发送；安卓由完整源文件减去洗回苹果后每源文件生成一份。


async def _download_result_phones(bot, doc) -> list:
    """下载群回传文件提取号码（下载失败返回空列表）。"""
    import tempfile

    from services.file_ops import decode_bytes, read_file
    from utils.phone_db import extract_numbers as extract_phones

    workdir = tempfile.mkdtemp(prefix="impre_")
    try:
        file = await bot.get_file(doc.file_id)
        path = os.path.join(workdir, "android_result.txt")
        await bot.download_file(file.file_path, destination=path)
        return await asyncio.to_thread(lambda: extract_phones(decode_bytes(read_file(path))))
    except Exception as e:
        print(f"[im-pre] 下载安卓结果失败：{e}")
        return []
    finally:
        import shutil

        shutil.rmtree(workdir, ignore_errors=True)


_im_finalize_tasks: dict[str, asyncio.Task] = {}
_im_finalize_pending: set[str] = set()
_im_downgrade_tasks: dict[str, set[asyncio.Task]] = {}


def _schedule_im_finalize(bot, code: str) -> None:
    """Wake the worker as soon as another source is ready for delivery."""
    _im_finalize_pending.add(code)
    old = _im_finalize_tasks.get(code)
    if old is None or old.done():
        _im_finalize_tasks[code] = asyncio.create_task(_im_send_ready_sources(bot, code))


async def _send_im_android_residuals(bot, code: str) -> bool:
    state = im_prewash.load_state(code)
    if not state:
        return True
    if im_prewash.already_sent(code) and im_prewash.is_finalized(code):
        return True
    user_id = int(state.get("user") or 0)
    if not user_id:
        return False

    residuals = await asyncio.to_thread(
        im_prewash.build_android_residual_files, code, ready_only=True
    )
    has_pre_wash_sent_list = await asyncio.to_thread(
        im_prewash.has_sent_list, code
    )
    if residuals and not has_pre_wash_sent_list:
        tasks = _im_downgrade_tasks.setdefault(code, set())
        task = asyncio.create_task(_downgrade_residual_files(code, residuals))
        tasks.add(task)

        def forget_task(done: asyncio.Task) -> None:
            tasks.discard(done)
            if not tasks and _im_downgrade_tasks.get(code) is tasks:
                _im_downgrade_tasks.pop(code, None)

        task.add_done_callback(forget_task)
    semaphore = asyncio.Semaphore(3)

    async def _send_one(item: dict) -> bool:
        source_index = int(item["source_index"])
        delivery_key = f"im_android_residual:source:{source_index}"
        if _already_delivered(code, delivery_key):
            im_prewash.mark_source_sent(code, source_index, 0)
            return True
        try:
            async with semaphore:
                ok = await _send_document_retry(
                    bot,
                    user_id,
                    FSInputFile(item["path"], filename=f"{code}_{item['name']}"),
                    f"✅ 你的洗数据已完成！\n结果类型：安卓\n原文件：{html.escape(item['source_name'])}",
                )
            if not ok:
                await _alert_undelivered(bot, item["name"], code, user_id)
                return False
            _remember_delivery(
                code,
                delivery_key,
                msg_id=getattr(ok, "message_id", None),
                chat_id=user_id,
            )
            im_prewash.mark_source_sent(code, source_index, 0)
            if item["no_apple_confirmed"]:
                try:
                    await _settle_wash_result(code, user_id, item["source_name"])
                except Exception as exc:
                    print(f"[wash] 安卓已送达，结算失败 {code}: {exc}")
            print(
                f"[im-pre] {code} 安卓差集已单独发送 {item['name']} "
                f"（{item['total']:,} 个）"
            )
            return True
        except Exception as e:
            print(f"[im-pre] 安卓结果发送失败 {code}/{item['name']}: {e}")
            await _alert_undelivered(bot, item["name"], code, user_id)
            return False

    delivered = await asyncio.gather(*(_send_one(item) for item in residuals))
    if not all(delivered):
        return False
    return True


async def _im_send_ready_sources(bot, code: str) -> None:
    try:
        while code in _im_finalize_pending:
            _im_finalize_pending.discard(code)
            state = im_prewash.load_state(code) or {}
            if not state.get("routing_ready", True) or state.get("finalized"):
                return
            if not await _send_im_android_residuals(bot, code):
                continue
            state = im_prewash.load_state(code) or {}
            active = [s for s in state.get("sources") or [] if s.get("active", True)]
            if active and all(s.get("residual_sent") for s in active):
                im_prewash.mark_sent(code)
                _set_report_expected_results(code, _delivered_file_count(code))
                im_prewash.mark_finalized(code)
                await _progress_tick(bot, code)
                if await asyncio.to_thread(im_prewash.has_sent_list, code):
                    await _reconcile_rejected_apples(code)
                tasks = _im_downgrade_tasks.pop(code, set())
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                await asyncio.to_thread(im_prewash.cleanup_source_payloads, code)
                return
            await _progress_tick(bot, code)
    except Exception as e:
        print(f"[im-pre] 安卓差集生成失败 {code}: {e}")
    finally:
        _im_finalize_tasks.pop(code, None)
        _im_finalize_pending.discard(code)


async def _reconcile_rejected_apples(code: str) -> None:
    """送群苹果 − 群里回来的苹果 = 被否掉的号 → 库里降级成安卓。

    比「等群里单独回一份安卓结果」可靠：群里只回苹果也能算出来。
    """
    try:
        with SessionLocal() as session:
            flag = (get_config(session, "im_prewash_downgrade", "1") or "1").strip().lower()
        if flag in ("0", "false", "off", "no", "关", "关闭"):
            return
        stat = await asyncio.to_thread(im_prewash.reconcile_rejects, code)
        if not stat.get("sent"):
            print(
                f"[im-pre] {code} 对账跳过：没有送群清单"
                "（本单没走预撞库，或送群清单已过期）"
            )
            return
        rejects = stat.get("rejects") or []
        if not rejects:
            print(
                f"[im-pre] {code} 对账：送群 {stat['sent']:,} / 回来 {stat['got']:,}"
                " → 没有被否掉的号，不用降级"
            )
            return
        if not stat.get("got"):
            # 一个苹果都没回来（结果没解析出来/下载失败）：不能把整批都判成“被否”，
            # 那样会把好号全降级。宁可这次不降，等下次再对账。
            print(f"[im-pre] {code} 对账跳过：没有记录到回来的苹果")
            return
        if stat.get("unexpected"):
            # 回来的号里有我们没送过的 → 数据对不上，跳过，别误降级
            print(
                f"[im-pre] {code} 对账跳过：有 {len(stat['unexpected']):,} 个"
                "回来的号不在送群名单里"
            )
            return
        print(
            f"[im-pre] {code} 对账：送群 {stat['sent']:,} / 回来苹果 {stat['got']:,}"
            f" → 被否 {len(rejects):,}"
        )
        res = await asyncio.to_thread(_downgrade_rejected_apples, rejects)
        if res.get("downgraded"):
            print(
                f"[im-lib] {code} 对账降级 {res['downgraded']:,} 个（苹果→安卓）"
            )
        await asyncio.to_thread(im_prewash.clear_rejects, code)
    except Exception as e:
        print(f"[im-pre] 对账降级失败 {code}: {e}")


# ---------------- 洗好的苹果自动入库 ----------------

def _save_apple_library(pairs: list) -> dict:
    """线程里跑：批量入库（内部会批内去重、按需新增/改正、已存在的跳过）。"""
    from database import SessionLocal, bulk_upsert_phone_profiles

    with SessionLocal() as session:
        return bulk_upsert_phone_profiles(session, pairs)


def _downgrade_rejected_apples(phones: list) -> dict:
    """线程里跑：把「本地库说苹果、群里判成不是苹果」的号降级成安卓。"""
    from database import SessionLocal, downgrade_phone_profiles

    with SessionLocal() as session:
        return downgrade_phone_profiles(session, phones)


def _downgrade_phone_files(paths: list[str]) -> dict:
    """降级文件中的号码，按小批读写，避免大任务把几百万号码装进内存。"""
    from database import SessionLocal, downgrade_phone_profiles

    checked = 0
    downgraded = 0
    with SessionLocal() as session:
        for path in paths:
            batch = []
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    phone = line.strip()
                    if not phone:
                        continue
                    batch.append(phone)
                    if len(batch) >= 5000:
                        stat = downgrade_phone_profiles(session, batch)
                        checked += stat.get("checked", 0)
                        downgraded += stat.get("downgraded", 0)
                        batch.clear()
                if batch:
                    stat = downgrade_phone_profiles(session, batch)
                    checked += stat.get("checked", 0)
                    downgraded += stat.get("downgraded", 0)
    return {"checked": checked, "downgraded": downgraded}


async def _downgrade_residual_files(code: str, residuals: list[dict]) -> None:
    """在未启用预撞库时，按「源文件减去洗回苹果」结果独立执行自动降级。"""
    try:
        if not _im_downgrade_on():
            return
        paths = [item["path"] for item in residuals]
        stat = await asyncio.to_thread(_downgrade_phone_files, paths)
        print(
            f"[im-lib] {code} 按安卓结果自动降级：检查 {stat['checked']:,} 个，"
            f"苹果→安卓 {stat['downgraded']:,} 个"
        )
    except Exception as e:
        print(f"[im-lib] {code} 按安卓结果自动降级失败：{e}")


async def _remember_rejected_apples(phones: list, code: str) -> None:
    """群里洗完不是苹果的那批号：库里从「苹果」改成「安卓」。

    不做的话，这 7000 个号下次还会被当苹果送群洗，白花钱。
    只改状态不删行：以后要是又被洗成苹果，upsert 会自动改回来。
    """
    if not phones:
        return
    try:
        with SessionLocal() as session:
            flag = (get_config(session, "im_prewash_downgrade", "1") or "1").strip().lower()
        if flag in ("0", "false", "off", "no", "关", "关闭"):
            return
        stat = await asyncio.to_thread(_downgrade_rejected_apples, phones)
        print(
            f"[im-lib] {code} 群里判定不是苹果 {stat.get('checked', 0):,} 个，"
            f"库里降级 {stat.get('downgraded', 0):,} 个（苹果→安卓）"
        )
    except Exception as e:
        print(f"[im-lib] 降级号码失败（不影响交付）：{e}")


async def _remember_washed_apples(bot, doc, code: str, phones: list | None = None) -> None:
    """把群里判定成「苹果」的号码自动写进本地号码库。

    这是最准的撞库数据：洗一遍就多一批，下次别人送来同样的号，
    本地撞库直接命中（预撞库能命中、群洗就少花钱）。
    只认「苹果 iMessage」的任务 —— 支付宝/微信那些洗出来的也是手机号，
    但那是别家业务的结果，不能当苹果号入库。

    入库时**先去重**：这批里的重复号只算一次；库里已经是苹果的直接跳过、
    不重写也不刷新时间（同一个号洗多少遍，库里也只有一行）。
    """
    with SessionLocal() as session:
        meta_raw = get_config(session, f"wash_meta:{code}", "")
        flag = (get_config(session, "im_autosave", "1") or "1").strip().lower()
    if flag in ("0", "false", "off", "no", "关", "关闭"):
        return
    service = ""
    try:
        service = str((json.loads(meta_raw) or {}).get("service") or "")
    except Exception:
        service = ""
    if "苹果" not in service:
        return

    if phones is None:
        phones = await _download_result_phones(bot, doc)
    if not phones:
        return
    pairs = [(p, "苹果") for p in dict.fromkeys(phones) if p]
    try:
        stat = await asyncio.to_thread(_save_apple_library, pairs)
        print(
            f"[im-lib] {code} 洗好的苹果入库：去重后 {stat['total']:,} 个，"
            f"新增 {stat['new']:,} / 改正 {stat['updated']:,} / "
            f"已在库里跳过 {stat['skipped']:,}"
        )
        if stat["new"] or stat["updated"]:
            # 库变了：预撞库缓存失效，不然下次提交还在用旧的数量
            from services import im_prewash

            im_prewash.invalidate_library_cache()
            _invalidate_profile_total()
    except Exception as e:
        print(f"[im-lib] 苹果入库失败（不影响交付）：{e}")


# ---------------- 洗数据结果统计报告 ----------------

def _report_begin(
    code: str,
    files: int,
    lines: int,
    phones: int,
    cost: float,
    service: str = "",
    expected_results: int = 0,
) -> None:
    """提交时先记下本批的输入数据，等全部回传后算报告。"""
    import time as _time

    from database import set_config

    try:
        with SessionLocal() as session:
            set_config(
                session,
                f"wash_meta:{code}",
                json.dumps(
                    {
                        "files": int(files),
                        "lines": int(lines),
                        "phones": int(phones),
                        "cost": float(cost),
                        "service": service or "",
                        "expected_results": int(expected_results or files),
                        "ts": _time.time(),
                    },
                    ensure_ascii=False,
                ),
            )
    except Exception as e:
        print(f"[wash-report] 登记报告数据失败: {e}")


def _set_report_expected_results(code: str, count: int) -> None:
    """Once final Android files are sent, freeze the actual delivery target."""
    from database import get_config, set_config

    try:
        with SessionLocal() as session:
            raw = get_config(session, f"wash_meta:{code}", "")
            meta = json.loads(raw) if raw else {}
            if not isinstance(meta, dict) or not meta:
                return
            meta["expected_results"] = max(0, int(count))
            meta["completed_ts"] = time.time()
            set_config(
                session,
                f"wash_meta:{code}",
                json.dumps(meta, ensure_ascii=False),
            )
    except Exception as e:
        print(f"[wash-report] 更新结果文件数失败 {code}: {e}")


def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} 分 {sec} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


_report_sent: set[str] = set()
_report_tasks: dict[str, asyncio.Task] = {}

# 服务会分批回传苹果和安卓文件；留出 60 秒静默窗口，避免报告插在结果中间。
REPORT_QUIET_SECONDS = 60


def _schedule_report(bot, code: str, delay: int = REPORT_QUIET_SECONDS) -> None:
    """安排一次报告：期间每来一个新结果就重新计时。"""
    old = _report_tasks.get(code)
    if old is not None and not old.done():
        if delay == 0:
            return
        old.cancel()
    if code not in _report_sent:
        _report_tasks[code] = asyncio.create_task(_report_after_quiet(bot, code, delay))


async def _report_after_quiet(bot, code: str, delay: int = REPORT_QUIET_SECONDS) -> None:
    me = asyncio.current_task()
    try:
        if delay:
            await asyncio.sleep(delay)
        await _maybe_send_report(bot, code)
    finally:
        if _report_tasks.get(code) is me:
            _report_tasks.pop(code, None)


async def _maybe_send_report(bot, code: str) -> None:
    """安静期满后发一份统计报告，每个任务只发一次。"""
    import time as _time

    if code in _report_sent:
        return
    try:
        with SessionLocal() as session:
            total = int(get_config(session, f"wash_prog_total:{code}", "0") or 0)
            raw = get_config(session, f"wash_meta:{code}", "")
            user_id_str = get_config(session, f"wash_code:{code}", "")
        im_state = im_prewash.load_state(code) or {}
        by_source = isinstance(im_state.get("sources"), list)
        if total <= 0 or (by_source and not im_state.get("finalized")):
            return
        if not by_source and _progress_count(code) < total:
            return

        meta = json.loads(raw) if raw else {}
        if not meta or not user_id_str:
            return
        user_id = int(user_id_str.split(":")[0])

        delivered = _delivered_file_count(code)
        expected_results = int(meta.get("expected_results") or total)
        if delivered < expected_results:
            return
        if (
            not by_source and "苹果" in str(meta.get("service") or "")
            and await asyncio.to_thread(im_prewash.has_sent_list, code)
        ):
            await _reconcile_rejected_apples(code)
        completed_ts = float(meta.get("completed_ts") or _time.time())
        elapsed = completed_ts - float(meta.get("ts") or completed_ts)
        lines = int(meta.get("lines") or 0)
        speed = (lines / elapsed) if elapsed > 0 else 0

        text = (
            f"📊 <b>洗数据完成报告</b>\n"
            f"任务编号：<code>{html.escape(code)}</code>\n"
            + (
                f"数据类型：{html.escape(str(meta.get('service') or ''))}\n"
                if meta.get("service")
                else ""
            )
            + "────────────\n"
            f"提交文件　{int(meta.get('files') or 0)} 个\n"
            f"提交行数　{lines:,} 行\n"
            f"号码总数　{int(meta.get('phones') or 0):,} 个\n"
            f"结果文件　{delivered} 个（全部送达）\n"
            "────────────\n"
            f"耗时　　　{_fmt_duration(elapsed)}\n"
            f"费用　　　¥{float(meta.get('cost') or 0):.4f}\n"
            f"平均速度　{speed:.0f} 行/秒"
        )
        await bot.send_message(user_id, text, parse_mode="HTML")
        _report_sent.add(code)
        print(f"[wash-report] 已发送报告 {code}（{lines} 行 / {elapsed:.0f} 秒）")
    except Exception as e:
        print(f"[wash-report] 发送报告失败: {e}")


def _delivered_file_count(code: str) -> int:
    """Count result documents actually sent to the user, not intermediate group files."""
    from database import AppConfig

    try:
        with SessionLocal() as session:
            values = list(
                session.scalars(
                    select(AppConfig.value).where(
                        AppConfig.key.like(f"wash_file:{code}:%")
                    )
                )
            )
        count = 0
        for raw in values:
            try:
                item = json.loads(raw or "{}")
                if int(item.get("msg_id") or 0) > 0:
                    count += 1
            except Exception:
                continue
        return count
    except Exception as e:
        print(f"[wash-report] 读取实际送达文件数失败 {code}: {e}")
        return 0


_last_undelivered_alert = 0.0


async def _alert_undelivered(bot, filename: str, code: str, user_id: int) -> None:
    """结果文件没能送达用户时私聊管理员（10 分钟节流），避免文件静默丢失。"""
    global _last_undelivered_alert
    import time as _time
    now = _time.time()
    if now - _last_undelivered_alert < 600:
        return
    _last_undelivered_alert = now
    admin_ids = set(settings.ADMIN_IDS) | set(settings.SUPER_ADMIN_IDS)
    text = (
        "⚠️ <b>洗数据结果没能发给用户</b>\n\n"
        f"用户：<code>{user_id}</code>\n"
        f"文件：<code>{html.escape(filename)}</code>\n"
        f"随机码：<code>{html.escape(code)}</code>\n\n"
        "文件仍在洗数据群里，请手动转发给该用户；\n"
        "本次没有结算扣费，48 小时未回传会自动按比例退款。"
    )
    for admin_id in admin_ids:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            pass


async def _settle_wash_result(
    random_code: str, user_id: int, original_name: str
) -> tuple:
    """回传成功后记账：批量任务每收到一份结算一份，全部回传才结清。

    返回 (结算金额, 结算行数, 是否已结清)。只在文件真正送达用户后调用，
    保证「没送达就不扣钱」。

    用按用户串行锁包住「读 pending → 扣一份 → 写回」：
    批量结果文件是同时到达的，不加锁会两个 handler 读到同一份列表，
    导致同一份结算两次、另一份永远不结算。
    """
    from utils.helpers import user_lock

    async with user_lock(user_id):
        return _settle_wash_result_locked(random_code, user_id, original_name)


def _settle_wash_result_locked(
    random_code: str, user_id: int, original_name: str
) -> tuple:
    with SessionLocal() as session:
        pending = get_config(session, f"wash_pending:{random_code}", "")
    if not pending:
        return (0.0, 0, True)

    parts = pending.split(":", 4)
    if len(parts) < 3:
        return (0.0, 0, True)
    line_count = int(parts[1])
    cost = float(parts[2])
    file_map = None
    if len(parts) >= 5:
        try:
            file_map = json.loads(parts[4])
        except Exception:
            file_map = None

    settle_cost = cost
    settle_lines = line_count
    done = True
    if file_map and file_map.get("done"):
        # 这个任务已经结清过（补发扫描可能还会命中它），不再重复扣费
        return (0.0, 0, True)
    if file_map and file_map.get("files"):
        rem = list(file_map["files"])
        charged = float(file_map.get("charged", 0.0))
        share = rem.pop(0)
        if rem:
            settle_cost = round(cost * share / line_count, 4) if line_count else 0.0
            settle_lines = share
            file_map["files"] = rem
            file_map["charged"] = round(charged + settle_cost, 4)
            done = False
        else:
            # 最后一个结果：把剩余金额一次结清，避免四舍五入差额
            settle_cost = round(cost - charged, 4)
            settle_lines = share

    if settle_cost > 0:
        with SessionLocal() as session:
            session.add(
                WashOrder(
                    user_id=user_id,
                    filename=original_name,
                    row_count=settle_lines,
                    cost=settle_cost,
                    type="deduct",
                )
            )
            session.commit()

    # 结清后不删记录，改成 done 标记：补发扫描在窗口内还能认出这个随机码，
    # 「刚结清那一刻没发出去的结果文件」才补得回来；到期由 TTL 统一清理。
    with SessionLocal() as session:
        from database import delete_config, set_config
        if done:
            if file_map is not None:
                file_map["files"] = []
                file_map["charged"] = cost
                file_map["done"] = 1
                set_config(
                    session,
                    f"wash_pending:{random_code}",
                    f"{user_id}:{line_count}:{cost}:{parts[3]}:"
                    f"{json.dumps(file_map, ensure_ascii=False)}",
                )
            else:
                delete_config(session, f"wash_pending:{random_code}")
        elif file_map is not None:
            set_config(
                session,
                f"wash_pending:{random_code}",
                f"{user_id}:{line_count}:{cost}:{parts[3]}:"
                f"{json.dumps(file_map, ensure_ascii=False)}",
            )
    return (settle_cost, settle_lines, done)


def wash_main_kb(balance: float, resume: bool = False) -> InlineKeyboardBuilder:
    b = InlineKeyboardBuilder()
    b.button(text="💳 充值洗数据", callback_data="wash:recharge")
    b.button(text="📤 上传文件洗数据", callback_data="wash:upload")
    b.button(text="📂 我的历史订单", callback_data="wash:history:0")
    if resume:
        b.button(text="▶️ 继续确认订单", callback_data="wash:resume")
    b.button(text="🔙 返回主菜单", callback_data="menu:home")
    b.adjust(1)
    return b.as_markup()


def wash_recharge_kb(resume: bool = False) -> InlineKeyboardBuilder:
    b = InlineKeyboardBuilder()
    b.button(text="10 USDT", callback_data="wash:recharge:10")
    b.button(text="50 USDT", callback_data="wash:recharge:50")
    b.button(text="100 USDT", callback_data="wash:recharge:100")
    b.button(text="✏️ 自定义金额", callback_data="wash:recharge_custom")
    # OKPay 收款（配了商户号才显示）
    okpay_ready = False
    try:
        from utils.okaypay_client import is_configured as _okpay_ready
        okpay_ready = _okpay_ready()
    except Exception:
        okpay_ready = False
    if okpay_ready:
        b.button(text="🔵 OKPay 充值", callback_data="okpay:topup")
        b.button(text="🔙 返回", callback_data="wash:resume" if resume else "menu:wash")
        b.adjust(3, 1, 1, 1)
        return b.as_markup()
    b.button(text="🔙 返回", callback_data="wash:resume" if resume else "menu:wash")
    b.adjust(3, 1, 1)
    return b.as_markup()


def _wash_history_list(orders, page=0, search=""):
    size = 8
    page = min(page, max(0, (len(orders) - 1) // size))
    kb = InlineKeyboardBuilder()
    lines = ["📂 <b>我的历史订单</b> · 最近 30 天", ""]
    if not orders:
        lines.append("没有找到订单。" if search else "暂无历史订单。")
    for order in orders[page * size:(page + 1) * size]:
        name = order["names"][0] if order["names"] else order["code"]
        kb.button(
            text=f"{wash_history.display_date(order['ts'])[5:]} · {name[:32]}",
            callback_data=f"wash:histopen:{order['code']}",
        )
    kb.adjust(1)
    nav = []
    if not search:
        if page > 0:
            nav.append(InlineKeyboardButton(text="上一页", callback_data=f"wash:history:{page - 1}"))
        if (page + 1) * size < len(orders):
            nav.append(InlineKeyboardButton(text="下一页", callback_data=f"wash:history:{page + 1}"))
    if nav:
        kb.row(*nav)
    if search and len(orders) > size:
        lines.append(f"找到 {len(orders)} 单，先显示最近 {size} 单。可用更具体的关键词。")
    lines.append("发送 <code>/洗数据订单 文件名</code> 或 <code>/洗数据订单 2026-12-21</code> 查找。")
    kb.row(InlineKeyboardButton(text="🔙 洗数据", callback_data="menu:wash"))
    return "\n".join(lines), kb.as_markup()


@router.callback_query(F.data.regexp(r"^wash:history:[0-9]+$"))
async def wash_history_page(cq: CallbackQuery):
    if not cq.message or cq.message.chat.id != cq.from_user.id:
        await cq.answer("请在机器人私聊中查看历史订单。", show_alert=True)
        return
    await cq.answer()
    orders = await asyncio.to_thread(wash_history.recent, cq.from_user.id)
    page = int(cq.data.rsplit(":", 1)[-1])
    text, markup = _wash_history_list(orders, page)
    await _edit_or_answer(cq, text, reply_markup=markup)


@router.message(Command("洗数据订单", "wash_history"), F.chat.type == "private")
async def wash_history_search(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    search = parts[1] if len(parts) > 1 else ""
    orders = await asyncio.to_thread(wash_history.recent, message.from_user.id, search)
    text, markup = _wash_history_list(orders, search=search)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.regexp(r"^wash:histopen:[a-zA-Z0-9]{7}$"))
async def wash_history_open(cq: CallbackQuery):
    if not cq.message or cq.message.chat.id != cq.from_user.id:
        await cq.answer("请在机器人私聊中查看历史订单。", show_alert=True)
        return
    code = cq.data.rsplit(":", 1)[-1]
    order = await asyncio.to_thread(wash_history.details, cq.from_user.id, code)
    if not order:
        await cq.answer("订单不存在或已超过保留期。", show_alert=True)
        return
    await cq.answer()
    lines = [
        f"<b>{html.escape(order['service'])} · {code}</b>",
        f"提交时间 {wash_history.display_date(order['ts'])}",
    ]
    if order["lines"] is not None:
        unit = "个号码" if order["service"] == "苹果 iM 撞库" else "行"
        lines.append(f"提交数量 {int(order['lines']):,} {unit}")
    if order["cost"] is not None:
        lines.append(f"提交时费用 ¥{float(order['cost']):.4f}")
    if order["names"]:
        lines.extend(("", "<b>原文件</b>"))
        lines.extend(f"· {html.escape(name[:80])}" for name in order["names"][:WASH_MAX_FILES])
    kb = InlineKeyboardBuilder()
    kb.button(text="🔙 历史订单", callback_data="wash:history:0")
    kb.adjust(1)
    await _edit_or_answer(cq, "\n".join(lines), reply_markup=kb.as_markup())


def _tier_price_text(prices: list) -> str:
    """把阶梯价渲染成多行文本（苹果 iMessage 专用）。"""
    lines = []
    for i, p in enumerate(prices):
        min_rows = int(p["min_rows"])
        if i + 1 < len(prices):
            max_rows = int(prices[i + 1]["min_rows"]) - 1
            lines.append(
                f"  {min_rows:,} ~ {max_rows:,} 行：¥{p['price_per_row']:.4f}/行"
            )
        else:
            lines.append(f"  {min_rows:,} 行以上：¥{p['price_per_row']:.4f}/行")
    return "\n".join(lines)


@router.callback_query(F.data == "menu:wash")
async def menu_wash(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    with SessionLocal() as session:
        balance = get_wash_balance(session, cq.from_user.id)
        svc_prices = get_wash_svc_prices(session)

    # 各类型单价（元/万行）；苹果 iMessage 的价格点进去才看
    svc_items = []
    for code, label, default in WASH_SERVICES:
        if code == "im":
            continue
        price = float(svc_prices.get(code, default) or 0)
        if price <= 0:
            continue
        svc_items.append(f"{label} W{price:g}")
    svc_lines = [
        "  " + " · ".join(svc_items[i : i + 2])
        for i in range(0, len(svc_items), 2)
    ]
    svc_text = "\n".join(svc_lines)

    await cq.message.edit_text(
        "🧼 <b>洗数据</b>\n\n"
        f"当前余额：<b>¥{balance:.4f} 元</b>\n"
        "────────────\n"
        "<b>各类型单价（元/万行）：</b>\n"
        f"{svc_text}\n"
        "（🍎 苹果 iMessage 按行数阶梯计价，选类型后可看）\n\n"
        "确认提交前可以核对费用和余额。",
        reply_markup=wash_main_kb(balance, bool((await state.get_data()).get("wash_quote"))),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "wash:recharge")
async def wash_recharge(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    with SessionLocal() as session:
        rate = await get_usdt_rate_async(session)
    await cq.message.edit_text(
        "💳 <b>充值洗数据余额</b>\n\n"
        f"当前汇率：1 USDT = {rate} 元人民币\n\n"
        "选择充值金额（USDT）：\n"
        "支付方式：@dlqb 钱包 USDT\n"
        "充值后自动换算成人民币余额。",
        reply_markup=wash_recharge_kb(bool((await state.get_data()).get("wash_quote"))),
    )


@router.callback_query(F.data == "wash:recharge_custom")
async def wash_recharge_custom(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    markup = cancel_kb()
    if (await state.get_data()).get("wash_quote"):
        kb = InlineKeyboardBuilder()
        kb.button(text="🔙 返回订单", callback_data="wash:resume")
        markup = kb.as_markup()
    await cq.message.edit_text(
        "✏️ <b>自定义充值金额</b>\n\n"
        "请输入要充值的 USDT 金额（至少 5 USDT）：",
        reply_markup=markup,
    )
    await state.set_state(WashStates.waiting_custom_amount)


@router.message(WashStates.waiting_custom_amount, F.text)
async def wash_recharge_custom_amount(message: Message, state: FSMContext):
    try:
        amount = float(message.text.strip())
    except Exception:
        await message.answer("金额格式错误，请输入数字，例如：10")
        return

    if not math.isfinite(amount) or amount < 5:
        await message.answer("最少充值 5 USDT，请重新输入：")
        return

    if (await state.get_data()).get("wash_quote"):
        await state.set_state(WashStates.reviewing)
    else:
        await cleanup_state(state)

    # 创建订单
    client = get_client()
    if not client:
        await message.answer("支付系统未配置，请联系管理员。")
        return

    try:
        order_id = f"wash_{uuid.uuid4().hex[:16]}"
        user_id = message.from_user.id

        # 同步 HTTP 丢线程池，避免卡住事件循环
        result = await asyncio.to_thread(
            client.call,
            "/merchant/payLink",
            {
                "amount": amount,
                "coin": "usdt",
                "userOrder": order_id,
                "name": f"洗数据充值${amount}",
            },
        )
    except Exception as e:
        await message.answer(f"创建订单失败: {str(e)[:100]}")
        return

    if not result.get("ok"):
        await message.answer(f"创建订单失败: {result.get('msg', '未知错误')}")
        return

    pay_data = result["data"]
    pay_url = pay_data.get("pay_url", "")

    # 订单落库：保证「我已支付」查询时只能到账一次（幂等）
    with SessionLocal() as session:
        session.add(
            PaymentOrder(
                order_id=order_id,
                user_id=user_id,
                days=0,
                amount=str(amount),
                coin="usdt",
                status="pending",
                pay_url=pay_url,
            )
        )
        session.commit()

    # 新订单落库：叫醒支付扫描（没有单时循环是睡着的，不能等轮询）
    from utils.payment_wake import wake_payment_loop

    wake_payment_loop()

    kb = InlineKeyboardBuilder()
    kb.button(text="💳 去支付", url=pay_url)
    kb.button(text="✅ 我已支付，查询状态", callback_data=f"wash:check:{order_id}")
    kb.button(text="🔙 返回", callback_data="wash:recharge")
    kb.adjust(1)

    await message.answer(
        f"🧼 <b>洗数据充值订单</b>\n\n"
        f"充值金额：${amount} USDT\n"
        f"订单号：{order_id}\n\n"
        "────────────\n"
        "点击「去支付」完成付款，付款后点击「我已完成支付」。",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("wash:recharge:"))
async def wash_create_order(cq: CallbackQuery):
    await cq.answer()
    try:
        amount = float(cq.data.split(":")[2])
    except Exception as e:
        await cq.answer(f"参数错误: {e}", show_alert=True)
        return

    # 金额来自按钮回调，客户端可以伪造：服务端只接受合理区间，
    # 防止 0 元 / 负数 / 天价订单污染渠道订单表
    if not (MIN_RECHARGE <= amount <= MAX_RECHARGE):
        await cq.answer(
            f"⚠️ 充值金额需在 {MIN_RECHARGE:g} ~ {MAX_RECHARGE:g} USDT 之间",
            show_alert=True,
        )
        return

    try:
        client = get_client()
    except Exception as e:
        await cq.answer(f"支付系统初始化失败: {e}", show_alert=True)
        return

    if not client:
        await cq.answer("支付系统未配置，请联系管理员。", show_alert=True)
        return

    try:
        order_id = f"wash_{uuid.uuid4().hex[:16]}"
        user_id = cq.from_user.id

        # 同步 HTTP 丢线程池，避免卡住事件循环
        result = await asyncio.to_thread(
            client.call,
            "/merchant/payLink",
            {
                "amount": amount,
                "coin": "usdt",
                "userOrder": order_id,
                "name": f"洗数据充值${amount}",
            },
        )
    except Exception as e:
        await cq.answer(f"创建订单失败: {str(e)[:100]}", show_alert=True)
        return

    if not result.get("ok"):
        await cq.answer(f"创建订单失败: {result.get('msg', '未知错误')}", show_alert=True)
        return

    pay_data = result["data"]
    pay_url = pay_data.get("pay_url", "")

    # 订单落库：保证「我已支付」查询时只能到账一次（幂等）
    with SessionLocal() as session:
        session.add(
            PaymentOrder(
                order_id=order_id,
                user_id=user_id,
                days=0,
                amount=str(amount),
                coin="usdt",
                status="pending",
                pay_url=pay_url,
            )
        )
        session.commit()

    # 新订单落库：叫醒支付扫描（没有单时循环是睡着的，不能等轮询）
    from utils.payment_wake import wake_payment_loop

    wake_payment_loop()

    kb = InlineKeyboardBuilder()
    kb.button(text="💳 去支付", url=pay_url)
    kb.button(text="✅ 我已支付，查询状态", callback_data=f"wash:check:{order_id}")
    kb.button(text="🔙 返回", callback_data="wash:recharge")
    kb.adjust(1)

    await cq.message.edit_text(
        f"🧼 <b>洗数据充值订单</b>\n\n"
        f"充值金额：${amount} USDT\n"
        f"订单号：{order_id}\n\n"
        "────────────\n"
        "点击「去支付」完成付款，付款后点击「我已完成支付」。",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data.startswith("wash:check:"))
async def wash_check_order(cq: CallbackQuery, state: FSMContext):
    order_id = cq.data.split(":")[2]

    client = get_client()
    if not client:
        await cq.answer("支付系统未配置。", show_alert=True)
        return

    with SessionLocal() as session:
        order = session.scalar(
            select(PaymentOrder).where(PaymentOrder.order_id == order_id)
        )
        if order is None:
            await cq.answer("订单不存在。", show_alert=True)
            return
        if order.user_id != cq.from_user.id:
            await cq.answer("这不是你的订单。", show_alert=True)
            return
        if order.status == "paid":
            # 幂等：已到账的订单无论点多少次都不再加余额
            await cq.answer("✅ 该订单已到账，请勿重复点击。", show_alert=True)
            if (await state.get_data()).get("wash_quote"):
                await cq.message.answer("可以继续确认洗数据订单。", reply_markup=wash_main_kb(0, True))
            return

    # 同步 HTTP 丢线程池，避免卡住事件循环
    result = await asyncio.to_thread(
        client.call, "/merchant/checkDeposit", {"userOrder": order_id}
    )
    if not result.get("ok"):
        await cq.answer("查询失败，请稍后再试。", show_alert=True)
        return

    data = result.get("data", {})
    statusText = data.get("statusText", "")
    amount = float(data.get("amount", 0) or 0)

    if statusText != "paid":
        statusTextCN = data.get("statusTextCN", "")
        await cq.answer(f"当前状态：{statusTextCN}，请完成支付后再查询。", show_alert=True)
        return

    # 支付成功：行锁 + 二次确认，与自动到账扫描互斥，防止同一订单被重复入账
    with SessionLocal() as session:
        locked = session.scalar(
            select(PaymentOrder)
            .where(PaymentOrder.order_id == order_id)
            .with_for_update()
        )
        if locked is None or locked.status == "paid":
            await cq.answer("该订单已到账。", show_alert=True)
            return
        locked.status = "paid"
        locked.txid = data.get("txid", locked.txid)

        rate = await get_usdt_rate_async(session)
        rmb_amount = amount * rate
        add_wash_balance(session, cq.from_user.id, rmb_amount)
        balance = get_wash_balance(session, cq.from_user.id)
        # 记录充值账单
        session.add(
            WashOrder(
                user_id=cq.from_user.id,
                filename=f"充值 ${amount} USDT",
                row_count=0,
                cost=rmb_amount,
                type="recharge",
            )
        )
        session.commit()

    await cq.answer("✅ 充值成功！", show_alert=True)
    await cq.message.edit_text(
        f"✅ <b>充值成功</b>\n\n"
        f"充值金额：${amount} USDT\n"
        f"换算汇率：1 USDT = {rate} 元\n"
        f"到账余额：¥{rmb_amount:.4f} 元\n"
        f"当前余额：¥{balance:.4f} 元",
        reply_markup=wash_main_kb(balance, bool((await state.get_data()).get("wash_quote"))),
    )


# 一次洗数据任务最多收集的文件数（防止消息刷屏与发送限流）
WASH_MAX_FILES = 20

# 同一批文件的到达间隔很短（媒体组会几乎同时推送），
# 渲染时先等一下把这一批合并成一次编辑，避免疯狂编辑/触发限流
_UPLOAD_RENDER_DELAY = 0.8

# 每个用户一条上传会话：lock 串行化「追加文件 + 写状态」，
# dirty/task 保证同一时间只有一个渲染循环。
# aiogram 默认把每个 update 丢进独立 task 并发处理，
# 所以 8 个文件是 8 个 task 同时跑，光看 state 里的 status_msg_id 挡不住并发。
_UPLOAD_SESSIONS: dict = {}
_UPLOAD_SESSION_MAX = 500


def _upload_session(user_id: int) -> dict:
    sess = _UPLOAD_SESSIONS.get(user_id)
    if sess is None:
        if len(_UPLOAD_SESSIONS) >= _UPLOAD_SESSION_MAX:
            # 淘汰空闲会话，避免长期运行后字典无限增长
            for uid in [u for u, s in _UPLOAD_SESSIONS.items()
                        if s["task"] is None and not s.get("downloads") and not s["lock"].locked()]:
                _UPLOAD_SESSIONS.pop(uid, None)
                if len(_UPLOAD_SESSIONS) < _UPLOAD_SESSION_MAX:
                    break
        sess = {"lock": asyncio.Lock(), "dirty": False, "task": None}
        _UPLOAD_SESSIONS[user_id] = sess
    return sess


def wash_service_kb(prices: dict | None = None) -> InlineKeyboardMarkup:
    """洗数据类型选择键盘（两列，取消单独一行）。

    价格直接写在按钮上，例如「💙 支付宝 · W50」；
    苹果 iMessage 的单价是阶梯价，按钮上不显示，点进去才看得到。
    """
    prices = prices or {}
    b = InlineKeyboardBuilder()
    for code, label, default in WASH_SERVICES:
        price = float(prices.get(code, default) or 0)
        text = f"{label} · W{price:g}" if price > 0 else label
        b.button(text=text, callback_data=f"wash:svc:{code}")
    b.adjust(2)
    rows = b.export()
    rows.append([InlineKeyboardButton(text="🔙 返回文件清单", callback_data="wash:files")])
    rows.append([InlineKeyboardButton(text="❌ 取消", callback_data="cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def wash_upload_kb(files=()) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for idx, item in enumerate(files, 1):
        file_id = item.get("upload_id")
        if file_id:
            b.button(text=f"移除 {idx}. {item['name'][:24]}", callback_data=f"wash:remove:{file_id}")
    b.button(text="🚀 开始洗数据", callback_data="wash:submit")
    b.button(text="❌ 取消", callback_data="cancel")
    b.adjust(*([2] * (len(files) // 2)), *([1] if len(files) % 2 else []), 1, 1)
    return b.as_markup()


def _upload_status_text(files: list, total: int, cost: float, downloads: int = 0) -> str:
    """上传状态文本：文件清单 + 总行数 + 当前单价 + 预估费用。"""
    per = cost / total if total else 0
    shown = "\n".join(
        f"{idx}. {html.escape(f['name'][:65])}（{f['lines']:,} 行）"
        for idx, f in enumerate(files, 1)
    )
    pending = f" · 正在接收 <b>{downloads}</b> 份" if downloads else ""
    return (
        f"📥 已收到 <b>{len(files)}</b> 个文件，共 <b>{total:,}</b> 行{pending}\n"
        f"{shown}\n\n"
        f"苹果阶梯价估算：¥{per:.6f}/行 · 约 ¥{cost:.4f}\n"
        "（其它类型的单价见下一步的按钮，以所选类型为准）\n\n"
        "继续发文件，或点「🚀 开始洗数据」。\n"
        f"（只收 TXT，一次最多 {WASH_MAX_FILES} 个）"
    )


def _edit_gone(err: Exception) -> bool:
    """判断这次编辑失败是不是「消息已经不能改了」，只有这种情况才需要重发一条。"""
    text = str(err).lower()
    if "not modified" in text:  # 内容没变化，不是错误
        return False
    return any(
        key in text
        for key in (
            "message to edit not found",
            "message_id_invalid",
            "message can't be edited",
            "message cannot be edited",
            "message identifier is not specified",
            "topic_deleted",
        )
    )


async def _render_upload_status(bot: Bot, state: FSMContext, chat_id: int, user_id: int) -> None:
    """请求刷新上传状态；同一批更新会合并成一次编辑。"""
    sess = _upload_session(user_id)
    sess["dirty"] = True
    task = sess.get("task")
    if task is not None and not task.done():
        return
    sess["task"] = asyncio.create_task(_upload_render_loop(bot, state, chat_id, user_id))


async def _upload_render_loop(bot: Bot, state: FSMContext, chat_id: int, user_id: int) -> None:
    """唯一的渲染循环：编辑同一条状态消息，绝不新建。"""
    sess = _upload_session(user_id)
    try:
        while sess["dirty"]:
            sess["dirty"] = False
            await asyncio.sleep(_UPLOAD_RENDER_DELAY)  # 等这一批文件都到齐
            if await state.get_state() != WashStates.waiting_file.state:
                return
            data = await state.get_data()
            files = list(data.get("files") or [])
            total = sum(f["lines"] for f in files)
            with SessionLocal() as session:
                cost = calc_wash_cost(session, total)
            text = _upload_status_text(files, total, cost, sess.get("downloads", 0))

            status_id = data.get("status_msg_id")
            rendered = False
            if status_id:
                try:
                    await bot.edit_message_text(
                        text, chat_id=int(data.get("status_chat_id") or chat_id),
                        message_id=int(status_id),
                        reply_markup=wash_upload_kb(files), parse_mode="HTML",
                    )
                    rendered = True
                except Exception as e:
                    rendered = not _edit_gone(e)
                    if not rendered:
                        print(f"[wash-upload] status message not editable, sending a new one: {e}")
            if not rendered:
                sent = await bot.send_message(
                    chat_id, text, reply_markup=wash_upload_kb(files), parse_mode="HTML"
                )
                await state.update_data(status_msg_id=sent.message_id, status_chat_id=chat_id)
    except Exception as e:
        print(f"[wash-upload] render loop failed: {e}")
    finally:
        sess["task"] = None
        if sess["dirty"]:
            # 渲染期间又来了新文件，继续一轮
            await _render_upload_status(bot, state, chat_id, user_id)


async def _stop_upload_render(user_id: int) -> None:
    """结束上传状态渲染循环，避免和「提交」抢同一条消息。"""
    sess = _UPLOAD_SESSIONS.get(user_id)
    if not sess:
        return
    sess["dirty"] = False
    task = sess.get("task")
    if task is not None and not task.done():
        # 直接取消刷新任务，最多等 0.5 秒：不能让「开始洗数据」卡在这里
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=0.5)
        except asyncio.CancelledError:
            if not task.cancelled():
                raise
        except Exception:
            pass


async def _edit_or_answer(cq: CallbackQuery, text: str, reply_markup=None) -> None:
    """优先把结果写回点按钮的那条消息，改不动再发新消息。"""
    try:
        await cq.message.edit_text(text, reply_markup=reply_markup)
    except Exception:
        try:
            await cq.message.answer(text, reply_markup=reply_markup)
        except Exception as e:
            print(f"⚠️ 洗数据结果消息发送失败：{e}")


def _refund_full_batch(user_id: int, total_lines: int, cost: float, code: str, reason: str) -> None:
    """退回整单预扣费用并作废任务（仅在文件还没转发给小号之前失败时调用）。"""
    with SessionLocal() as session:
        from database import WashOrder, add_wash_balance, delete_config
        add_wash_balance(session, user_id, cost)
        session.add(
            WashOrder(
                user_id=user_id,
                filename=reason,
                row_count=-total_lines,
                cost=-cost,
                type="refund",
            )
        )
        delete_config(session, f"wash_pending:{code}")
        session.commit()


@router.callback_query(F.data == "wash:upload")
async def wash_upload(cq: CallbackQuery, state: FSMContext):
    previous = await state.get_data()
    if previous.get("workdir") and (
        previous.get("wash_quote") or await state.get_state() in (
            WashStates.waiting_file.state, WashStates.reviewing.state
        )
    ):
        await wash_return_to_files(cq, state, cq.bot)
        return
    await cq.answer()
    # 检查有没有绑定洗数据群
    with SessionLocal() as session:
        wash_chat_id = get_config(session, "wash_chat_id", "")
    if not wash_chat_id:
        await cq.message.edit_text(
            "⚠️ 洗数据功能未配置，请联系管理员。",
            reply_markup=cancel_kb(),
        )
        return

    # 这条说明消息本身就是「上传状态消息」：后面每收到一个文件都编辑它，
    # 一次发 8 个文件也只有这一条消息在滚动更新，不会刷屏。
    await state.update_data(
        workdir=get_workdir(cq.from_user.id),
        files=[],
        status_msg_id=cq.message.message_id,
        status_chat_id=cq.message.chat.id,
    )
    await state.set_state(WashStates.waiting_file)
    await cq.message.edit_text(
        "📤 <b>上传文件洗数据（支持多文件）</b>\n\n"
        "把要洗的 TXT 文件全部发给我，可以一次发多个。\n\n"
        "费用按<b>全部文件的总行数</b>计算：\n"
        "文件越多、总行数越大，档位越高、单价越便宜。\n\n"
        "全部发完后点「🚀 开始洗数据」。",
        reply_markup=wash_upload_kb(),
    )


@router.message(WashStates.waiting_file, F.document)
async def wash_got_file(message: Message, state: FSMContext, bot: Bot):
    """收集文件：每收到一个 TXT 就存起来并更新汇总，提交时按总行数计费。

    一次发多个文件时它们是并发到达的（每个 update 一个 task）：
    下载并发做，只有「追加到列表 + 刷新状态消息」这一步串行化，
    保证始终只有一条状态消息在滚动更新。
    """
    sess = _upload_session(message.from_user.id)
    async with sess["lock"]:
        if await state.get_state() != WashStates.waiting_file.state:
            return
        data = await state.get_data()
        if not data.get("workdir"):
            return
        sess["downloads"] = sess.get("downloads", 0) + 1
    await _render_upload_status(bot, state, message.chat.id, message.from_user.id)
    try:
        await _receive_wash_upload(message, state, bot, data, sess)
    finally:
        sess["downloads"] -= 1
        await _render_upload_status(bot, state, message.chat.id, message.from_user.id)


async def _receive_wash_upload(message, state, bot, data, sess):
    doc = message.document
    if not (doc.file_name or "").lower().endswith((".txt", ".text")):
        await message.answer("⚠️ 只接受 TXT 文件。")
        return

    if len(list(data.get("files") or [])) >= WASH_MAX_FILES:
        await message.answer(
            f"⚠️ 一次最多 {WASH_MAX_FILES} 个文件。请点「🚀 开始洗数据」提交当前这批。",
            reply_markup=wash_upload_kb(),
        )
        return

    workdir = data["workdir"]

    # Telegram 机器人 API 只能下载 20MB 以内的文件，正好 20.0MB 会被服务端直接拒
    # （Bad Request: file is too big），所以把话说清楚，别让用户只看到一行英文报错。
    limit_mb = settings.MAX_FILE_SIZE // 1024 // 1024

    def _too_big_tip(name: str, size) -> str:
        size_txt = f"（{size / 1024 / 1024:.1f}MB）" if size else ""
        return (
            f"⚠️ 文件 <code>{html.escape(name)}</code>{size_txt} 太大，"
            f"机器人能下载的上限是 {limit_mb}MB。\n\n"
            "用「📄 文件切割」把它切成更小的几份（每份行数填小一点，"
            f"控制在 {limit_mb}MB 以内），再重新上传就行。"
        )

    # 下载文件（大小超限直接提示）。临时文件名带 uuid：
    # 并发下载时不能再用「列表长度+1」当序号，否则同一批文件会写到同一个路径。
    upload_id = uuid.uuid4().hex[:12]
    tmp_path = None
    try:
        file = await bot.get_file(doc.file_id)
        if (file.file_size or 0) > settings.MAX_FILE_SIZE:
            await message.answer(_too_big_tip(doc.file_name or "", file.file_size))
            return
        from services.file_ops import sanitize_filename
        safe = sanitize_filename(doc.file_name or "input.txt")
        tmp_path = os.path.join(workdir, f"in_{upload_id}_{safe}")
        await bot.download_file(file.file_path, destination=tmp_path)
    except Exception as e:
        if tmp_path:
            _remove_upload_file(tmp_path)
        err = str(e)
        if "too big" in err.lower() or "file is too large" in err.lower():
            # 服务端拒绝下载：按文件大小给出可操作的提示，而不是干巴巴一行英文
            await message.answer(_too_big_tip(doc.file_name or "", doc.file_size))
            return
        await message.answer(f"⚠️ 下载失败：{err[:100]}")
        return

    # 统计行数与手机号数量
    def count_upload():
        from services.file_ops import decode_bytes, read_file
        from utils.phone_db import extract_numbers as extract_phones
        text = decode_bytes(read_file(tmp_path))
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        phones = invalid_rows = 0
        for line in lines:
            count = len(extract_phones(line))
            phones += count
            invalid_rows += count != 1
        return len(lines), phones, invalid_rows

    try:
        lines, phones, invalid_rows = await asyncio.to_thread(count_upload)
    except Exception as e:
        _remove_upload_file(tmp_path)
        await message.answer(f"⚠️ 读取文件失败：{str(e)[:100]}")
        return
    if not lines:
        _remove_upload_file(tmp_path)
        await message.answer("⚠️ 文件为空，未加入清单。")
        return

    async with sess["lock"]:
        # 锁内重新读：并发到达的其它文件可能刚写进列表
        cur = await state.get_data()
        if cur.get("workdir") != workdir or await state.get_state() != WashStates.waiting_file.state:
            _remove_upload_file(tmp_path)
            return
        files = list(cur.get("files") or [])
        if len(files) >= WASH_MAX_FILES:
            _remove_upload_file(tmp_path)
            await message.answer(
                f"⚠️ 一次最多 {WASH_MAX_FILES} 个文件，这个文件没有加入本批。\n"
                "请点「🚀 开始洗数据」提交当前这批。",
                reply_markup=wash_upload_kb(),
            )
            return
        if not cur.get("status_chat_id"):
            cur["status_chat_id"] = message.chat.id
        files.append(
            {
                "name": doc.file_name or "input.txt",
                "path": tmp_path,
                "upload_id": upload_id,
                "message_id": message.message_id,
                "lines": lines,
                "phones": phones,
                "invalid_rows": invalid_rows,
            }
        )
        files.sort(key=lambda item: int(item.get("message_id") or 0))
        await state.update_data(
            files=files,
            workdir=workdir,
            status_chat_id=cur["status_chat_id"],
        )

def _remove_upload_file(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


@router.callback_query(F.data.startswith("wash:remove:"))
async def wash_remove_upload(cq: CallbackQuery, state: FSMContext, bot: Bot):
    user_id = cq.from_user.id
    async with _upload_session(user_id)["lock"]:
        data = await state.get_data()
        upload_id = (cq.data or "").rsplit(":", 1)[-1]
        files = list(data.get("files") or [])
        item = next((file for file in files if file.get("upload_id") == upload_id), None)
        if not item or await state.get_state() != WashStates.waiting_file.state:
            await cq.answer("这份文件不在当前上传清单中。", show_alert=True)
            return
        files.remove(item)
        await state.update_data(files=files, wash_quote=None)
        _remove_upload_file(item["path"])
    await cq.answer("已移除")
    await _render_upload_status(bot, state, cq.message.chat.id, user_id)


@router.callback_query(F.data == "wash:files")
async def wash_return_to_files(cq: CallbackQuery, state: FSMContext, bot: Bot):
    async with _upload_session(cq.from_user.id)["lock"]:
        data = await state.get_data()
        if not data.get("workdir") or time.time() < float(data.get("submitting_until") or 0):
            await cq.answer("当前无法修改清单，请重新打开洗数据。", show_alert=True)
            return
        await state.set_state(WashStates.waiting_file)
        await state.update_data(
            wash_quote=None, status_msg_id=cq.message.message_id, status_chat_id=cq.message.chat.id,
        )
    await cq.answer()
    await _render_upload_status(bot, state, cq.message.chat.id, cq.from_user.id)


@router.message(WashStates.reviewing, F.document)
async def wash_review_document(message: Message):
    await message.answer("请先点「返回文件清单」，再上传这份文件。")


@router.callback_query(F.data == "wash:submit")
async def wash_submit(cq: CallbackQuery, state: FSMContext, bot: Bot):
    """第一步：先让用户选要洗的数据类型。"""
    sess = _upload_session(cq.from_user.id)
    async with sess["lock"]:
        data = await state.get_data()
        files = list(data.get("files") or [])
        if sess.get("downloads"):
            await cq.answer("还有文件正在接收，等清单更新后再继续。", show_alert=True)
            return
        if not files or await state.get_state() != WashStates.waiting_file.state:
            await cq.answer("当前清单没有可提交的文件。", show_alert=True)
            return
        await state.set_state(WashStates.reviewing)
        await _stop_upload_render(cq.from_user.id)
    await cq.answer()
    with SessionLocal() as session:
        prices = get_wash_svc_prices(session)
    await _edit_or_answer(
        cq,
        f"🧼 <b>选择要洗的数据类型</b>\n\n"
        f"本批 {len(files)} 个文件，共 "
        f"{sum(int(f.get('lines') or 0) for f in files):,} 行",
        reply_markup=wash_service_kb(prices),
    )


async def _show_wash_quote(cq: CallbackQuery, state: FSMContext, code: str) -> None:
    labels = {key: label for key, label, _ in WASH_SERVICES}
    data = await state.get_data()
    files = list(data.get("files") or [])
    if code not in labels or not files or not data.get("workdir"):
        await cq.answer("没找到待确认的文件，请重新打开上传清单。", show_alert=True)
        return

    units = sum(int(item["lines"]) for item in files)
    unit = "行"
    if code == "IMDB":
        prepared = await asyncio.to_thread(_collision_prepare, files, {})
        units = sum(len(phones) for _, phones in prepared)
        unit = "个号码"
    with SessionLocal() as session:
        estimate = _wash_quote_cost(session, code, units)
        balance = get_wash_balance(session, cq.from_user.id)
        tiers = ""
        if code == "im":
            from database import get_wash_prices

            tiers = "\n\n<b>阶梯价（每行）</b>\n" + _tier_price_text(get_wash_prices(session))
    if (await state.get_data()).get("workdir") != data["workdir"]:
        return

    nonce = uuid.uuid4().hex[:12]
    await state.set_state(WashStates.reviewing)
    await state.update_data(wash_quote={"code": code, "nonce": nonce, "cost": estimate})
    kb = InlineKeyboardBuilder()
    if balance >= estimate and units:
        kb.button(text="✅ 确认并提交", callback_data=f"wash:svcok:{nonce}")
        summary = f"预计剩余余额 ¥{balance - estimate:.4f}"
    elif not units:
        summary = "本批没有可处理的号码。"
    else:
        kb.button(text="💳 充值余额", callback_data="wash:recharge")
        kb.button(text="🔄 刷新余额", callback_data="wash:resume")
        if code == "im":
            kb.button(text="检查并继续", callback_data=f"wash:svcok:{nonce}")
        summary = f"还差 ¥{estimate - balance:.4f}，充值后可继续这单。"
    kb.button(text="🔙 返回文件清单", callback_data="wash:files")
    kb.button(text="❌ 取消", callback_data="cancel")
    kb.adjust(1)
    await _edit_or_answer(
        cq,
        f"<b>{html.escape(labels[code])} · 提交确认</b>\n\n"
        f"本批 {len(files)} 份文件，{units:,} {unit}\n"
        f"预计扣费 <b>¥{estimate:.4f}</b>\n"
        f"当前余额 ¥{balance:.4f}\n"
        f"{summary}{tiers}",
        reply_markup=kb.as_markup(),
    )


def _wash_quote_cost(session, code: str, units: int) -> float:
    if code == "IMDB":
        rate = float(get_wash_svc_prices(session).get("IMDB", 20.0) or 0)
        return round(rate * units / 10000, 4)
    return calc_wash_service_cost(session, code, units)


@router.callback_query(F.data.startswith("wash:svc:"))
async def wash_submit_service(cq: CallbackQuery, state: FSMContext, bot: Bot):
    lock = _upload_session(cq.from_user.id)["lock"]
    if lock.locked():
        await cq.answer("正在处理这批文件，请稍等。", show_alert=True)
        return
    async with lock:
        if await state.get_state() != WashStates.reviewing.state:
            await cq.answer("请先从上传清单开始。", show_alert=True)
            return
        await cq.answer()
        await _show_wash_quote(cq, state, (cq.data or "").split(":", 2)[-1])


@router.callback_query(F.data == "wash:resume")
async def wash_resume_quote(cq: CallbackQuery, state: FSMContext):
    lock = _upload_session(cq.from_user.id)["lock"]
    if lock.locked():
        await cq.answer("正在处理这批文件，请稍等。", show_alert=True)
        return
    async with lock:
        quote = (await state.get_data()).get("wash_quote") or {}
        if not quote:
            await cq.answer("当前没有待确认的订单。", show_alert=True)
            return
        await cq.answer()
        await _show_wash_quote(cq, state, quote["code"])


@router.callback_query(F.data.startswith("wash:svcok:"))
async def wash_submit_confirm_im(cq: CallbackQuery, state: FSMContext, bot: Bot):
    lock = _upload_session(cq.from_user.id)["lock"]
    if lock.locked():
        await cq.answer("正在处理这批文件，请稍等。", show_alert=True)
        return
    async with lock:
        data = await state.get_data()
        quote = data.get("wash_quote") or {}
        if (
            await state.get_state() != WashStates.reviewing.state
            or quote.get("nonce") != (cq.data or "").rsplit(":", 1)[-1]
        ):
            await cq.answer("这份报价已失效，请从文件清单重新确认。", show_alert=True)
            return
        code = quote["code"]
        await cq.answer("正在检查订单…")
        try:
            await _wash_submit_impl(cq, state, bot, svc_code=code,
                                    svc_label=next(label for key, label, _ in WASH_SERVICES if key == code))
        except Exception as exc:
            print(f"[wash] submit failed: {exc}")
            await _edit_or_answer(cq, "⚠️ 提交中断，请查看历史订单确认处理状态。")
        finally:
            if (await state.get_data()).get("workdir") == data.get("workdir"):
                await state.update_data(submitting_until=0)

_COLLISION_BUSY: dict[int, dict] = {}
COLLISION_LOOKUP_CHUNK = 50000     # 撞库分批查库，顺便报进度


def _progress_bar(pct: float, width: int = 12) -> str:
    """纯文本进度条：██████░░░░░░ 50%"""
    pct = max(0.0, min(100.0, float(pct or 0)))
    filled = int(round(pct / 100 * width))
    return "█" * filled + "░" * (width - filled)


def _collision_progress_text(prog: dict) -> str:
    """撞库过程中的进度文案（每 2~3 秒刷新一次）。"""
    total = int(prog.get("total") or 0)
    done = int(prog.get("done") or 0)
    pct = (done / total * 100) if total else 0.0
    stage = prog.get("stage") or "准备中"
    elapsed = max(0.0, time.time() - float(prog.get("start") or time.time()))
    lines = [
        "🍎 <b>苹果iM撞库 · 处理中</b>",
        "",
        f"{_progress_bar(pct)} <b>{pct:.0f}%</b>" if pct >= 1 else f"{_progress_bar(pct)} <b>{pct:.1f}%</b>",
        f"阶段：{stage}",
    ]
    if total:
        lines.append(f"已处理：<b>{done:,}</b> / {total:,} 个")
        # 速度与预计剩余：卡住时至少能看出是不是在动
        if done > 0 and elapsed > 1:
            rate = done / elapsed
            lines.append(f"速度：{rate:,.0f} 个/秒")
            left = max(0.0, (total - done) / rate) if rate else 0.0
            if left > 1:
                lines.append(f"预计还需：{_fmt_duration(left)}")
    lines.append(f"已用：{_fmt_duration(elapsed)}")
    lines.append("")
    lines.append("⚠️ <b>请不要重复点击</b>，处理完会自动发送结果。")
    return "\n".join(lines)


def _collision_prepare(files: list, prog: dict) -> list:
    """线程里跑：逐文件读取并提取号码（大文件很慢，绝不能占着事件循环）。"""
    from services.file_ops import decode_bytes, read_file
    from utils.phone_db import extract_numbers as extract_phones

    batches: list[tuple[str, list[str]]] = []
    prog["stage"] = "读取文件"
    prog["total"] = len(files)
    prog["done"] = 0
    for idx, f in enumerate(files, 1):
        name = f.get("name") or "input.txt"
        try:
            text = decode_bytes(read_file(f["path"]))
            phones = extract_phones(text)
            uniq = list(dict.fromkeys(p for p in phones if p))
            if uniq:
                batches.append((name, uniq))
        except Exception as e:
            print(f"[imdb] 读取失败 {name}：{e}")
        prog["done"] = idx
    return batches


def _collision_lookup(all_phones: list, prog: dict) -> dict:
    """线程里跑：查本地号码库，返回 {号码: 类型}。

    进度回调按「每批查完」更新，所以 15 万号也能看到百分比在动；
    以前是每 5 万一批才更新一次，第一条慢查询就能让进度条卡在 0% 几十秒。
    """
    from database import lookup_phone_profiles

    kinds: dict[str, str] = {}
    total = len(all_phones)
    prog["stage"] = "查询本地号码库"
    prog["total"] = total
    prog["done"] = 0

    def _tick(done: int, _total: int) -> None:
        prog["done"] = done

    with SessionLocal() as session:
        kinds = lookup_phone_profiles(session, all_phones, on_progress=_tick)
    prog["done"] = total
    return kinds


async def _collision_watch(prog: dict, msg) -> None:
    """后台每 2.5 秒把进度刷到消息上，直到 prog["finished"] 置位。"""
    while not prog.get("finished"):
        await asyncio.sleep(2.5)
        if prog.get("finished"):
            return
        try:
            await msg.edit_text(_collision_progress_text(prog), parse_mode="HTML")
        except Exception:
            pass


def _clean_name_for_group(name: str) -> str:
    """送群用的文件名：去掉旧任务码前缀和 `-苹果_967` 之类的计数尾巴。

    不做的话，用户把上次的结果再传一次，群里回来的名字会变成
    `新码_旧码_原名-苹果-967-苹果-962.txt`，客户看着一脸问号。
    """
    try:
        stem = im_prewash.clean_stem(name or "") or os.path.splitext(name or "result")[0]
    except Exception:
        stem = os.path.splitext(name or "result")[0]
    return f"{stem}.txt"


async def _run_collision(cq: CallbackQuery, state: FSMContext, bot: Bot, files: list) -> None:
    """苹果iM撞库：逐文件查本地号码库，输出「原名_苹果_N.txt / 原名_安卓_N.txt」。

    大文件（几十万、上百万行）原来是在事件循环里同步跑：读文件、提号码、几千次查库，
    一次要几十秒，期间整个机器人卡住，用户以为没反应就反复点。
    现在全部丢线程池 + 实时进度条，重复点击会直接被挡掉。
    """
    import os as _os

    from services.file_ops import sanitize_filename

    user_id = cq.from_user.id

    # 同一个用户不允许并发撞库（他连点十下也只会跑一次）
    busy = _COLLISION_BUSY.get(user_id)
    if busy is not None:
        pct = 0.0
        total = int(busy.get("total") or 0)
        if total:
            pct = int(busy.get("done") or 0) / total * 100
        await cq.answer(
            f"正在撞库中（{pct:.0f}%），请不要重复点击，处理完会自动发结果。",
            show_alert=True,
        )
        return

    prog: dict = {"start": time.time(), "stage": "读取文件", "done": 0, "total": 0}
    _COLLISION_BUSY[user_id] = prog
    watcher = None
    try:
        # 先把「处理中」消息摆出来，用户马上有反馈
        await _edit_or_answer(cq, _collision_progress_text(prog))
        try:
            msg = cq.message
        except Exception:
            msg = None
        if msg is not None:
            watcher = asyncio.create_task(_collision_watch(prog, msg))

        batches = await asyncio.to_thread(_collision_prepare, files, prog)
        if not batches:
            prog["finished"] = True
            await _edit_or_answer(
                cq, "⚠️ 文件里没有识别到手机号。", reply_markup=menu_kb(user_id)
            )
            await cleanup_state(state)
            return

        all_phones = [p for _name, lst in batches for p in lst]

        kinds = await asyncio.to_thread(_collision_lookup, all_phones, prog)
        prog["finished"] = True

        with SessionLocal() as session:
            cost = _wash_quote_cost(session, "IMDB", sum(len(numbers) for _, numbers in batches))
            balance = get_wash_balance(session, user_id)

        # 按「提交的号码数」计费，命中与否同价
        submitted = len(all_phones)
        quote = (await state.get_data()).get("wash_quote") or {}
        if quote and cost != quote["cost"]:
            await _show_wash_quote(cq, state, "IMDB")
            return

        if cost > 0 and balance < cost:
            await _show_wash_quote(cq, state, "IMDB")
            return

        if cost > 0:
            from database import WashOrder, deduct_wash_balance

            with SessionLocal() as session:
                if not deduct_wash_balance(session, user_id, cost):
                    session.rollback()
                    await _show_wash_quote(cq, state, "IMDB")
                    return
                session.add(
                    WashOrder(
                        user_id=user_id,
                        filename=f"苹果iM撞库 {len(batches)}个文件 {submitted}个号码",
                        row_count=submitted,
                        cost=cost,
                        type="deduct",
                    )
                )
                session.commit()

        workdir = (await state.get_data()).get("workdir") or get_workdir(user_id)
        _os.makedirs(workdir, exist_ok=True)
        history_code = gen_wash_code()
        wash_history.record(history_code, user_id, "苹果 iM 撞库", files, submitted, cost)

        # 2) 每个源文件出两个结果：原名_苹果_N / 原名_安卓_N
        prog["stage"] = "生成并发送结果文件"
        prog["total"] = len(batches)
        prog["done"] = 0
        apple_total = android_total = 0
        for idx, (name, uniq) in enumerate(batches, 1):
            stem = (sanitize_filename(_os.path.splitext(name)[0]) or "result")[:50]
            apple = []
            android = []
            for phone in uniq:
                # 查询结果也含库中已有的安卓记录，命中本身不能说明是苹果。
                if kinds.get(phone) == "苹果":
                    apple.append(phone)
                else:
                    android.append(phone)
            apple_total += len(apple)
            android_total += len(android)
            for label, rows in (("苹果", apple), ("安卓", android)):
                if not rows:
                    continue
                fname = f"{stem}_{label}_{len(rows)}.txt"
                path = _os.path.join(workdir, fname)
                try:
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write("\n".join(rows))
                    await bot.send_document(
                        chat_id=cq.message.chat.id,
                        document=FSInputFile(path, filename=fname),
                        caption=f"{label} {len(rows):,} 个",
                    )
                except Exception as e:
                    print(f"[imdb] 发送 {fname} 失败：{e}")
            prog["done"] = idx

        total = len(all_phones)
        rate = (apple_total / total * 100) if total else 0
        await _edit_or_answer(
            cq,
            "🍎 <b>苹果iM撞库完成</b>\n\n"
            f"提交文件：{len(batches)} 个 / 号码 {total:,} 个\n"
            f"苹果：{apple_total:,} 个\n"
            f"安卓：{android_total:,} 个\n"
            f"苹果占比：{rate:.1f}%\n\n"
            f"费用：¥{cost:.4f}（按提交 {submitted:,} 个计）\n\n"
            "文件已按「原名_苹果_数量 / 原名_安卓_数量」发出。",
            reply_markup=menu_kb(user_id),
        )
        await cleanup_state(state)
    finally:
        prog["finished"] = True
        _COLLISION_BUSY.pop(user_id, None)
        if watcher is not None and not watcher.done():
            watcher.cancel()


# 导入必须串行：多个文件同时写同一张表会抢锁、拖死数据库
_IMPORT_LOCK: asyncio.Lock | None = None


def _import_lock() -> asyncio.Lock:
    global _IMPORT_LOCK
    if _IMPORT_LOCK is None:
        _IMPORT_LOCK = asyncio.Lock()
    return _IMPORT_LOCK


def _guess_encoding(path: str) -> str:
    """按文件头部 64KB 猜编码（沿用 decode_bytes 的同一套优先级）。"""
    head = b""
    try:
        with open(path, "rb") as f:
            head = f.read(65536)
    except Exception:
        return "utf-8"
    if head.startswith(b"\xff\xfe") or head.startswith(b"\xfe\xff"):
        return "utf-16"
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            head.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return "latin-1"


def _iter_lines_stream(path: str, chunk: int = 1 << 20):
    """按 1MB 块增量解码，逐行产出。

    导入库动辄几十上百 MB，`read_file()` 读成整串再 `splitlines()` 会在内存里
    留两份（原文 + 行列表），几十万行就能把容器顶到 GB 级 —— 这是内存峰值最高的地方。
    """
    enc = _guess_encoding(path)
    decoder = codecs.getincrementaldecoder(enc)(errors="replace")
    buf = ""
    with open(path, "rb") as f:
        while True:
            raw = f.read(chunk)
            if not raw:
                break
            buf += decoder.decode(raw)
            if "\n" in buf:
                parts = buf.split("\n")
                buf = parts.pop()          # 最后一段可能被截断，留到下一块
                for line in parts:
                    yield line.lstrip("\ufeff")
        buf += decoder.decode(b"", final=True)
        if buf:
            yield buf.lstrip("\ufeff")


def _import_stream_into_db(path: str, progress=None) -> dict:
    """流式导入：一边读一边写，内存只占一个批次（2 万行）。

    返回 {"rows", "bad", "added", "updated"}。progress(已写, 已解析) 可选回调。
    """
    from database import normalize_profile_phone

    batch: list[tuple[str, str]] = []
    rows = 0
    bad = 0
    written = 0
    LIMIT = 5_000_000           # 与原来的上限一致，防止一个巨型文件把库灌爆
    BATCH = 20000

    for line in _iter_lines_stream(path):
        line = line.strip()
        if not line:
            continue
        phone = normalize_profile_phone(line)
        if not phone:
            bad += 1
            continue
        batch.append((phone, "苹果"))
        rows += 1
        if len(batch) >= BATCH:
            written += _write_phone_library(batch)
            batch.clear()
            if progress:
                progress(written, rows)
        if rows >= LIMIT:
            break
    if batch:
        written += _write_phone_library(batch)
        batch.clear()
    return {"rows": rows, "bad": bad, "added": written, "updated": 0}


def _parse_phone_library(text: str) -> tuple[list, int]:
    """从文本里解析号码（全部按苹果），返回 (pairs, 无法识别行数)。"""
    from database import normalize_profile_phone

    pairs = []
    bad = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        phone = normalize_profile_phone(line)
        if not phone:
            bad += 1
            continue
        pairs.append((phone, "苹果"))
        if len(pairs) >= 5000000:
            break
    return pairs, bad


def _write_phone_library(pairs: list) -> int:
    """批量写库，返回提交行数。"""
    from database import bulk_add_phone_profiles
    from services import im_prewash

    written = 0
    for i in range(0, len(pairs), 20000):
        with SessionLocal() as session:
            written += bulk_add_phone_profiles(session, pairs[i : i + 20000])
        print(f"[imdb] 已写入 {written:,} / {len(pairs):,}", flush=True)
    if written:
        # 库变了：预撞库的「苹果数」缓存立刻失效，别让下一次提交用到旧值
        im_prewash.invalidate_library_cache()
        _invalidate_profile_total()
        _shrink_sqlite()
    return written


def _shrink_sqlite() -> None:
    """SQLite 跑大批量导入会把 WAL 撑到几个 GB —— 导完就 checkpoint 收回去。

    Postgres 上什么都不做（WAL 由数据库自己管）。
    """
    try:
        from sqlalchemy import text as _text

        with SessionLocal() as session:
            if (session.bind.dialect.name if session.bind is not None else "") != "sqlite":
                return
            session.execute(_text("PRAGMA wal_checkpoint(TRUNCATE)"))
            session.commit()
            print("[imdb] SQLite WAL 已回收", flush=True)
    except Exception as e:
        print(f"[imdb] WAL 回收失败（不影响数据）：{e}", flush=True)


def _import_text_into_db(text: str) -> dict:
    """解析 + 写库（供链接导入等同步场景复用）。"""
    pairs, bad = _parse_phone_library(text)
    written = _write_phone_library(pairs)
    return {"rows": len(pairs), "bad": bad, "added": written, "updated": 0}


_PROFILE_TOTAL_CACHE = {"ts": 0.0, "n": 0}
_PROFILE_TOTAL_TTL = 600.0


def _invalidate_profile_total() -> None:
    _PROFILE_TOTAL_CACHE["ts"] = 0.0
    _PROFILE_TOTAL_CACHE["n"] = 0


def _profile_total() -> int:
    """库内号码总数。几千万行的 count(*) 同样要缓存，导入/清空后主动失效。"""
    import time as _time

    from sqlalchemy import func

    from database import PhoneProfile

    now = _time.time()
    if _PROFILE_TOTAL_CACHE["ts"] and now - _PROFILE_TOTAL_CACHE["ts"] < _PROFILE_TOTAL_TTL:
        return int(_PROFILE_TOTAL_CACHE["n"])
    try:
        with SessionLocal() as session:
            n = int(
                session.scalar(select(func.count()).select_from(PhoneProfile)) or 0
            )
    except Exception:
        return int(_PROFILE_TOTAL_CACHE["n"])
    _PROFILE_TOTAL_CACHE["ts"] = now
    _PROFILE_TOTAL_CACHE["n"] = n
    return n


def _import_report(stat: dict) -> str:
    return (
        "✅ <b>导入完成</b>\n\n"
        f"有效行：{stat['rows']:,}\n"
        f"已写入：{stat['added']:,}（重复自动跳过）\n"
        f"无法识别：{stat['bad']:,}\n\n"
        f"库内号码总数：<b>{_profile_total():,}</b>"
    )


async def _import_from_url(message: Message, url: str) -> None:
    """从链接导入（不受 Telegram 20MB 限制）。"""
    import aiohttp
    from services.file_ops import decode_bytes, read_file

    max_bytes = 500 * 1024 * 1024
    workdir = get_workdir(message.from_user.id)
    path = os.path.join(workdir, "import_url.txt")
    tip = await message.answer("⏳ 正在从链接下载（上限 500MB）…")

    size = 0
    try:
        timeout = aiohttp.ClientTimeout(total=1800)
        async with aiohttp.ClientSession(timeout=timeout) as sess:
            async with sess.get(url) as resp:
                if resp.status != 200:
                    await tip.edit_text(f"⚠️ 下载失败：HTTP {resp.status}")
                    return
                with open(path, "wb") as fh:
                    async for chunk in resp.content.iter_chunked(256 * 1024):
                        size += len(chunk)
                        if size > max_bytes:
                            await tip.edit_text("⚠️ 文件超过 500MB，请拆分后再导入。")
                            return
                        fh.write(chunk)
    except Exception as e:
        await tip.edit_text(f"⚠️ 下载失败：{str(e)[:150]}")
        return

    await tip.edit_text(
        f"⏳ 下载完成（{size / 1024 / 1024:.1f}MB），正在流式解析并写库，请稍等…"
    )
    try:
        # 大文件不能整份读进内存（几百 MB 的字符串 + 行列表能顶到 GB 级）
        stat = await asyncio.to_thread(_import_stream_into_db, path)
    except Exception as e:
        await tip.edit_text(f"⚠️ 导入失败：{str(e)[:150]}")
        return
    finally:
        # 这份下载文件几百 MB，导完就没用了，立刻删掉别占卷
        try:
            os.remove(path)
        except OSError:
            pass

    await tip.edit_text(_import_report(stat), parse_mode="HTML")


_WASH_BACKFILL_EXTS = {".txt", ".text", ".csv", ".log", ".dat"}
_WASH_BACKFILL_LOCKS: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
_WASH_BACKFILL_BATCH = 400


def _wash_backfill_lock(user_id: int) -> asyncio.Lock:
    lock = _WASH_BACKFILL_LOCKS.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _WASH_BACKFILL_LOCKS[user_id] = lock
    return lock


def _wash_backfill_kind(filename: str, caption: str = "") -> str:
    explicit = caption.strip().lower()
    if explicit in ("苹果", "apple", "ios"):
        return "苹果"
    if explicit in ("安卓", "android"):
        return "安卓"
    name = os.path.splitext(filename.lower())[0]
    apple = "苹果" in name or bool(re.search(r"(?<![a-z])(?:apple|ios)(?![a-z])", name))
    android = "安卓" in name or bool(re.search(r"(?<![a-z])android(?![a-z])", name))
    if apple == android:
        return ""
    return "苹果" if apple else "安卓"


def _wash_backfill_scan(files: list[dict], index_path: str) -> dict:
    """Stage unique numbers on disk and flag all conflicting classifications."""
    from utils.phone_db import extract_numbers

    summary = {"苹果文件": 0, "安卓文件": 0, "无号码文件": 0}
    with closing(sqlite3.connect(index_path)) as index:
        index.execute("CREATE TABLE phones (phone TEXT PRIMARY KEY, kind INTEGER NOT NULL)")
        insert = (
            "INSERT INTO phones (phone, kind) VALUES (?, ?) "
            "ON CONFLICT(phone) DO UPDATE SET kind = phones.kind | excluded.kind "
            "WHERE (phones.kind & excluded.kind) = 0"
        )
        for item in files:
            kind = 1 if item["kind"] == "苹果" else 2
            summary[item["kind"] + "文件"] += 1
            batch = []
            count = 0
            for line in _iter_lines_stream(item["path"]):
                phones = extract_numbers(line)
                stripped = line.strip()
                if not phones and re.fullmatch(r"[1-9][0-9]{6,14}", stripped):
                    # 历史结果可能已去掉国际号码的 + 前缀。
                    phones = [stripped]
                batch.extend((phone, kind) for phone in phones)
                count += len(phones)
                if len(batch) >= 5000:
                    index.executemany(insert, batch)
                    batch.clear()
            if batch:
                index.executemany(insert, batch)
            if not count:
                summary["无号码文件"] += 1
        index.commit()
        counts = dict(index.execute("SELECT kind, count(*) FROM phones GROUP BY kind"))
    summary.update(apple=counts.get(1, 0), android=counts.get(2, 0), conflicts=counts.get(3, 0))
    return summary


def _wash_backfill_apply(index_path: str, progress: dict) -> dict:
    """Apply exactly the unambiguous numbers shown in the confirmed preview."""
    from database import (
        SessionLocal,
        bulk_upsert_phone_profiles,
        downgrade_phone_profiles,
    )
    stats = {
        "apple_phones": 0,
        "apple_new": 0,
        "apple_updated": 0,
        "apple_skipped": 0,
        "android_phones": 0,
        "android_downgraded": 0,
    }
    with closing(sqlite3.connect(index_path)) as index, SessionLocal() as session:
        for kind in (1, 2):
            rows = index.execute("SELECT phone FROM phones WHERE kind = ?", (kind,))
            while batch := rows.fetchmany(_WASH_BACKFILL_BATCH):
                if kind == 1:
                    result = bulk_upsert_phone_profiles(
                        session, [(phone, "苹果") for phone, in batch]
                    )
                    stats["apple_phones"] += len(batch)
                    for key in ("new", "updated", "skipped"):
                        stats[f"apple_{key}"] += result[key]
                else:
                    result = downgrade_phone_profiles(session, [phone for phone, in batch])
                    stats["android_phones"] += len(batch)
                    stats["android_downgraded"] += result["downgraded"]
                progress["phones_done"] += len(batch)
    return stats


def _wash_backfill_upload_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="🔎 预览补录", callback_data="wash:backfill:preview")
    builder.button(text="❌ 取消", callback_data="cancel")
    builder.adjust(1, 1)
    return builder.as_markup()


def _wash_backfill_confirm_kb(token: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ 确认补录", callback_data=f"wash:backfill:apply:{token}")
    builder.button(text="❌ 取消", callback_data="cancel")
    builder.adjust(1, 1)
    return builder.as_markup()


async def _start_wash_backfill(target, state: FSMContext) -> None:
    current = await state.get_state()
    if current and current != AdminStates.wash_backfill.state:
        text = "当前还有一个操作没结束，请先发 /cancel 再开始历史补录。"
        if isinstance(target, CallbackQuery):
            await target.answer(text, show_alert=True)
        else:
            await target.answer(text)
        return
    if current != AdminStates.wash_backfill.state:
        workdir = get_workdir(target.from_user.id)
        await state.set_data({"workdir": workdir, "wash_backfill_files": []})
        await state.set_state(AdminStates.wash_backfill)
    text = (
        "📥 <b>历史洗数据补录</b>\n\n"
        "上传或转发以前洗好的 iMessage 分类结果。文件名可带「苹果」或「安卓」，"
        "也可在发送时把说明写成「苹果」或「安卓」。\n"
        f"支持多文件，每个文件最大 {settings.MAX_FILE_SIZE // (1024 * 1024)} MB。"
        "发完后点「预览补录」。\n\n"
        "苹果号码会补入库，安卓号码只会降级库内已有的苹果号。"
    )
    if isinstance(target, CallbackQuery):
        await target.answer()
        await target.message.answer(text, reply_markup=_wash_backfill_upload_kb())
    else:
        await target.answer(text, reply_markup=_wash_backfill_upload_kb())


async def _preview_wash_backfill(target, state: FSMContext) -> None:
    data = await state.get_data()
    if await state.get_state() != AdminStates.wash_backfill.state:
        text = "请先发 /补录 开始。"
        if isinstance(target, CallbackQuery):
            await target.answer(text, show_alert=True)
        else:
            await target.answer(text)
        return
    files = list(data.get("wash_backfill_files") or [])
    if not files:
        text = "还没有收到补录文件。"
        if isinstance(target, CallbackQuery):
            await target.answer(text, show_alert=True)
        else:
            await target.answer(text)
        return

    if isinstance(target, CallbackQuery):
        await target.answer()
        tip = await target.message.answer("⏳ 正在统计文件中的号码…")
    else:
        tip = await target.answer("⏳ 正在统计文件中的号码…")
    token = uuid.uuid4().hex
    workdir = data["workdir"]
    index_path = os.path.join(workdir, f"{token}.sqlite3")
    old_preview = data.get("wash_backfill_preview") or {}
    await state.update_data(wash_backfill_preview=None)
    if old_preview.get("path"):
        _remove_backfill_file(old_preview["path"])
    try:
        summary = await asyncio.to_thread(_wash_backfill_scan, files, index_path)
    except Exception:
        _remove_backfill_file(index_path)
        await tip.edit_text("⚠️ 读取补录文件失败。请重新上传后再试。")
        return

    latest = await state.get_data()
    if latest.get("workdir") != workdir:
        _remove_backfill_file(index_path)
        await tip.edit_text("补录会话已结束。")
        return
    count = summary["apple"] + summary["android"]
    if count:
        await state.update_data(wash_backfill_preview={
            "token": token, "path": index_path, "count": count, "conflicts": summary["conflicts"],
        })
    else:
        _remove_backfill_file(index_path)
    await tip.edit_text(
        "🔎 <b>补录预览</b>\n\n"
        f"苹果 {summary['苹果文件']} 份，待入库 {summary['apple']:,} 个号码\n"
        f"安卓 {summary['安卓文件']} 份，待核对降级 {summary['android']:,} 个号码\n"
        f"两类都有的号码 {summary['conflicts']:,} 个，已跳过\n"
        f"未识别出号码的文件 {summary['无号码文件']} 份\n\n"
        + ("以上号码已去重。确认会按旧结果更新库内分类。" if count else "本批没有可补录的号码。"),
        reply_markup=_wash_backfill_confirm_kb(token) if count else _wash_backfill_upload_kb(),
        parse_mode="HTML",
    )


def _remove_backfill_file(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(f"[wash-backfill] 临时文件清理失败: {type(exc).__name__}")


async def _apply_wash_backfill(cq: CallbackQuery, state: FSMContext) -> None:
    if await state.get_state() != AdminStates.wash_backfill.state:
        await cq.answer("补录会话已结束，请重新发 /补录。", show_alert=True)
        return
    data = await state.get_data()
    preview = data.get("wash_backfill_preview") or {}
    token = (cq.data or "").rsplit(":", 1)[-1]
    if preview.get("token") != token:
        await cq.answer("这个预览已失效，请重新预览后确认。", show_alert=True)
        return

    await cq.answer("开始补录…")
    tip = await cq.message.answer("⏳ 补录处理中，请稍候…")
    # 将已确认的清单移出草稿目录，防止通用取消操作删掉正在执行的清单。
    job_dir = get_workdir(cq.from_user.id)
    job_path = os.path.join(job_dir, "confirmed.sqlite3")
    progress = {"phones_done": 0}
    try:
        os.replace(preview["path"], job_path)
        async with _import_lock():
            task = asyncio.create_task(
                asyncio.to_thread(_wash_backfill_apply, job_path, progress)
            )
            try:
                last_done = 0
                while not task.done():
                    done, _ = await asyncio.wait({task}, timeout=3)
                    if done:
                        break
                    count = progress["phones_done"]
                    if count != last_done:
                        try:
                            await tip.edit_text(
                                f"⏳ 补录处理中 {count:,} / {preview['count']:,} 个号码"
                            )
                        except Exception:
                            pass
                        last_done = count
                result = await task
            except asyncio.CancelledError:
                # 线程已开始写库，等它释放数据库和清单后再清理。
                await asyncio.gather(task, return_exceptions=True)
                raise
    except Exception as exc:
        print(f"[wash-backfill] 补录失败: {type(exc).__name__}")
        latest = await state.get_data()
        can_retry = False
        if latest.get("workdir") == data.get("workdir"):
            try:
                if os.path.isfile(job_path):
                    os.replace(job_path, preview["path"])
                can_retry = os.path.isfile(preview["path"])
            except OSError:
                pass
        retry_hint = "可再点「确认补录」重试。" if can_retry else "请重新上传历史结果。"
        await tip.edit_text(f"⚠️ 补录中断。已写入的批次会保留。{retry_hint}")
        return
    finally:
        im_prewash.invalidate_library_cache()
        _invalidate_profile_total()
        shutil.rmtree(job_dir, ignore_errors=True)
    latest = await state.get_data()
    if latest.get("workdir") == data.get("workdir"):
        await cleanup_state(state)
    report = (
        "✅ <b>历史补录完成</b>\n\n"
        f"苹果 {result['apple_phones']:,} 个，新增 {result['apple_new']:,}，"
        f"改为苹果 {result['apple_updated']:,}，已是苹果 {result['apple_skipped']:,}\n"
        f"安卓 {result['android_phones']:,} 个，已降级 {result['android_downgraded']:,}，"
        f"无需降级 {result['android_phones'] - result['android_downgraded']:,}\n"
        f"跳过冲突号码 {preview['conflicts']:,} 个。"
    )
    try:
        await tip.edit_text(report, parse_mode="HTML")
    except Exception:
        await cq.message.answer(report, parse_mode="HTML")


@router.message(Command("补录", "wash_backfill"), F.chat.type == "private")
async def wash_backfill_cmd(message: Message, state: FSMContext):
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        return
    lock = _wash_backfill_lock(message.from_user.id)
    if lock.locked():
        await message.answer("正在处理补录，请稍等。")
        return
    async with lock:
        await _start_wash_backfill(message, state)


@router.callback_query(F.data == "wash:backfill:start")
async def wash_backfill_start_callback(cq: CallbackQuery, state: FSMContext):
    from utils.roles import is_admin

    if not is_admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    if not cq.message or cq.message.chat.type != "private":
        await cq.answer("请在机器人私聊中补录。", show_alert=True)
        return
    lock = _wash_backfill_lock(cq.from_user.id)
    if lock.locked():
        await cq.answer("正在处理补录，请稍等。", show_alert=True)
        return
    async with lock:
        await _start_wash_backfill(cq, state)


@router.message(Command("完成补录"), F.chat.type == "private")
async def wash_backfill_preview_cmd(message: Message, state: FSMContext):
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        return
    lock = _wash_backfill_lock(message.from_user.id)
    if lock.locked():
        await message.answer("还有文件在处理，请稍等再预览。")
        return
    async with lock:
        await _preview_wash_backfill(message, state)


@router.callback_query(F.data == "wash:backfill:preview")
async def wash_backfill_preview_callback(cq: CallbackQuery, state: FSMContext):
    from utils.roles import is_admin

    if not is_admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    if not cq.message or cq.message.chat.type != "private":
        await cq.answer("请在机器人私聊中补录。", show_alert=True)
        return
    lock = _wash_backfill_lock(cq.from_user.id)
    if lock.locked():
        await cq.answer("还有文件在处理，请稍等再预览。", show_alert=True)
        return
    async with lock:
        await _preview_wash_backfill(cq, state)


@router.callback_query(F.data.startswith("wash:backfill:apply:"))
async def wash_backfill_apply_callback(cq: CallbackQuery, state: FSMContext):
    from utils.roles import is_admin

    if not is_admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    if not cq.message or cq.message.chat.type != "private":
        await cq.answer("请在机器人私聊中补录。", show_alert=True)
        return
    lock = _wash_backfill_lock(cq.from_user.id)
    if lock.locked():
        await cq.answer("正在处理补录，请稍等。", show_alert=True)
        return
    async with lock:
        await _apply_wash_backfill(cq, state)


@router.message(AdminStates.wash_backfill, F.document, F.chat.type == "private")
async def wash_backfill_file(message: Message, state: FSMContext, bot: Bot):
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        return
    async with _wash_backfill_lock(message.from_user.id):
        if await state.get_state() != AdminStates.wash_backfill.state:
            await message.answer("补录会话已结束，请重新发 /补录。")
            return
        await _receive_wash_backfill_file(message, state, bot)


async def _receive_wash_backfill_file(message: Message, state: FSMContext, bot: Bot):
    from services.file_ops import sanitize_filename

    doc = message.document
    if not doc:
        return
    if doc.file_size and doc.file_size > settings.MAX_FILE_SIZE:
        await message.answer(
            f"⚠️ 每个补录文件最大 {settings.MAX_FILE_SIZE // (1024 * 1024)} MB，请拆分后上传。"
        )
        return
    raw_name = doc.file_name or "result.txt"
    if os.path.splitext(raw_name)[1].lower() not in _WASH_BACKFILL_EXTS:
        await message.answer("⚠️ 请上传 TXT、CSV、LOG 或 DAT 文本结果文件。")
        return
    kind = _wash_backfill_kind(raw_name, message.caption or "")
    if not kind:
        await message.answer(
            "⚠️ 无法判断文件类型。请让文件名带「苹果」或「安卓」，"
            "或者发送时在说明里写清类型。"
        )
        return

    data = await state.get_data()
    files = list(data.get("wash_backfill_files") or [])
    if len(files) >= settings.MAX_UPLOAD_FILES:
        await message.answer(f"⚠️ 单次最多补录 {settings.MAX_UPLOAD_FILES} 个文件。")
        return
    unique_id = str(getattr(doc, "file_unique_id", "") or "")
    if unique_id and any(
        item.get("unique_id") == unique_id and item.get("kind") == kind
        for item in files
    ):
        await message.answer("这份同类型文件已经收过了。", reply_markup=_wash_backfill_upload_kb())
        return

    workdir = data["workdir"]
    safe_name = sanitize_filename(raw_name) or "result.txt"
    path = os.path.join(workdir, f"backfill_{len(files) + 1:03d}.txt")
    try:
        remote = await bot.get_file(doc.file_id)
        await bot.download_file(remote.file_path, destination=path, timeout=600)
    except Exception as exc:
        _remove_backfill_file(path)
        print(f"[wash-backfill] 文件下载失败: {type(exc).__name__}")
        await message.answer("⚠️ 文件下载失败，请重新上传。")
        return
    latest = await state.get_data()
    if latest.get("workdir") != workdir:
        _remove_backfill_file(path)
        return
    if os.path.getsize(path) > settings.MAX_FILE_SIZE:
        _remove_backfill_file(path)
        await message.answer("⚠️ 文件超过单份上传限制，请拆分后上传。")
        return

    old_preview = data.get("wash_backfill_preview") or {}
    if old_preview.get("path"):
        _remove_backfill_file(old_preview["path"])
    files.append(
        {
            "path": path,
            "name": safe_name,
            "kind": kind,
            "unique_id": unique_id,
        }
    )
    await state.update_data(wash_backfill_files=files, wash_backfill_preview=None)
    await message.answer(
        f"✅ 已收下第 {len(files)} 份：{html.escape(safe_name)}（{kind}）\n"
        "可以继续上传；全部发完后点「预览补录」。",
        reply_markup=_wash_backfill_upload_kb(),
        parse_mode="HTML",
    )


@router.message(Command("导入库", "imdb_import"))
async def imdb_import_cmd(message: Message, state: FSMContext):
    """管理员：导入撞库号码库。支持直接发文件、或 /导入库 <链接>。"""
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        return

    parts = (message.text or "").split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    if arg.startswith(("http://", "https://")):
        await _import_from_url(message, arg)
        return

    await state.set_state(AdminStates.imdb_import)
    await message.answer(
        "📥 <b>导入撞库号码库</b>\n\n"
        "库里的号码<b>全部当作苹果号</b>，每行一个号码即可（带其它字段也行）。\n\n"
        "<b>三种方式：</b>\n"
        "1️⃣ 直接发文件（≤19MB，Telegram 限制，正好 20.0MB 会传不上去）\n"
        "2️⃣ <code>/导入库 https://.../库.txt</code>（大文件走链接，≤500MB）\n"
        "3️⃣ 分多次发文件，发完发 <code>/完成导入</code>\n\n"
        "每行示例：\n"
        "<code>13800138000</code>\n"
        "<code>13800138000,蓝号</code>\n"
        "<code>+8613900139000</code>\n\n"
        "要清空整个库：<code>/清空库</code>（管理面板里也有「🗑 清空撞库库」按钮）",
        reply_markup=cancel_kb(),
    )


@router.callback_query(F.data == "admin:imdb_restore")
@router.message(Command("恢复撞库数据"))
async def imdb_restore_start(event, state: FSMContext):
    from utils.roles import is_admin

    if not is_admin(event.from_user.id):
        if isinstance(event, CallbackQuery):
            await event.answer("没有权限。", show_alert=True)
        return
    message = event
    if isinstance(event, CallbackQuery):
        await event.answer()
        message = event.message
    await cleanup_state(state)
    await state.set_state(AdminStates.imdb_restore)
    await message.answer(
        "📥 请上传之前导出的撞库 TXT 分段，保留原文件名。\n"
        "imdb-apple-… → 苹果，imdb-android-… → 安卓。\n"
        "每段单独恢复，库内同号会按文件类型更新。全部收到恢复成功提示后，发 /完成导入。",
        reply_markup=cancel_kb(),
    )


@router.message(AdminStates.imdb_restore, F.document)
async def imdb_restore_file(message: Message, state: FSMContext, bot: Bot):
    import tempfile

    from services.phone_restore import export_kind, restore_phone_export
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        return
    doc = message.document
    name = doc.file_name or ""
    kind = export_kind(name)
    if kind is None:
        await message.answer("请上传原名为 imdb-apple-编号.txt 或 imdb-android-编号.txt 的导出文件。")
        return
    if doc.file_size and doc.file_size > 19 * 1024 * 1024:
        await message.answer("该文件超过 19 MB，请上传原来的导出分段。")
        return

    lock = _import_lock()
    notice = await message.answer(f"⏳ {name}：{'排队等待恢复' if lock.locked() else '准备恢复'}")
    async with lock:
        if await state.get_state() != AdminStates.imdb_restore.state:
            await notice.edit_text(f"恢复会话已结束，请重新选择「恢复撞库数据」并发送 {name}。")
            return
        try:
            with tempfile.TemporaryDirectory(prefix="dq_phone_restore_") as folder:
                path = os.path.join(folder, name)
                await bot.download(doc, destination=path, timeout=120)
                count = await asyncio.to_thread(restore_phone_export, path, kind)
        except Exception as exc:
            await notice.edit_text(f"⚠️ {name} 恢复失败：{str(exc)[:200]}", parse_mode=None)
            return
        im_prewash.invalidate_library_cache()
        _invalidate_profile_total()
    await notice.edit_text(f"✅ {name} 已恢复为{kind}，共处理 {count:,} 条。")


@router.message(Command("完成导入"))
async def imdb_import_done(message: Message, state: FSMContext):
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        return
    if await state.get_state() == AdminStates.imdb_restore.state:
        from database import count_phone_profiles

        def read_counts():
            with SessionLocal() as session:
                return count_phone_profiles(session)

        async with _import_lock():
            counts = await asyncio.to_thread(read_counts)
            await state.clear()
        await message.answer(f"✅ 恢复已结束。库内共 {counts['total']:,} 条（苹果 {counts['apple']:,} / 安卓 {counts['android']:,}）。")
        return
    if await state.get_state() == AdminStates.imdb_import.state:
        await cleanup_state(state)
    await message.answer(
        f"✅ 已结束导入。\n\n库内号码总数：<b>{_profile_total():,}</b>",
        parse_mode="HTML",
    )


# ---------------- 预撞库 / 自动入库 一键开关 ----------------

def _im_autosave_on() -> bool:
    """洗好的苹果是否自动入库（默认开启）。"""
    from database import get_config

    try:
        with SessionLocal() as session:
            raw = (get_config(session, "im_autosave", "1") or "").strip().lower()
    except Exception:
        return True
    return raw not in ("0", "false", "off", "no", "关", "关闭")


def _im_downgrade_on() -> bool:
    """群里判定不是苹果的号，是否在库里降级成安卓（默认开启）。"""
    from database import get_config

    try:
        with SessionLocal() as session:
            raw = (get_config(session, "im_prewash_downgrade", "1") or "").strip().lower()
    except Exception:
        return True
    return raw not in ("0", "false", "off", "no", "关", "关闭")


def _im_prewash_status_text(
    on: bool,
    autosave: bool | None = None,
    downgrade: bool | None = None,
    min_rows: int | None = None,
) -> str:
    if autosave is None:
        autosave = _im_autosave_on()
    if downgrade is None:
        downgrade = _im_downgrade_on()
    if min_rows is None:
        with SessionLocal() as session:
            min_rows = im_prewash.min_rows(session)
    body = (
        "当前状态：<b>🟢 已开启</b>\n\n"
        "苹果 iMessage 洗数据会先用本地库拆成苹果 / 安卓：\n"
        "· 苹果号 → 送群洗，洗完发回\n"
        "· 安卓号 → 不送群，跟群里判定的安卓合成一份"
        " <code>原名_安卓_N.txt</code> 发回"
        if on
        else "当前状态：<b>🔴 已关闭</b>\n\n"
        "苹果 iMessage 洗数据会把整份文件直接送群洗，"
        "不在本地预分苹果/安卓。"
    )
    body += "\n\n预撞库只控制本地预筛；自动入库和自动降级分别由下方开关控制。"
    save_line = (
        "🟢 已开启：群里判定成苹果的号会自动写进本地号码库"
        if autosave
        else "🔴 已关闭：洗完的苹果不写库"
    )
    down_line = (
        "🟢 已开启：本地库说苹果、群里说不是的号，会在库里改成「安卓」"
        if downgrade
        else "🔴 已关闭：库里的判断保持不动（这些号下次还会再送一次群）"
    )
    threshold = min_rows
    if threshold:
        thr_line = (
            f"🟢 已开启：本批 ≥ <b>{threshold:,}</b> 行才做预撞库，"
            f"低于 {threshold:,} 行直接整批送群洗"
        )
    else:
        thr_line = "🟢 已开启：不限制数量，任何批都做预撞库"
    return (
        f"⚙️ <b>苹果 iM 预撞库</b>\n\n{body}\n\n点下面的按钮一键切换。\n\n"
        "────────────\n"
        f"🤖 <b>洗好的苹果自动入库</b>\n{save_line}\n\n"
        f"🔄 <b>群里否掉的号自动降级</b>\n{down_line}\n\n"
        f"📏 <b>预撞库数量门槛</b>\n{thr_line}\n"
        f"<i>改门槛：/预撞库 数量 8000（0 = 不限制）</i>"
    )


def _im_prewash_switch_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🟢 开启预撞库", callback_data="wash:im_prewash:on")
    b.button(text="🔴 关闭预撞库", callback_data="wash:im_prewash:off")
    b.button(text="🟢 开启自动入库", callback_data="wash:im_autosave:on")
    b.button(text="🔴 关闭自动入库", callback_data="wash:im_autosave:off")
    b.button(text="🟢 开启自动降级", callback_data="wash:im_downgrade:on")
    b.button(text="🔴 关闭自动降级", callback_data="wash:im_downgrade:off")
    b.button(text="📏 门槛 1000", callback_data="wash:imthr:1000")
    b.button(text="📏 门槛 5000", callback_data="wash:imthr:5000")
    b.button(text="📏 门槛 10000", callback_data="wash:imthr:10000")
    b.button(text="♾ 不限制", callback_data="wash:imthr:0")
    b.button(text="🧾 补录历史结果", callback_data="wash:backfill:start")
    b.adjust(2, 2, 2, 2, 1)
    return b.as_markup()


async def _show_im_prewash_switch(target, cq=None) -> None:
    with SessionLocal() as session:
        on = im_prewash.enabled(session)
    text = _im_prewash_status_text(on)
    markup = _im_prewash_switch_kb()
    if cq is not None:
        await _edit_or_answer(cq, text, reply_markup=markup)
        return
    await target.answer(text, reply_markup=markup)


@router.message(Command("预撞库", "im_prewash"))
async def im_prewash_switch_cmd(message: Message):
    """管理员：查看/切换预撞库，另可设置「多少行以上才做预撞库」。

    /预撞库              看状态（含当前门槛）
    /预撞库 数量 8000    设置门槛：本批 ≥8000 行才做预撞库
    /预撞库 数量 0       不限制（任何批都做）
    """
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        await message.answer(
            "⚠️ 这个命令只有管理员能用。\n"
            f"你的 Telegram ID：<code>{message.from_user.id}</code>",
            parse_mode="HTML",
        )
        return

    parts = (message.text or "").split()
    # /预撞库 数量 8000  或  /预撞库 8000
    if len(parts) >= 2:
        if parts[1] in ("数量", "门槛", "min"):
            raw = parts[2] if len(parts) > 2 else ""
        else:
            raw = parts[1]
        if raw:
            try:
                value = int(float(raw.replace(",", "").replace("，", "")))
            except ValueError:
                await message.answer("⚠️ 数量格式不对，例如：<code>/预撞库 数量 8000</code>", parse_mode="HTML")
                return
            with SessionLocal() as session:
                saved = im_prewash.set_min_rows(session, value)
                still_on = im_prewash.enabled(session)
            await message.answer(
                "✅ 已更新预撞库门槛："
                + (
                    f"本批 ≥ <b>{saved:,}</b> 行才做预撞库"
                    if saved
                    else "不限制数量（任何批都做预撞库）"
                ),
                parse_mode="HTML",
            )
            await _show_im_prewash_switch(message)
            return

    await _show_im_prewash_switch(message)


async def _set_im_prewash(on: bool) -> None:
    from database import set_config

    with SessionLocal() as session:
        set_config(session, "im_prewash", "1" if on else "0")


@router.callback_query(F.data.in_({"wash:im_prewash:on", "wash:im_prewash:off"}))
async def im_prewash_switch_callback(cq: CallbackQuery):
    from utils.roles import is_admin

    if not is_admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    on = (cq.data or "").endswith(":on")
    await _set_im_prewash(on)
    print(f"[im-pre] 管理员 {cq.from_user.id} {'开启' if on else '关闭'}预撞库")
    await cq.answer("已开启预撞库" if on else "已关闭预撞库")
    with SessionLocal() as session:
        still_on = im_prewash.enabled(session)
    await _edit_or_answer(
        cq, _im_prewash_status_text(still_on), reply_markup=_im_prewash_switch_kb()
    )


@router.callback_query(F.data.in_({"wash:im_autosave:on", "wash:im_autosave:off"}))
async def im_autosave_switch_callback(cq: CallbackQuery):
    """洗完的苹果要不要自动写进本地号码库。"""
    from database import set_config
    from utils.roles import is_admin

    if not is_admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    on = (cq.data or "").endswith(":on")
    with SessionLocal() as session:
        set_config(session, "im_autosave", "1" if on else "0")
        prewash_on = im_prewash.enabled(session)
    print(f"[im-lib] 管理员 {cq.from_user.id} {'开启' if on else '关闭'}自动入库")
    await cq.answer("已开启自动入库" if on else "已关闭自动入库")
    await _edit_or_answer(
        cq,
        _im_prewash_status_text(prewash_on, autosave=on),
        reply_markup=_im_prewash_switch_kb(),
    )


@router.callback_query(
    F.data.in_({"wash:im_downgrade:on", "wash:im_downgrade:off"})
)
async def im_downgrade_switch_callback(cq: CallbackQuery):
    """群里判定不是苹果的号，要不要在库里从「苹果」降级成「安卓」。"""
    from database import set_config
    from utils.roles import is_admin

    if not is_admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    on = (cq.data or "").endswith(":on")
    with SessionLocal() as session:
        set_config(session, "im_prewash_downgrade", "1" if on else "0")
        prewash_on = im_prewash.enabled(session)
    print(f"[im-lib] 管理员 {cq.from_user.id} {'开启' if on else '关闭'}自动降级")
    await cq.answer("已开启自动降级" if on else "已关闭自动降级")
    await _edit_or_answer(
        cq,
        _im_prewash_status_text(prewash_on, downgrade=on),
        reply_markup=_im_prewash_switch_kb(),
    )


@router.callback_query(F.data.startswith("wash:imthr:"))
async def im_prewash_threshold_callback(cq: CallbackQuery):
    """快捷设置预撞库门槛（1000 / 5000 / 10000 / 不限制）。"""
    from utils.roles import is_admin

    if not is_admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    raw = (cq.data or "").split(":")[-1]
    try:
        value = int(raw)
    except ValueError:
        await cq.answer("参数错误", show_alert=True)
        return
    with SessionLocal() as session:
        saved = im_prewash.set_min_rows(session, value)
        still_on = im_prewash.enabled(session)
    print(f"[im-pre] 管理员 {cq.from_user.id} 设置门槛 {saved}")
    await cq.answer(
        f"门槛已设为 {saved:,} 行" if saved else "已取消数量限制"
    )
    await _edit_or_answer(
        cq,
        _im_prewash_status_text(still_on, min_rows=saved),
        reply_markup=_im_prewash_switch_kb(),
    )


@router.callback_query(F.data == "admin:im_prewash")
async def im_prewash_toggle_from_panel(cq: CallbackQuery):
    """管理面板那个「🟢 预撞库：开」按钮：点一下直接切换，并刷新按钮文字。"""
    from utils.keyboards import admin_kb
    from utils.roles import is_admin, is_super_admin

    if not is_admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    with SessionLocal() as session:
        now_on = im_prewash.enabled(session)
    await _set_im_prewash(not now_on)
    print(
        f"[im-pre] 管理员 {cq.from_user.id} 面板切换预撞库："
        f"{'开→关' if now_on else '关→开'}"
    )
    await cq.answer("🔴 已关闭预撞库" if now_on else "🟢 已开启预撞库")
    try:
        await cq.message.edit_reply_markup(
            reply_markup=admin_kb(is_super=is_super_admin(cq.from_user.id))
        )
    except Exception as e:
        print(f"[im-pre] 刷新管理面板按钮失败：{e}")


# ---------------- 清空撞库号码库 ----------------

# 清空是重活（几千万行），同一时间只允许跑一个，避免连点触发两次 TRUNCATE
_IMDB_CLEAR_RUNNING = False


async def _imdb_clear_page() -> tuple:
    """号码库清空确认页（命令和管理面板共用同一份文案）。"""
    from database import count_phone_profiles

    def _read() -> dict:
        with SessionLocal() as session:
            return count_phone_profiles(session)

    # 3000 万行 count(*) 也要几秒，丢线程池，别把整个机器人卡住
    stat = await asyncio.to_thread(_read)
    if stat["total"] <= 0:
        return ("📭 撞库号码库现在是空的，不用清。", None)
    kb = InlineKeyboardBuilder()
    kb.button(
        text=f"🗑 确认清空 {stat['total']:,} 条", callback_data="wash:imdb_clear:yes"
    )
    kb.button(text="❌ 取消", callback_data="cancel")
    kb.adjust(1)
    text = (
        "⚠️ <b>清空撞库号码库</b>\n\n"
        f"当前库内：<b>{stat['total']:,}</b> 条"
        f"（苹果 {stat['apple']:,} / 安卓 {stat['android']:,}）\n\n"
        "清空以后：\n"
        "· 「🍎 苹果iM撞库」查不到任何号，会全部按安卓出结果；\n"
        "· 「🍎 苹果 iMessage」洗数据会暂时跳过本地预撞库，整份文件送群洗。\n\n"
        "<b>删除不可恢复</b>，确认请点下面的按钮（要重新导入用 /导入库）。"
    )
    return (text, kb.as_markup())


async def _show_imdb_clear(target, cq: CallbackQuery | None = None) -> None:
    """把清空确认页发出去：命令走 message.answer，面板按钮走回调查询。"""
    text, markup = await _imdb_clear_page()
    if cq is not None:
        if markup is None:
            # 库是空的：弹一句就行，别把管理面板那条消息改成提示
            await cq.answer("撞库号码库现在是空的，不用清。", show_alert=True)
            return
        await _edit_or_answer(cq, text, reply_markup=markup)
        return
    await target.answer(text, reply_markup=markup)


@router.message(Command("清空库", "imdb_clear", "清空撞库库"))
async def imdb_clear_cmd(message: Message, state: FSMContext):
    """管理员：清空撞库号码库（走二次确认，不可恢复）。"""
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        await message.answer(
            "⚠️ 这个命令只有管理员能用。\n"
            f"你的 Telegram ID：<code>{message.from_user.id}</code>",
            parse_mode="HTML",
        )
        return
    # 正在导入文件时先结束那个会话，否则后续发的文件还会被当成导入
    if await state.get_state() == AdminStates.imdb_import.state:
        await cleanup_state(state)
    await _show_imdb_clear(message)


@router.callback_query(F.data == "admin:imdb_clear")
async def imdb_clear_from_panel(cq: CallbackQuery):
    from utils.roles import is_admin

    if not is_admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    await _show_imdb_clear(cq.message, cq)


async def _safe_cq_edit(cq: CallbackQuery, text: str) -> None:
    """编辑消息失败（消息被删/内容没变）不能影响主流程，也不能静默失败。"""
    try:
        await cq.message.edit_text(text)
    except Exception as e:
        print(f"[imdb] 编辑消息失败：{e}")


@router.callback_query(F.data == "wash:imdb_clear:yes")
async def imdb_clear_confirm(cq: CallbackQuery):
    """真正执行清空：只有点了确认按钮才会删。

    注意顺序：先 answer + 先把消息改成「正在清空」，再丢线程池去删。
    3000 万行删除可能要几十秒，如果先删再应答，Telegram 那边早就转圈超时、
    删除又卡住事件循环，用户看到的就是「点了没反应」。
    """
    global _IMDB_CLEAR_RUNNING

    from database import clear_phone_profiles
    from utils.roles import is_admin

    if not is_admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    if _IMDB_CLEAR_RUNNING:
        await cq.answer("已经在清空中，请稍等…", show_alert=True)
        return

    # ① 立刻应答，转圈马上停
    await cq.answer("正在清空…")
    _IMDB_CLEAR_RUNNING = True
    # ② 先把消息改成进行中：就算后面删很久，用户也知道在动
    await _safe_cq_edit(
        cq,
        "⏳ <b>正在清空撞库号码库…</b>\n\n"
        "库大的话要几十秒（几千万行走 TRUNCATE，一般是秒级），请勿重复点击。",
    )

    def _run_clear() -> int:
        # 线程里自己开 session：SQLAlchemy 的 session 不能跨线程共用
        with SessionLocal() as session:
            return clear_phone_profiles(session)

    try:
        removed = await asyncio.to_thread(_run_clear)
    except Exception as e:
        print(f"[imdb] 清空号码库失败：{e}")
        await _safe_cq_edit(
            cq,
            "⚠️ <b>清空失败</b>\n\n"
            f"错误：<code>{html.escape(str(e)[:200])}</code>\n\n"
            "数据没有被清掉（或只清了一部分），可以再点一次；"
            "一直失败把这条错误发给技术。",
        )
        return
    finally:
        _IMDB_CLEAR_RUNNING = False

    # 库清空了：两个 count 缓存一起失效
    from services import im_prewash

    im_prewash.invalidate_library_cache()
    _invalidate_profile_total()

    print(f"[imdb] 管理员 {cq.from_user.id} 清空号码库，删除 {removed:,} 条")
    await _safe_cq_edit(
        cq,
        f"🗑 <b>撞库号码库已清空</b>\n\n共删除 <b>{removed:,}</b> 条。\n\n"
        "现在「苹果iM撞库」没有可查的号；苹果 iMessage 洗数据会自动跳过"
        "本地预撞库（整份送群洗）。\n"
        "要重新导入用 /导入库。",
    )


@router.message(AdminStates.imdb_import, F.document)
async def imdb_import_file(message: Message, state: FSMContext, bot: Bot):
    from services.file_ops import decode_bytes, read_file, sanitize_filename
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        return
    doc = message.document
    if doc.file_size and doc.file_size > settings.MAX_FILE_SIZE:
        await message.answer(
            "⚠️ 文件超过 19MB（Telegram 只给机器人下载 20MB 以内），改用链接方式：\n"
            "把文件传到任意直链后发 <code>/导入库 https://...</code>",
            parse_mode="HTML",
        )
        return

    workdir = get_workdir(message.from_user.id)
    name = sanitize_filename(doc.file_name or "import.txt")
    path = os.path.join(workdir, name)
    size_mb = (doc.file_size or 0) / 1024 / 1024
    lock = _import_lock()
    if lock.locked():
        tip = await message.answer(
            f"⏳ 已有文件在导入，这个（{size_mb:.1f}MB）排队等待…"
        )
    else:
        tip = await message.answer(f"⏳ 开始下载（{size_mb:.1f}MB）…")

    async with lock:
        await _do_import_file(message, bot, tip, doc, path, size_mb)


async def _do_import_file(message, bot, tip, doc, path, size_mb) -> None:
    """真正的导入逻辑，由 _import_lock 保证同一时间只跑一个。"""
    from services.file_ops import decode_bytes, read_file

    name = os.path.basename(path)


    def _say(text: str) -> None:
        """尽量编辑提示消息；失败就另发一条，保证用户看得到。"""
        async def _run():
            try:
                await tip.edit_text(text, parse_mode="HTML")
            except Exception:
                try:
                    await message.answer(text, parse_mode="HTML")
                except Exception:
                    pass
        return _run()

    try:
        print(f"[imdb] 下载开始 {name} {size_mb:.1f}MB", flush=True)
        file = await bot.get_file(doc.file_id)
        await bot.download_file(file.file_path, destination=path, timeout=600)
        print(f"[imdb] 下载完成 {name}", flush=True)
    except Exception as e:
        print(f"[imdb] 下载失败 {name}: {e}", flush=True)
        await _say(f"⚠️ 下载失败：{str(e)[:150]}")
        return

    await _say(f"⏳ 下载完成（{size_mb:.1f}MB），正在流式解析并写库（内存只占一个批次）…")
    try:
        stat = await asyncio.to_thread(_import_stream_into_db, path)
    except Exception as e:
        print(f"[imdb] 解析/写库失败: {e}", flush=True)
        await _say(f"⚠️ 解析失败：{str(e)[:150]}")
        return

    if not stat["rows"]:
        await _say("⚠️ 这个文件里没有识别到手机号。")
        return

    await _say(
        _import_report(stat)
        + "\n\n（可以继续发文件；全部发完发 <code>/完成导入</code>）"
    )


async def _send_android_only(
    cq: CallbackQuery, state: FSMContext, bot: Bot, prewash: dict
) -> None:
    """整批都不是苹果号：不送群洗（不产生费用），把结果直接发回给用户。

    给客户看的话术不能出现「撞库 / 预分 / 送群」这些内部词，
    否则一眼就看出来机器人背后做了本地库比对。
    """
    user_id = cq.from_user.id
    data = await state.get_data()
    history_code = gen_wash_code()
    wash_history.record(
        history_code, user_id, "苹果 iMessage", data.get("files") or [],
        prewash["stats"]["phones"], 0.0,
    )
    sent = 0
    for f in prewash.get("android_files") or []:
        try:
            name = f.get("delivery_name") or f["name"]
            await bot.send_document(
                chat_id=cq.message.chat.id,
                document=FSInputFile(f["path"], filename=f"{history_code}_{name}"),
                caption=f"✅ 你的洗数据已完成！\n原文件：{html.escape(f.get('source') or name)}",
            )
            sent += 1
        except Exception as e:
            print(f"[im-pre] 发送安卓文件失败 {f['name']}：{e}")

    stats = prewash["stats"]
    warn = "" if sent else "\n⚠️ 文件发送失败，请重新提交；如果一直失败请联系管理员。"
    await _edit_or_answer(
        cq,
        "🍎 <b>苹果 iMessage</b>\n\n"
        f"本批共 {stats['phones']:,} 个号码，处理完成。\n"
        "这批里没有可用的苹果号，<b>本次没有扣费</b>。\n\n"
        f"已发送 {sent} 份安卓结果。"
        + warn,
        reply_markup=menu_kb(user_id),
    )
    await cleanup_state(state)


async def _wash_submit_impl(
    cq: CallbackQuery,
    state: FSMContext,
    bot: Bot,
    svc_code: str = "im",
    svc_label: str = "🍎 苹果 iMessage",
) -> None:
    """提交整批文件：按总行数计费（档位越高单价越低），预扣费后转发到洗数据群。"""
    data = await state.get_data()
    files = list(data.get("files") or [])
    if not files:
        # 常见原因：机器人刚重启，内存里的上传状态丢了
        await cq.answer(
            "没找到上传的文件（可能是机器人刚重启）。\n请重新发一次文件再点开始洗数据。",
            show_alert=True,
        )
        return

    # 防重复提交：预撞库要读一遍文件，提交比原来慢，
    # 用户连点两次「确认扣费」会重复扣两次钱 —— 这段时间内直接拒掉。
    # 用时间戳而不是布尔标记：万一中途抛异常也不会把人永久锁住。
    import time as _time

    if _time.time() < float(data.get("submitting_until") or 0):
        await cq.answer(
            "这批文件正在提交中，请稍等，不要重复点击。", show_alert=True
        )
        return

    # 机器人 / 网页两条路共用一个「正在提交」锁：不然一个人网页点一下、
    # 机器人再发一次，两边都不知道对方在跑，会扣两次钱、跑两批任务。
    from utils import submit_guard as _guard

    left = _guard.try_begin(cq.from_user.id)
    if left > 0:
        await cq.answer(
            _guard.busy_text(left, "网页那边").replace("⚠️ ", ""), show_alert=True
        )
        return
    try:
        await _wash_submit_locked(cq, state, bot, svc_code, svc_label)
    finally:
        _guard.end(cq.from_user.id)


async def _wash_submit_locked(
    cq: CallbackQuery,
    state: FSMContext,
    bot: Bot,
    svc_code: str = "im",
    svc_label: str = "🍎 苹果 iMessage",
) -> None:
    import time as _time

    data = await state.get_data()
    files = list(data.get("files") or [])
    await state.update_data(submitting_until=_time.time() + 120)

    await _stop_upload_render(cq.from_user.id)

    # 苹果iM撞库：只查本地号码库，不经过小号，所以不走后面的转发流程
    if svc_code == "IMDB":
        await _run_collision(cq, state, bot, files)
        return

    # 小号没连上时直接拒绝提交。
    # 原因：bot.send_document 走的是 Bot API，小号在不在线都会成功，
    # 但这时没有任何客户端在监听，文件不会被转发到洗数据群 ——
    # 用户会看到「提交成功」，钱也扣了，实际却一点没洗。
    from utils import telethon_client as _tc

    if not (_tc.userbot and _tc.userbot.is_connected()):
        await cq.answer(
            "洗数据小号还没连上（正在重连或未登录），暂时不能提交。\n"
            "请等 1~2 分钟后再点「🚀 开始洗数据」；\n"
            "还没恢复的话，去「小号状态」点「🔑 强制接管并重连」。",
            show_alert=True,
        )
        return

    total_lines = sum(f["lines"] for f in files)
    total_phones = sum(f["phones"] for f in files)

    # 行数和手机号数量不一致，说明文件里不只有手机号
    invalid_files = [
        f["name"] for f in files if f.get("invalid_rows") or f["lines"] != f["phones"]
    ]
    if invalid_files:
        kb = InlineKeyboardBuilder()
        kb.button(text="🔙 返回文件清单", callback_data="wash:files")
        kb.button(text="❌ 取消", callback_data="cancel")
        bad_names = "\n".join(f"· {html.escape(name[:75])}" for name in invalid_files)
        await _edit_or_answer(
            cq,
            "⚠️ 以下文件中有行无法识别为一个手机号\n\n"
            f"{bad_names}\n\n"
            "可以返回清单移除这些文件，或整理后再上传。",
            reply_markup=kb.as_markup(),
        )
        return

    # 🍎 苹果 iMessage：先本地撞库拆分 —— 只把苹果号送去群洗，安卓号留在本地。
    # 安卓号送群洗是白花钱（本地库已经能判掉），而且用户要的苹果结果
            # 跟安卓结果本来就分开发；撞库安卓等群洗回来后归到各自原文件。
    submit_files = files
    prewash = None
    workdir = data.get("workdir") or get_workdir(cq.from_user.id)
    input_lines = total_lines  # 上传的原始行数（收费口径的基准）
    if svc_code == "im":
        # 这段是同步数据库检查：必须丢线程池，不能在事件循环里跑。
        # 之前直接在循环里 `count(*) where kind='苹果'`，几千万行又没有 kind 索引，
        # 一次要几秒到几十秒 —— 整个机器人被冻住，用户看到的就是「点了没反应」。
        def _precheck() -> tuple[bool, int]:
            with SessionLocal() as session:
                if not im_prewash.enabled(session):
                    return False, 0
                need = im_prewash.min_rows(session)
                # 档位：不到门槛就直接整批送群，省掉拆分和查库的时间
                if need and total_lines < need:
                    return False, need
                # 只问「库里有没有苹果号」，命中一行就返回，不做全表 count
                return im_prewash.has_apple_phones(session), need

        try:
            do_prewash, threshold = await asyncio.to_thread(_precheck)
        except Exception as e:
            print(f"[im-pre] 预撞库检查失败，按关闭处理：{e}")
            do_prewash, threshold = False, 0
        if not do_prewash:
            if threshold and total_lines < threshold:
                print(
                    f"[im-pre] 本次 {total_lines:,} 行 < 预撞库门槛 {threshold:,} 行，"
                    "直接整批送群洗"
                )
            else:
                print("[im-pre] 预撞库关闭或本地库没有苹果号，本次整批送群洗")
        if do_prewash:
            try:
                prewash = await asyncio.to_thread(
                    im_prewash.split_files, files, workdir
                )
            except Exception as e:
                print(f"[im-pre] 本地撞库预处理失败：{e}")
                await _edit_or_answer(
                    cq,
                    "⚠️ 文件预处理失败，这次<b>没有扣费</b>。\n\n"
                    "请重新点「🚀 开始洗数据」再试一次；还是不行就重新发一次文件。",
                    reply_markup=menu_kb(cq.from_user.id),
                )
                await cleanup_state(state)
                return

            stats = prewash["stats"]
            print(
                f"[im-pre] 拆分完成：输入 {stats['phones']:,} · "
                f"苹果 {stats['apple']:,} · 安卓 {stats['android']:,}"
            )
            if not prewash["apple_files"]:
                if stats["phones"] <= 0:
                    # 空文件/全是认不出的内容：没什么可洗的，别让用户以为在排队
                    await _edit_or_answer(
                        cq,
                        "⚠️ 这批文件里没有识别到手机号，没有可洗的数据。\n\n"
                        "请确认文件是一行一个手机号（可用「提取手机号」先整理一遍），"
                        "再重新上传。",
                        reply_markup=menu_kb(cq.from_user.id),
                    )
                    await cleanup_state(state)
                    return
                # 一个苹果号都没有：不用送群洗，也就没有费用
                await _send_android_only(cq, state, bot, prewash)
                return
            submit_files = prewash["apple_files"]
            # 收费按正常口径：用户上传多少行就收多少行（安卓号照样占行数，
            # 不因为只把苹果送去群洗而降档/少收）。
            total_lines = input_lines
            # 整份都是安卓、没送去群洗的那个文件，行数摊到第一个送群文件上：
            # 这样每个结果文件的分摊比例加起来仍然等于总行数，
            # 钱一分不少、配额也按真实行数累计。
            submitted_bill = sum(
                int(f.get("bill_lines") or f["lines"]) for f in submit_files
            )
            gap = max(0, total_lines - submitted_bill)
            if gap and submit_files:
                first = submit_files[0]
                first["bill_lines"] = int(
                    first.get("bill_lines") or first["lines"]
                ) + gap

    # 检查累计洗数据配额
    with SessionLocal() as session:
        quota = get_wash_quota(session)
        washed = get_washed_total(session)
    if quota > 0 and washed + total_lines > quota:
        await _edit_or_answer(
            cq,
            f"⚠️ 已达累计洗数据上限，无法继续洗！\n\n"
            f"累计已洗：{washed:,} 行\n"
            f"本次文件：{total_lines:,} 行\n"
            f"总配额：{quota:,} 行（剩余 {max(0, quota - washed):,} 行）\n\n"
            "超出配额的部分暂不能洗，请联系管理员。",
            reply_markup=menu_kb(cq.from_user.id),
        )
        await cleanup_state(state)
        return

    # 按「所选类型」计费：im 走阶梯价，其它类型按元/万行
    with SessionLocal() as session:
        cost = calc_wash_service_cost(session, svc_code, total_lines)
        balance = get_wash_balance(session, cq.from_user.id)
    quote = data.get("wash_quote") or {}
    if balance < cost or (quote and cost != quote["cost"]):
        await _show_wash_quote(cq, state, svc_code)
        return

    # 提交时预扣费用：防止并发任务透支余额；发送失败会退回
    with SessionLocal() as session:
        from database import deduct_wash_balance
        if not deduct_wash_balance(session, cq.from_user.id, cost):
            session.rollback()
            await _show_wash_quote(cq, state, svc_code)
            return

    user_id = cq.from_user.id

    # 生成7位随机码（字母+数字），保护用户隐私；整批文件共用同一个随机码
    random_code = gen_wash_code()

    with SessionLocal() as session:
        from database import set_config
        import time
        # 批量任务：把每个文件的行数存进 pending（第 5 段 JSON），
        # 回传时按“收到几个结果结算几份”，一直没回传的部分超时按比例退款。
        # 行数用计费口径（bill_lines = 源文件原始行数），退款才跟收费对得上。
        batch_map = json.dumps(
            {
                "files": [int(f.get("bill_lines") or f["lines"]) for f in submit_files],
                "charged": 0.0,
            },
            ensure_ascii=False,
        )
        set_config(
            session,
            f"wash_pending:{random_code}",
            f"{user_id}:{total_lines}:{cost}:{int(time.time())}:{batch_map}",
        )
        set_config(
            session,
            f"wash_code:{random_code}",
            f"{user_id}:{int(time.time())}",
        )

    # 读取小号信息
    with SessionLocal() as session:
        wash_chat_id = get_config(session, "wash_chat_id", "")
        alt_username = get_config(session, "alt_username", "")
        alt_user_id = get_config(session, "alt_user_id", "")
        alt_session = get_config(session, "alt_session", "")

    if (not alt_username or not alt_user_id) and alt_session:
        try:
            from telethon import TelegramClient
            from telethon.sessions import StringSession
            from config import settings as _settings
            temp_client = TelegramClient(StringSession(alt_session), _settings.TELETHON_API_ID, _settings.TELETHON_API_HASH)
            await temp_client.connect()
            me = await temp_client.get_me()
            alt_username = me.username or ""
            alt_user_id = str(me.id)
            with SessionLocal() as session:
                from database import set_config
                set_config(session, "alt_username", alt_username)
                set_config(session, "alt_user_id", alt_user_id)
            await temp_client.disconnect()
        except Exception as e:
            _refund_full_batch(user_id, total_lines, cost, random_code, "获取小号信息失败退款")
            await _edit_or_answer(cq, f"⚠️ 获取小号信息失败：{str(e)[:100]}\n\n费用已原路退回。")
            await cleanup_state(state)
            return

    if not alt_user_id:
        _refund_full_batch(user_id, total_lines, cost, random_code, "小号未登录退款")
        await _edit_or_answer(cq, "⚠️ 小号未登录，请先在管理面板登录小号。\n\n费用已原路退回。")
        await cleanup_state(state)
        return

    # 先固定每个结果的回传路由并保存源文件状态，避免小号很快回传时还没有归属信息。
    used_group_names: set[str] = set()
    for f in submit_files:
        clean_name = _clean_name_for_group(f["name"])
        stem, ext = os.path.splitext(clean_name)
        candidate = clean_name
        suffix = 2
        while im_prewash.clean_stem(candidate).casefold() in used_group_names:
            trailer = f"-{suffix}"
            candidate = f"{stem[:50 - len(trailer)]}{trailer}{ext}"
            suffix += 1
        f["wash_route_name"] = candidate
        used_group_names.add(im_prewash.clean_stem(candidate).casefold())

    if prewash:
        sent_routes = {f["name"]: f["wash_route_name"] for f in submit_files}
        android_sources = [
            {**source, "route": sent_routes.get(source.get("route") or "", "")}
            for source in prewash["source_files"]
        ]
        ok_state = await asyncio.to_thread(
            im_prewash.save_state,
            random_code,
            user_id,
            im_prewash.file_stem(files[0].get("name") or "result"),
            prewash.get("android") or [],
            len(submit_files),
            android_sources,
        )
        print(
            f"[im-pre] {random_code} 原始号码与回传路由按 {len(android_sources)} 个文件登记，"
            f"状态{'已登记' if ok_state else '登记失败'}"
        )
        if not ok_state:
            _refund_full_batch(user_id, total_lines, cost, random_code, "源文件登记失败退款")
            await _edit_or_answer(
                cq,
                "⚠️ 源文件登记失败，这次没有提交处理。\n\n费用已原路退回，请稍后重试。",
                reply_markup=menu_kb(user_id),
            )
            await cleanup_state(state)
            return
        saved_sent = await asyncio.to_thread(
            im_prewash.save_sent, random_code, prewash.get("apple") or [],
        )
        print(f"[im-pre] {random_code} 已登记送群苹果 {saved_sent:,} 个")

    if svc_code == "im":
        # 即使不预撞库，也要让快速回传的结果能触发自动入库和降级。
        _report_begin(random_code, len(submit_files), total_lines, total_phones, cost, svc_label)

    # 逐个转发给小号（文件名加随机码前缀，回传时靠它识别）
    sent_ok = 0
    send_error = None
    sent_names = []
    try:
        for f in submit_files:
            new_filename = f"{random_code}_{f['wash_route_name']}"
            await bot.send_document(
                chat_id=int(alt_user_id),
                document=FSInputFile(f["path"], filename=new_filename),
                caption=svc_code,
            )
            sent_ok += 1
            sent_names.append(new_filename)
            await asyncio.sleep(0.6)  # 连发多个文件，稍作间隔避免限流
        # 记下我们自己发出的源文件名：补发扫描要跳过它们（否则会把原文件当结果再发一遍）
        if sent_names:
            with SessionLocal() as session:
                from database import set_config
                set_config(
                    session,
                    f"wash_src:{random_code}",
                    json.dumps(sent_names, ensure_ascii=False),
                )
    except Exception as e:
        send_error = str(e)
        if sent_ok == 0:
            # 一个都没发出去：整单退款并作废
            _refund_full_batch(user_id, total_lines, cost, random_code, "发送失败退款")
            if "chat not found" in send_error.lower():
                tip = (
                    "⚠️ 小号还没和我们的机器人建立会话！\n\n"
                    "请用小号给我们的机器人发一条消息（比如发个 /start），然后再试。"
                )
            else:
                tip = f"⚠️ 转发给小号失败：{send_error[:100]}"
            await _edit_or_answer(cq, f"{tip}\n\n费用已原路退回。", reply_markup=menu_kb(user_id))
            await cleanup_state(state)
            return
        # 部分已发出：只退回未发出部分的费用，已发出的继续等回传结算
        sent_files = submit_files[:sent_ok]
        unsent_files = submit_files[sent_ok:]
        if sent_names:
            with SessionLocal() as session:
                from database import set_config

                set_config(
                    session,
                    f"wash_src:{random_code}",
                    json.dumps(sent_names, ensure_ascii=False),
                )
        if prewash:
            await asyncio.to_thread(
                im_prewash.set_active_routes,
                random_code,
                {f["wash_route_name"] for f in sent_files},
            )
        sent_total = sum(int(f.get("bill_lines") or f["lines"]) for f in sent_files)
        unsent_lines = sum(int(f.get("bill_lines") or f["lines"]) for f in unsent_files)
        refund = round(cost * unsent_lines / total_lines, 4)
        remain_cost = round(cost - refund, 4)
        with SessionLocal() as session:
            from database import WashOrder, add_wash_balance, set_config
            add_wash_balance(session, user_id, refund)
            session.add(
                WashOrder(
                    user_id=user_id,
                    filename="部分发送失败退款",
                    row_count=-unsent_lines,
                    cost=-refund,
                    type="refund",
                )
            )
            # 更新 pending：行数与费用都改为「已发出部分」，结算按已发出文件的比例分摊
            remain_map = json.dumps(
                {
                    "files": [
                        int(f.get("bill_lines") or f["lines"]) for f in sent_files
                    ],
                    "charged": 0.0,
                },
                ensure_ascii=False,
            )
            set_config(
                session,
                f"wash_pending:{random_code}",
                f"{user_id}:{sent_total}:{remain_cost}:{int(time.time())}:{remain_map}",
            )
            session.commit()
        names = [{"name": f.get("src") or f["name"]} for f in sent_files]
        wash_history.record(random_code, user_id, svc_label, names, sent_total, remain_cost)
        if svc_code == "im":
            if prewash:
                submitted_phones = await asyncio.to_thread(
                    im_prewash.read_files_phones, sent_files
                )
                await asyncio.to_thread(
                    im_prewash.save_sent, random_code, submitted_phones
                )
            source_count = len((im_prewash.load_state(random_code) or {}).get("sources") or [])
            expected_results = sent_ok + source_count
            _report_begin(
                random_code,
                sent_ok,
                sent_total,
                sent_total,
                remain_cost,
                svc_label,
                expected_results,
            )
        await _edit_or_answer(
            cq,
            f"⚠️ 转发到第 {sent_ok + 1} 个文件时失败：{send_error[:100]}\n\n"
            f"已发出 <b>{sent_ok}</b> 个文件（继续处理，完成后回传）；\n"
            f"未发出的 <b>{len(unsent_files)}</b> 个文件已退回 ¥{refund:.4f}。",
            reply_markup=menu_kb(user_id),
        )
        if svc_code == "im":
            try:
                prog_msg = await cq.message.answer(
                    f"⏳ <b>洗数据处理中</b>\n\n进度：<b>0/{sent_ok}</b> 请耐心等待。"
                )
                _progress_begin(random_code, sent_ok, prog_msg.chat.id, prog_msg.message_id)
            except Exception as e:
                print(f"[wash-progress] 登记部分发送任务进度失败: {e}")
                _progress_begin(random_code, sent_ok, 0, 0)
            await _progress_tick(bot, random_code)
        await cleanup_state(state)
        return

    if prewash:
        await asyncio.to_thread(
            im_prewash.set_active_routes,
            random_code,
            {f["wash_route_name"] for f in submit_files[:sent_ok]},
        )

    if prewash:
        stats = prewash["stats"]
        print(
            f"[im-pre] {random_code} 撞库安卓 {stats['android']:,} 个"
        )

    wash_history.record(random_code, user_id, svc_label, files, total_lines, cost)

    # 文案保持原样（用户要求别在提交成功的消息里加撞库解释）
    await _edit_or_answer(
        cq,
        f"✅ <b>已提交洗数据</b>\n\n"
        f"文件数：{sent_ok} 个\n"
        f"总行数：{total_lines:,} 行\n"
        f"扣除费用：¥{cost:.4f} 元\n"
        f"剩余余额：¥{balance - cost:.4f} 元\n\n"
        "────────────\n"
        "正在处理中，完成后会自动把结果发回给你，请稍等。",
        reply_markup=menu_kb(user_id),
    )
    # 单独发一条进度消息，后面每回传一个文件就编辑它
    try:
        prog_msg = await cq.message.answer(
            f"⏳ <b>洗数据处理中</b>\n\n进度：<b>0/{sent_ok}</b> 请耐心等待。"
        )
        _progress_begin(random_code, sent_ok, prog_msg.chat.id, prog_msg.message_id)
    except Exception as e:
        print(f"[wash-progress] 发送进度消息失败: {e}")
        _progress_begin(random_code, sent_ok, 0, 0)
    # 记录本批输入数据，全部回传后用来出统计报告
    # 「号码总数」按用户上传的号码算：报告里行数和号码数必须对得上，
    # 否则客户会追问「我传了 6 行怎么只有 2 个号」，等于把内部拆分暴露出去。
    expected_results = sent_ok
    if svc_code == "im":
        expected_results = (
            sent_ok + len(prewash.get("android_files") or [])
            if prewash
            else sent_ok
        )
    _report_begin(
        random_code,
        sent_ok,
        total_lines,
        total_phones if prewash else sum(int(f.get("phones") or 0) for f in submit_files),
        cost,
        svc_label,
        expected_results,
    )
    await _progress_tick(bot, random_code)
    await cleanup_state(state)


# ---------------- 监听小号回传的所有文件，判断是洗数据还是空号检测 ----------------

@wash_reply_router.message(F.document, FromAltUserFilter(), KnownResultCodeFilter())
async def alt_user_reply(message: Message, bot: Bot):
    """监听小号发回的文件，判断是洗数据还是空号检测，分别处理。"""
    doc = message.document
    if not doc:
        return

    import re
    from database import get_config
    filename = doc.file_name or "unnamed"
    caption = message.caption or ""
    search_text = filename + " " + caption
    print(f"📥 收到小号回传文件: 文件名={filename}, caption={caption[:50]}")

    # 判别规则：**先看映射，再看名字**。
    # 以前只看名字里有没有「号码检测」，所以客户把空号检测的结果拿去洗数据时，
    # 洗出来的 `zDsUkTm_号码检测-活跃号-11437-苹果-1316.txt` 会被当成空号检测结果，
    # 查 phone_check_code 查不到，就报「无法匹配用户」并把文件丢了。
    m_code = re.search(r"([a-zA-Z0-9]{5,10})_", search_text)
    code = m_code.group(1) if m_code else ""
    if not code:
        print(f"⚠️ 文件名里没有随机码，跳过: {filename}")
        return

    with SessionLocal() as session:
        wash_uid = get_config(session, f"wash_code:{code}", "")
        phone_uid = get_config(session, f"phone_check_code:{code}", "")
        wash_meta_raw = get_config(session, f"wash_meta:{code}", "")

    try:
        wash_service = str((json.loads(wash_meta_raw) or {}).get("service") or "")
    except Exception:
        wash_service = ""
    is_im_task = "imessage" in wash_service.lower()

    # 洗数据的结果一定带「苹果 / 安卓」标记（群里回传时加的）
    looks_washed = any(tok in filename for tok in ("苹果", "安卓"))
    is_wash = bool(wash_uid) and (looks_washed or not phone_uid)

    print(
        f"🔍 回传判别: code={code} wash={bool(wash_uid)} "
        f"phone={bool(phone_uid)} 像洗数据={looks_washed}"
    )

    if is_wash:
        random_code = code
        user_id_str = wash_uid
    elif phone_uid:
        # ---------------- 空号检测 ----------------
        random_code = code
        print(f"📱 空号检测结果: 随机码={random_code}")

        # 只发带分类的结果文件，不发源文件
        if not any(k in filename for k in ("活跃号", "空号", "沉默号", "风险号")):
            print(f"⚠️ 这不是空号检测的结果文件，跳过: {filename}")
            return

        user_id = int(str(phone_uid).split(":")[0])
        ok = await _send_document_retry(
            bot,
            user_id,
            doc.file_id,
            f"✅ 你的空号检测已完成！\n文件：{filename}",
        )
        if ok:
            print(f"✅ 已把空号检测结果发给用户 {user_id}")
            # 一次检测会回多个文件（活跃号/空号/沉默号/风险号），
            # 所以不能删映射，只打上 :done —— 后面的文件还要靠它路由，
            # 但「:done」的任务不再算待回，用户也不会被挡着。
            try:
                parts = str(phone_uid).split(":")
                uid_part = parts[0]
                ts_part = parts[1] if len(parts) > 1 else str(int(__import__("time").time()))
                with SessionLocal() as session:
                    set_config(
                        session,
                        f"phone_check_code:{code}",
                        f"{uid_part}:{ts_part}:done",
                    )
            except Exception as exc:
                print(f"[phonecheck] 标记任务完成失败：{exc}")
        else:
            await _alert_undelivered(bot, filename, random_code, user_id)
        return
    else:
        print(f"⚠️ 随机码 {code} 在洗数据和空号检测里都没找到对应任务")
        await _alert_unmatched(bot, filename, code)
        return

    # ---------------- 洗数据 ----------------
    print(f"🧺 洗数据结果: 随机码={random_code}")

    # 兼容两种格式：旧格式纯 user_id，新格式 "user_id:时间戳"
    user_id = int(user_id_str.split(":")[0])

    await _process_wash_document(
        bot, random_code, user_id, filename, caption, doc, is_im_task=is_im_task,
    )


async def _process_wash_document(
    bot, random_code: str, user_id: int, filename: str, caption: str, doc,
    *, is_im_task: bool, local_path: str | None = None,
) -> None:
    """Use the same file classification and delivery rules for live results and recovery."""
    im_state = im_prewash.load_state(random_code) if is_im_task else None
    by_source = isinstance((im_state or {}).get("sources"), list)

    async def result_phones():
        if local_path is None:
            return await _download_result_phones(bot, doc)
        from services.file_ops import decode_bytes, read_file
        from utils.phone_db import extract_numbers

        return await asyncio.to_thread(lambda: extract_numbers(decode_bytes(read_file(local_path))))

    original_name = _washed_original_name(filename)
    dkey = _delivery_key(doc, filename)
    dkey_size = _delivery_key_size(filename, getattr(doc, "file_size", 0))
    already_sent = _already_delivered(random_code, dkey) or _already_delivered(random_code, dkey_size)
    if already_sent and not (by_source and local_path):
        return

    phones = await result_phones() if im_prewash.needs_count_probe(filename) else None
    is_android = im_prewash.is_android_result(filename, caption, len(phones or []) or None)
    if is_android and already_sent:
        return
    if is_android:
        result_type = "安卓"
    elif is_im_task or "苹果" in filename or "苹果" in caption:
        result_type = "苹果"
    else:
        result_type = "洗数据"
    zero_apple = by_source and im_prewash.declares_no_apple(filename, caption)
    hold_for_residual = by_source and (is_android or zero_apple)
    sent = already_sent
    if not hold_for_residual and not sent:
        document = FSInputFile(local_path, filename=filename) if local_path else doc.file_id
        sent = await _send_document_retry(
            bot, user_id, document,
            f"✅ 你的洗数据已完成！\n结果类型：{result_type}\n原文件：{html.escape(original_name)}",
        )
        if sent:
            _remember_delivery(
                random_code, dkey, msg_id=getattr(sent, "message_id", None), chat_id=user_id
            )
        else:
            await _alert_undelivered(bot, filename, random_code, user_id)

    if hold_for_residual or sent:
        _remember_delivery(random_code, dkey)
        _remember_delivery(random_code, dkey_size)
        _progress_mark(random_code, dkey)
        if zero_apple:
            await asyncio.to_thread(
                im_prewash.confirm_source_result, random_code, original_name, no_apple=True
            )
        if not by_source or zero_apple or is_android:
            await _progress_tick(bot, random_code)

    if is_im_task and phones is None and (is_android or not zero_apple):
        phones = await result_phones()

    confirmed_source = None
    if is_im_task and not is_android and not zero_apple:
        if by_source:
            expected = im_prewash.apple_result_count(filename)
            parse_ok = bool(phones) and (expected is None or expected == len(phones))
            await asyncio.to_thread(
                im_prewash.add_washed_apple, random_code, phones, original_name, parse_ok
            )
            if parse_ok:
                await asyncio.to_thread(im_prewash.add_got, random_code, phones)
            if sent and parse_ok:
                confirmed_source = await asyncio.to_thread(
                    im_prewash.confirm_source_result, random_code, original_name
                )
                await _progress_tick(bot, random_code)
        await _remember_washed_apples(bot, doc, random_code, phones)
    elif is_im_task and is_android and phones:
        try:
            await asyncio.to_thread(
                im_prewash.ensure_state, random_code, user_id, im_prewash.clean_stem(original_name)
            )
            await asyncio.to_thread(
                im_prewash.add_washed_android, random_code, phones, original_name
            )
        except Exception as exc:
            print(f"[im-pre] 记录安卓结果失败（不影响交付）：{exc}")
        await _remember_rejected_apples(phones, random_code)

    if not sent or (by_source and confirmed_source is None):
        return
    try:
        settle_cost, settle_lines, done = await _settle_wash_result(
            random_code, user_id, original_name
        )
        print(f"💳 结算：{settle_lines} 行 / ¥{settle_cost}，本任务{'已结清' if done else '还有未回传部分'}")
    except Exception as exc:
        print(f"[wash] settle failed for {random_code}: {exc}")
        for admin_id in set(settings.ADMIN_IDS) | set(settings.SUPER_ADMIN_IDS):
            try:
                await bot.send_message(
                    admin_id,
                    "⚠️ <b>洗数据结算失败</b>\n\n"
                    f"用户：<code>{user_id}</code>\n"
                    f"随机码：<code>{random_code}</code>\n"
                    f"文件：<code>{html.escape(filename)}</code>\n"
                    f"错误：<code>{html.escape(str(exc)[:200])}</code>\n\n"
                    "文件已发给用户，只有账单没记上，请手动核对。",
                )
            except Exception:
                pass

    try:
        from utils.drops import notify_drop_chat, roll_drop
        with SessionLocal() as session:
            drop_days = roll_drop(session, user_id, "洗数据", is_wash=True)
        if drop_days:
            await notify_drop_chat(bot, user_id, "洗数据", drop_days)
    except Exception:
        pass


# ---------------- 超时退款：管理员审批 ----------------

REFUND_TTL_NOTES = (
    "任务超过保留期没回传结果，钱暂时原留在账上，等你点「允许退款」才真的退。"
)


def _refund_req_kb(code: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✅ 允许退款", callback_data=f"wash:refund:ok:{code}")
    b.button(text="⛔ 不退（作废）", callback_data=f"wash:refund:no:{code}")
    b.adjust(2)
    return b.as_markup()


def _refund_req_text(item: dict) -> str:
    return (
        "💸 <b>超时退款待审批</b>\n\n"
        f"· 任务码：<code>{item.get('code')}</code>\n"
        f"· 用户：<code>{item.get('uid')}</code>\n"
        f"· 未回传行数：{int(item.get('lines') or 0):,}\n"
        f"· 应退金额：<b>¥{float(item.get('amount') or 0):.4f}</b>\n\n"
        f"{REFUND_TTL_NOTES}\n\n"
        "点下面按钮决定：允许退款 / 不退作废。"
    )


@router.callback_query(F.data.startswith("wash:refund:"))
async def wash_refund_decide(cq: CallbackQuery):
    from utils.roles import is_admin

    if not is_admin(cq.from_user.id):
        await cq.answer("没有权限。", show_alert=True)
        return
    parts = (cq.data or "").split(":")
    if len(parts) < 4:
        await cq.answer("参数错误", show_alert=True)
        return
    action, code = parts[2], parts[3]

    if action == "ok":
        res = await asyncio.to_thread(database_approve_refund, code)
        if not res.get("ok"):
            await cq.answer(f"退款失败：{res.get('reason')}", show_alert=True)
            return
        await cq.answer("已退款")
        await _edit_or_answer(
            cq,
            f"✅ <b>已退款</b>\n\n任务 <code>{code}</code>："
            f"¥{float(res.get('amount') or 0):.4f} 已退回用户 "
            f"<code>{res.get('uid')}</code>。",
        )
    else:
        ok = await asyncio.to_thread(database_reject_refund, code)
        await cq.answer("已作废（不退款）" if ok else "请求不存在")
        await _edit_or_answer(
            cq,
            f"⛔ <b>已作废</b>\n\n任务 <code>{code}</code> 不退款，"
            "记录已清理。",
        )


def database_approve_refund(code: str) -> dict:
    from database import approve_refund

    return approve_refund(code)


def database_reject_refund(code: str) -> bool:
    from database import reject_refund

    return reject_refund(code)


@router.message(Command("退款待审", "refunds"))
async def wash_refund_list_cmd(message: Message):
    """管理员：查看待审批的超时退款。"""
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        return

    from database import list_refund_requests

    with SessionLocal() as session:
        items = list_refund_requests(session)
    if not items:
        await message.answer("✅ 没有待审批的超时退款。")
        return
    lines = [f"💸 <b>待审批退款：{len(items)} 笔</b>", ""]
    for it in items[:10]:
        lines.append(
            f"· <code>{it.get('code')}</code> · 用户 {it.get('uid')} · "
            f"¥{float(it.get('amount') or 0):.4f}（{int(it.get('lines') or 0):,} 行）"
        )
    if len(items) > 10:
        lines.append(f"… 还有 {len(items) - 10} 笔")
    lines.append("")
    lines.append("点消息里的按钮审批，或等后台推送。")
    kb = InlineKeyboardBuilder()
    for it in items[:5]:
        kb.button(
            text=f"¥{float(it.get('amount') or 0):.2f} 允许",
            callback_data=f"wash:refund:ok:{it.get('code')}",
        )
    kb.adjust(1)
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=kb.as_markup())


@router.message(Command("降级", "downgrade"))
async def wash_downgrade_cmd(message: Message):
    """管理员：把某个任务里「群里判定不是苹果」的号，在库里降级成安卓。

    /降级 sEbOXtv        只看：这批有多少号、库里还有多少标着苹果
    /降级 sEbOXtv 执行    真的改（不看自动开关，手动优先）
    """
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        return

    parts = (message.text or "").split()
    code = parts[1].strip().lstrip("#") if len(parts) > 1 else ""
    do_apply = len(parts) > 2 and parts[2] in ("执行", "apply", "yes", "确认")
    if not code:
        await message.answer(
            "🍎 <b>手动降级</b>\n\n"
            "用法：<code>/降级 sEbOXtv</code>（只看）\n"
            "<code>/降级 sEbOXtv 执行</code>（真的改库）",
            parse_mode="HTML",
        )
        return

    phones = await asyncio.to_thread(im_prewash.washed_android, code)
    if not phones:
        await message.answer(
            f"❓ 任务 <code>{code}</code> 里没有记录「洗完安卓」的号码。\n\n"
            "可能群里没回安卓那份、或结果没解析到号码；"
            "也可以用 <code>/对账 " + code + "</code> 看送群/回来的对比。",
            parse_mode="HTML",
        )
        return

    if do_apply:
        res = await asyncio.to_thread(_downgrade_rejected_apples, phones)
        await message.answer(
            f"✅ 已处理 <b>{int(res.get('checked') or 0):,}</b> 个号码，"
            f"其中 <b>{int(res.get('downgraded') or 0):,}</b> 个从苹果改成安卓。",
            parse_mode="HTML",
        )
        return

    # 只看：数一下库里还有多少是苹果
    def _count_still_apple() -> int:
        from database import PhoneProfile

        n = 0
        items = list(dict.fromkeys(phones))
        with SessionLocal() as session:
            for i in range(0, len(items), 2000):
                part = items[i : i + 2000]
                n += int(
                    session.query(PhoneProfile)
                    .filter(
                        PhoneProfile.phone.in_(part),
                        PhoneProfile.kind == "苹果",
                    )
                    .count()
                )
        return n

    still = await asyncio.to_thread(_count_still_apple)
    await message.answer(
        f"🍎 <b>降级预检 {code}</b>\n\n"
        f"· 这批「洗完安卓」：<b>{len(phones):,}</b> 个\n"
        f"· 库里仍标着苹果：<b>{still:,}</b> 个\n\n"
        + (
            f"要降级就发：<code>/降级 {code} 执行</code>"
            if still
            else "✅ 这些号已经都是安卓了，不用再降。"
        ),
        parse_mode="HTML",
    )


@router.message(Command("对账", "reconcile"))
async def wash_reconcile_cmd(message: Message):
    """管理员：查一个任务的「送群 vs 回来」对账，必要时手动降级。

    /对账 4klbOa        只看数据（不动库）
    /对账 4klbOa 降级    立刻按对账结果把被否掉的号降级成安卓
    """
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        return

    parts = (message.text or "").split()
    code = parts[1].strip().lstrip("#") if len(parts) > 1 else ""
    apply_now = len(parts) > 2 and parts[2] in ("降级", "apply", "yes")
    if not code:
        await message.answer(
            "🧮 <b>对账</b>\n\n"
            "用法：<code>/对账 4klbOa</code>（只看）\n"
            "<code>/对账 4klbOa 降级</code>（按结果降级）",
            parse_mode="HTML",
        )
        return

    with SessionLocal() as session:
        flag = (get_config(session, "im_prewash_downgrade", "1") or "1").strip().lower()
        switch_off = flag in ("0", "false", "off", "no", "关", "关闭")
        has_state = im_prewash.state_exists(code)

    stat = await asyncio.to_thread(im_prewash.reconcile_rejects, code)
    sent, got = int(stat.get("sent") or 0), int(stat.get("got") or 0)
    rejects = stat.get("rejects") or []
    unexpected = stat.get("unexpected") or []

    lines = [f"🧮 <b>对账 {code}</b>", ""]
    lines.append(f"· 送群苹果：<b>{sent:,}</b>")
    lines.append(f"· 回来苹果：<b>{got:,}</b>")
    lines.append(f"· 被否掉：<b>{len(rejects):,}</b>")
    if unexpected:
        lines.append(f"· ⚠️ 回来但没送过：{len(unexpected):,}")
    lines.append(f"· 自动降级开关：{'🔴 关闭' if switch_off else '🟢 开启'}")
    lines.append(f"· 任务状态文件：{'有' if has_state else '没有'}")
    lines.append("")

    if not sent:
        lines.append(
            "❓ <b>没有送群清单</b>：这单要么没走预撞库（低于门槛/库没苹果号），\n"
            "要么送群清单已经过期清理。这种情况本来就无法对账。"
        )
    elif not got:
        lines.append(
            "⏳ 还没记录到回来的苹果（结果可能还没回传，或回传文件没解析出号码）。"
        )
    elif unexpected:
        lines.append("⚠️ 数据对不上（回来的号里有没送过的），建议人工核对，不要盲目降级。")
    elif not rejects:
        lines.append("✅ 送群的号全部回成了苹果，没有需要降级的。")
    elif apply_now:
        res = await asyncio.to_thread(_downgrade_rejected_apples, rejects)
        lines.append(
            f"✅ 已降级 <b>{int(res.get('downgraded') or 0):,}</b> 个"
            f"（检查 {int(res.get('checked') or 0):,} 个）"
        )
        try:
            await asyncio.to_thread(im_prewash.clear_rejects, code)
        except Exception:
            pass
    else:
        lines.append(f"👇 要降级这 {len(rejects):,} 个，发：<code>/对账 {code} 降级</code>")

    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("交付", "delivery", "查交付"))
async def wash_delivery_query(message: Message, bot: Bot):
    """管理员：查某个任务的结果到底发出去没有 —— **会去 Telegram 实查那条消息还在不在**。

    不带参数时列出最近 10 个任务，方便照着码查。
    """
    from utils.roles import is_admin

    if not is_admin(message.from_user.id):
        return

    parts = (message.text or "").split(maxsplit=1)
    code = parts[1].strip().lstrip("#") if len(parts) > 1 else ""

    if not code:
        await message.answer(
            "🔎 <b>查交付</b>\n\n"
            "用法：<code>/交付 4klbOa</code>"
            "（任务随机码，就是结果文件名开头那串）\n\n"
            f"{await asyncio.to_thread(_recent_tasks_text)}",
            parse_mode="HTML",
        )
        return

    if not re.fullmatch(r"[A-Za-z0-9]{5,10}", code):
        await message.answer("⚠️ 任务码格式不对，应该是 5~10 位字母数字。")
        return

    lines, files = await asyncio.to_thread(_delivery_report_parts, code)

    # 真去 Telegram 核一遍：拿 message_id 试探那条消息还在不在
    probe_lines: list[str] = []
    for item in files:
        name = item.get("name") or "?"
        chat_id = int(item.get("chat_id") or 0)
        msg_id = int(item.get("msg_id") or 0)
        if not (chat_id and msg_id):
            probe_lines.append(f"   - <code>{html.escape(name)}</code>：实查跳过（老任务没存消息 ID）")
            continue
        verdict = await _probe_message(bot, chat_id, msg_id)
        probe_lines.append(
            f"   - <code>{html.escape(name)}</code>：{verdict}（chat {chat_id} / msg {msg_id}）"
        )

    text = "\n".join(
        lines + (["", "🔍 <b>Telegram 实查</b>", *probe_lines] if probe_lines else [])
    )
    await message.answer(text, parse_mode="HTML")


async def _probe_message(bot, chat_id: int, message_id: int) -> str:
    """拿 Telegram 实查：这条消息现在还在不在客户聊天里。

    用「把回复键盘设成空」这种无副作用的编辑去试探：
    · 成功 / message is not modified → 消息还在；
    · message to edit not found → 消息不在了（被删、被撤回，或压根没发进去）；
    · chat not found / bot was blocked → 用户把机器人拉黑了，聊天不可用。
    """
    from aiogram.exceptions import TelegramBadRequest

    try:
        await bot.edit_message_reply_markup(
            chat_id=chat_id, message_id=message_id, reply_markup=None
        )
        return "✅ 实查：消息还在客户聊天里"
    except TelegramBadRequest as e:
        msg = str(e).lower()
        if "message is not modified" in msg:
            return "✅ 实查：消息还在客户聊天里"
        if "message to edit not found" in msg or "message not found" in msg:
            return "❌ 实查：聊天里找不到这条消息（被删/撤回，或没发进去）"
        if "chat not found" in msg:
            return "⚠️ 实查：聊天查不到（用户可能注销/删了会话）"
        if "blocked" in msg:
            return "⚠️ 实查：用户把机器人拉黑了，消息送不到"
        return f"⚠️ 实查失败：{str(e)[:60]}"
    except Exception as e:
        return f"⚠️ 实查失败：{type(e).__name__}: {str(e)[:40]}"


def _recent_tasks_text(limit: int = 10) -> str:
    """最近若干个洗数据任务（按 wash_code 里的时间戳倒序）。"""
    import datetime as _dt

    from database import AppConfig

    rows: list[tuple[float, str, str]] = []
    try:
        with SessionLocal() as session:
            for row in session.scalars(
                select(AppConfig).where(AppConfig.key.like("wash_code:%"))
            ):
                key = row.key or ""
                code = key.split(":", 1)[-1]
                parts = (row.value or "").split(":")
                ts = float(parts[1]) if len(parts) == 2 and parts[1].isdigit() else 0.0
                rows.append((ts, code, parts[0] if parts else ""))
    except Exception as e:
        return f"⚠️ 读取任务列表失败：{type(e).__name__}"
    if not rows:
        return "（还没有洗数据任务）"
    rows.sort(reverse=True)
    out = ["<b>最近任务</b>（时间 · 任务码 · 用户）"]
    for ts, code, uid in rows[:limit]:
        when = _dt.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else "—"
        out.append(f"· {when} · <code>{code}</code> · {uid or '?'}")
    return "\n".join(out)


def _delivery_report_parts(code: str) -> tuple[list[str], list[dict]]:
    """服务器侧的交付记录（谁、提交了什么、发了几份），外加每条文件的可查信息。"""
    import datetime as _dt

    from sqlalchemy import func as _func

    from database import AppConfig, get_config

    with SessionLocal() as session:
        owner = get_config(session, f"wash_code:{code}", "")
        meta_raw = get_config(session, f"wash_meta:{code}", "")
        pending = get_config(session, f"wash_pending:{code}", "")
        sent_counts = int(
            session.scalar(
                select(_func.count())
                .select_from(AppConfig)
                .where(AppConfig.key.like(f"wash_sent:{code}:%"))
            )
            or 0
        )
        file_rows = list(
            session.scalars(
                select(AppConfig)
                .where(AppConfig.key.like(f"wash_file:{code}:%"))
                .order_by(AppConfig.key)
            )
        )
        prog = int(
            session.scalar(
                select(_func.count())
                .select_from(AppConfig)
                .where(AppConfig.key.like(f"wash_prog:{code}:%"))
            )
            or 0
        )

    user_id = (owner.split(":")[0] if owner else "") or "?"
    # 带上管理员给这个用户写的备注，查单时一眼知道是谁
    user_note = ""
    try:
        if user_id.isdigit():
            from database import User as _User

            with SessionLocal() as session:
                u = session.get(_User, int(user_id))
                user_note = (u.note or "") if u is not None else ""
    except Exception:
        user_note = ""
    meta: dict = {}
    try:
        meta = json.loads(meta_raw) if meta_raw else {}
    except Exception:
        meta = {}

    def _when(ts) -> str:
        try:
            return _dt.datetime.fromtimestamp(float(ts)).strftime("%m-%d %H:%M:%S")
        except Exception:
            return "—"

    files: list[dict] = []
    lines = [f"🔎 <b>任务 {code}</b>", "", f"· 用户：<code>{user_id}</code>"]
    if user_note:
        lines.append(f"· 备注：{html.escape(user_note)}")
    if meta:
        lines.append(
            f"· 类型：{html.escape(str(meta.get('service') or '?'))}｜"
            f"提交 {int(meta.get('files') or 0)} 个文件 / "
            f"{int(meta.get('lines') or 0):,} 行 / "
            f"¥{float(meta.get('cost') or 0):.4f}"
        )
        lines.append(f"· 提交时间：{_when(meta.get('ts'))}")
    elif user_id != "?":
        # 任务结算完会删掉 wash_meta，这是正常现象，别让人以为码错了
        lines.append("· 提交记录：已随任务结算清理（正常现象）")
    else:
        lines.append("· （查不到这个任务：任务码可能不对，或数据已过期）")

    lines.append(f"· 服务端记录：<b>{sent_counts}</b> 个结果已投递（日志 {len(file_rows)} 条）")
    for row in file_rows[:12]:
        try:
            data = json.loads(row.value or "{}")
            name = str(data.get("key") or "").split("|")[0]
            lines.append(f"   - <code>{html.escape(name)}</code> · {_when(data.get('ts'))}")
            files.append(
                {
                    "name": name,
                    "msg_id": data.get("msg_id") or 0,
                    "chat_id": data.get("chat_id") or 0,
                }
            )
        except Exception:
            continue
    if len(file_rows) > 12:
        lines.append(f"   - … 还有 {len(file_rows) - 12} 个")

    lines.append(f"· 进度推送记录：{prog} 条")
    if pending:
        bits = pending.split(":")
        lines.append(f"· 结算：<b>未完待续</b>（剩余 {bits[2] if len(bits) > 2 else '?'}）")

    if not meta and not sent_counts:
        verdict = "❓ 查不到这个任务（码错了，或超过保留期被清掉）"
    elif sent_counts == 0 and prog == 0:
        verdict = "⏳ 服务端没有收到任何结果（可能仍在洗，或群里没回传）"
    elif sent_counts == 0:
        verdict = "⚠️ 有回传记录但一个都没发出去（补发扫描每 60 秒会重试一次）"
    elif pending:
        verdict = "🔸 部分已送达，任务还没结算完（等剩余结果回传）"
    elif not any(f.get("msg_id") for f in files):
        verdict = (
            "✅ 服务端记录：都已发出（但这单没有消息 ID，没法去 Telegram 实查；"
            "新任务会自动存，到时候能实查）"
        )
    else:
        verdict = "✅ 服务端记录：所有已回传的结果都发出去了（见下面 Telegram 实查）"
    lines.append("")
    lines.append(verdict)
    return lines, files


def _delivery_report_text(code: str) -> str:
    """只要文本的老接口（测试与旧调用用）。"""
    lines, _files = _delivery_report_parts(code)
    return "\n".join(lines)


@router.message(Command("resend", "补发"))
async def wash_resend_cmd(message: Message, bot: Bot):
    """管理员手动补发：/resend [随机码]

    不带随机码：立刻扫一轮洗数据群，把漏掉的结果文件补发，并回报扫描情况；
    带随机码：只处理这个任务。
    任何情况下都会回复（不是管理员也会说明原因），不会静默无响应。
    """
    from utils.roles import is_admin
    from utils import wash_resend as rs

    if not is_admin(message.from_user.id):
        await message.answer(
            "⚠️ 这个命令只有管理员能用。\n"
            f"你的 Telegram ID：<code>{message.from_user.id}</code>"
        )
        return

    parts = (message.text or "").split(maxsplit=1)
    only = parts[1].strip() if len(parts) > 1 else ""
    try:
        notice = await message.answer("🔍 正在扫描洗数据群…")
    except Exception:
        notice = None
    try:
        # 不带随机码 = 只检查、不发送（避免把已经发过的历史文件再发一遍）；
        # 带随机码 = 真的补发这个任务，不要求任务记录还在
        stat = await rs._scan(
            bot,
            only_code=only or None,
            require_pending=not bool(only),
            dry_run=not bool(only),
        )
        text = rs.format_report(stat)
    except Exception as e:
        text = f"⚠️ 扫描失败：<code>{html.escape(str(e)[:300])}</code>"
    if notice is not None:
        try:
            await notice.edit_text(text)
            return
        except Exception:
            pass
    await message.answer(text)


# 也挂到最先注册的回传路由上：确保 /resend 不会被任何其它路由抢先吃掉
wash_reply_router.message.register(wash_resend_cmd, Command("resend", "补发"))


# ---------------- 兜底：文件没被任何功能接住 ----------------
# 放在 wash.router 末尾（wash 是最先注册回传、最后注册普通路由的），
# 只有在所有功能的状态处理器都没匹配时才会走到这里。
# 典型场景：点了「上传文件」后机器人重启，内存里的上传状态丢失，
# 用户再发文件就没人接——以前是完全没反应，现在给出明确提示。

@router.message(F.document)
async def document_fallback(message: Message, state: FSMContext):
    await cleanup_state(state)
    await message.answer(
        "⚠️ <b>没认出这个文件要做什么</b>\n\n"
        "可能是刚才机器人重启，上传状态丢了。\n"
        "请从主菜单重新选择功能，再发文件：\n\n"
        "· 洗数据：主菜单 → 🧼 洗数据 → 📤 上传文件洗数据\n"
        "· 其它功能：主菜单里点对应按钮，再发文件",
        reply_markup=menu_kb(message.from_user.id),
    )
