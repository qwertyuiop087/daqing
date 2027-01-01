"""共享辅助函数：临时目录、清理、会员门槛、批量发文件。"""
import asyncio
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from aiogram import exceptions
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, InputMediaDocument, Message

from config import settings
from database import SessionLocal, User, get_or_create_user, is_member
from utils.keyboards import buy_prompt_kb, menu_kb

_RAILWAY_BOT_CACHE = Path("/data/telegram-bot-api/work")


def get_workdir(tg_id: int) -> str:
    """为单个用户操作创建独立临时目录。"""
    return tempfile.mkdtemp(prefix=f"bot_{tg_id}_")


def release_image_cache(workdir: str, filename: str | None = None) -> None:
    """Remove a shared-cache path only when it still points to our own hard link."""
    root = Path(workdir)
    reference = root / "image-cache-refs.json"
    if settings.TELEGRAM_LOCAL_API_URL and reference.is_file():
        cache = _RAILWAY_BOT_CACHE.resolve()
        try:
            files = json.loads(reference.read_text(encoding="utf-8"))
            if not isinstance(files, dict):
                files = {}
            for local_name, cached_path in files.items():
                if filename is not None and local_name != filename:
                    continue
                if (local_name not in ("source.zip", "source.rar")
                        and re.fullmatch(r"paired-[0-9a-f]{12}\.txt", local_name) is None):
                    continue
                cached = Path(cached_path).resolve()
                if cached.is_relative_to(cache):
                    try:
                        if cached.samefile(root / local_name):
                            cached.unlink()
                    except OSError:
                        pass
        except (ValueError, TypeError, OSError):
            pass


def remove_workdir(workdir: str) -> None:
    """Release a task's private files and its exact image cache entries."""
    release_image_cache(workdir)
    shutil.rmtree(workdir, ignore_errors=True)


def is_benign_update_error(exc: BaseException) -> bool:
    """这些异常是用户操作造成的正常现象，不需要当故障告警管理员。

    典型：用户连点同一个按钮，机器人把一条消息改成「和现在完全一样」的内容，
    Telegram 会返回 400 message is not modified —— 这在业务上毫无问题。
    """
    text = str(exc).lower()
    benign_markers = (
        "message is not modified",       # 连点同一按钮 / 重复刷新同一页
        "message can't be edited",       # 超过 48 小时的老消息
        "message to edit not found",     # 消息被删除后点旧按钮
        "query is too old",              # 回调过期（点太久以前的按钮）
        "message_id_invalid",
    )
    return any(marker in text for marker in benign_markers)


def is_network_error(exc: BaseException) -> bool:
    """是否是「连不上 Telegram」这类网络异常（不是代码 bug）。

    典型：Connection reset by peer、Cannot connect to host api.telegram.org、
    ClientConnectorError、ServerDisconnectedError、超时。
    """
    name = type(exc).__name__.lower()
    if "network" in name or "connector" in name or "timeout" in name:
        return True
    text = f"{type(exc).__name__} {exc}".lower()
    markers = (
        "cannot connect to host",
        "connection reset by peer",
        "clientconnectorerror",
        "serverdisconnectederror",
        "connection aborted",
        "network is unreachable",
        "temporary failure in name resolution",
        "getaddrinfo failed",
        "timed out",
        "timeout",
        "ssl",
        "api.telegram.org",
    )
    return any(m in text for m in markers)


async def cleanup_state(state: FSMContext) -> None:
    """清除状态并删除该操作产生的临时文件。

    若状态里挂着小号登录用的临时 Telethon 客户端（管理员中途放弃登录），
    一并断开，避免连接泄漏。
    """
    data = await state.get_data()
    workdir = data.get("workdir")
    if workdir and os.path.isdir(workdir):
        remove_workdir(workdir)
    client = data.get("alt_client")
    if client is not None:
        try:
            await client.disconnect()
        except Exception:
            pass
    await state.clear()


async def reply_event(event, text: str, reply_markup=None):
    """统一回复 Message / CallbackQuery。"""
    if isinstance(event, CallbackQuery):
        await event.answer()
        return await event.message.answer(text, reply_markup=reply_markup)
    return await event.answer(text, reply_markup=reply_markup)


async def ensure_member(event) -> User | None:
    """会员门槛：未开通/已到期则提示并返回 None。"""
    with SessionLocal() as session:
        user = get_or_create_user(
            session,
            event.from_user.id,
            event.from_user.username or "",
            event.from_user.first_name or "",
        )
        if is_member(user):
            return user

    text = (
        "❌ <b>未开通会员</b>\n\n"
        "您还未开通会员或会员已到期。\n"
        "购买会员后即可使用普通会员功能（已有卡密可点下方兑换）。"
    )
    if isinstance(event, CallbackQuery):
        await event.answer()
        await event.message.answer(text, reply_markup=buy_prompt_kb())
    else:
        await event.answer(text, reply_markup=buy_prompt_kb())
    return None


async def _send_group_retry(message: Message, group: list) -> None:
    """发送媒体组，遇到限流自动等待重试。"""
    for _ in range(4):
        try:
            await message.answer_media_group(group)
            return
        except exceptions.TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
    # 多次重试仍失败，向上抛出让调用方退化为逐个发送
    raise RuntimeError("media group send failed")


async def _send_document_retry(message: Message, path: str, name: str) -> None:
    """发送单个文件，遇到限流自动等待重试。"""
    for _ in range(4):
        try:
            await message.answer_document(FSInputFile(path, filename=name))
            return
        except exceptions.TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
    raise RuntimeError("document send failed")


async def send_files_in_batches(
    message: Message, files: list[tuple[str, str]], batch: int | None = None
) -> int:
    """批量发送文件：files 为 [(本地路径, 展示文件名)]。

    每 batch 个（默认 10，Telegram 媒体组上限）一起发送，
    批次之间停顿规避限流；遇到「Too Many Requests」自动等待重试。
    媒体组整体失败时退化为逐个发送，避免整批丢失。

    返回发送失败的文件数量（0 = 全部成功），调用方可据此提示用户。
    """
    if not files:
        return 0
    failed = 0
    batch = batch or settings.MAX_BATCH_FILES
    if len(files) == 1:
        path, name = files[0]
        try:
            await _send_document_retry(message, path, name)
        except Exception:
            failed += 1
        return failed
    for i in range(0, len(files), batch):
        group = [
            InputMediaDocument(media=FSInputFile(path, filename=name))
            for path, name in files[i:i + batch]
        ]
        try:
            await _send_group_retry(message, group)
        except Exception:
            # 媒体组整体失败（如个别文件异常）：退化为逐个发送
            for path, name in files[i:i + batch]:
                try:
                    await _send_document_retry(message, path, name)
                except Exception:
                    failed += 1
        # 批次之间停顿，规避 Telegram 限流（关键修复：超过 10 份时第二组不会再被限流打断）
        if i + batch < len(files):
            await asyncio.sleep(2.5)
    return failed


async def send_menu(message: Message, text: str) -> None:
    """发送主菜单。"""
    await message.answer(text, reply_markup=menu_kb(message.from_user.id))

# ---------------- 按用户的串行锁 ----------------
# 媒体组/多选上传时，Telegram 会把多个文件几乎同时推过来；
# aiogram 默认每个 update 一个 task 并发处理，不加锁的话几个 handler
# 会各自读到空的文件列表再互相覆盖，最终只剩最后一个文件
# （表现就是「累计永远是 1 个文件」）。
_user_locks: dict[int, asyncio.Lock] = {}


def user_lock(uid: int) -> asyncio.Lock:
    """取当前用户的串行锁：同一用户的上传处理排队执行。"""
    lock = _user_locks.get(uid)
    if lock is None:
        if len(_user_locks) > 2000:
            for key in [k for k, v in _user_locks.items() if not v.locked()][:1000]:
                _user_locks.pop(key, None)
        lock = asyncio.Lock()
        _user_locks[uid] = lock
    return lock
