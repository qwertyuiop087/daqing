"""投递补发队列（outbox）：发不出去的文件先存着，网络恢复后自动补发。

为什么需要：Telegram 每天都会抽风几次（Connection reset by peer），
一次失败就丢文件 = 客户白等 + 我们还得人工补。这里把「发失败的结果文件」
落盘排队，后台每 45 秒重试一次，指数退避，24 小时还没发出去才放弃并通知管理员。

存的东西很小：优先存 Telegram 的 file_id（不用重新下载），
本地生成的合并文件则复制到 data/outbox 目录再存路径。
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import time

from aiogram.types import FSInputFile

from database import SessionLocal, delete_config, get_config, set_config

KEY_PREFIX = "phone_check_outbox:"
STATE_DIR = os.path.join(os.getcwd(), "data", "outbox")
MAX_AGE = 24 * 3600          # 超过 24 小时放弃
RETRY_INTERVAL = 45          # 后台扫描间隔（秒）
BACKOFF = [60, 120, 300, 600, 1800]


def _ensure_dir() -> None:
    os.makedirs(STATE_DIR, exist_ok=True)


def _kind_of(document) -> tuple[str, str]:
    """返回 (kind, payload)：kind=file_id 或 path。"""
    if isinstance(document, str):
        return "file_id", document
    path = getattr(document, "path", None)
    if path and os.path.exists(str(path)):
        _ensure_dir()
        ext = os.path.splitext(str(path))[1] or ".txt"
        name = f"{int(time.time())}_{secrets.token_hex(4)}{ext}"
        dest = os.path.join(STATE_DIR, name)
        try:
            shutil.copy2(str(path), dest)
            return "path", dest
        except Exception as e:
            print(f"[outbox] 复制文件失败：{e}")
    return "", ""


def enqueue(chat_id: int, document, caption: str, tag: str = "") -> bool:
    """把发失败的文件排进补发队列。"""
    kind, payload = _kind_of(document)
    if not kind:
        print("[outbox] 无法持久化这份文件，跳过补发队列")
        return False
    key = f"{KEY_PREFIX}{int(time.time())}:{secrets.token_hex(3)}"
    item = {
        "chat_id": int(chat_id),
        "kind": kind,
        "payload": payload,
        "caption": caption or "",
        "tag": tag,
        "attempts": 0,
        "next_at": time.time() + BACKOFF[0],
        "created": time.time(),
    }
    try:
        with SessionLocal() as session:
            set_config(session, key, json.dumps(item, ensure_ascii=False))
        print(f"[outbox] 已排队补发：{tag or payload[:40]}")
        return True
    except Exception as e:
        print(f"[outbox] 入队失败：{e}")
        return False


def pending_items() -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = []
    try:
        from database import AppConfig

        with SessionLocal() as session:
            rows = session.query(AppConfig).filter(AppConfig.key.startswith(KEY_PREFIX, autoescape=True)).all()
        for row in rows:
            try:
                out.append((row.key, json.loads(row.value or "{}")))
            except Exception:
                continue
    except Exception as e:
        print(f"[outbox] 读取队列失败：{e}")
    return out


def count() -> int:
    return len(pending_items())


def _drop(key: str) -> None:
    try:
        with SessionLocal() as session:
            delete_config(session, key)
    except Exception as e:
        print(f"[outbox] 删除记录失败：{e}")


def _bump(key: str, item: dict) -> None:
    item["attempts"] = int(item.get("attempts") or 0) + 1
    idx = min(item["attempts"], len(BACKOFF) - 1)
    item["next_at"] = time.time() + BACKOFF[idx]
    try:
        with SessionLocal() as session:
            set_config(session, key, json.dumps(item, ensure_ascii=False))
    except Exception as e:
        print(f"[outbox] 更新记录失败：{e}")


async def _deliver(bot, item: dict) -> bool:
    doc = item.get("payload")
    if item.get("kind") == "path":
        if not os.path.exists(str(doc)):
            run_bot = getattr(bot, "token", None)
            if run_bot:  # 文件没了，只能放弃
                return False
        doc = FSInputFile(str(doc), filename=os.path.basename(str(doc)))
    try:
        await bot.send_document(
            chat_id=int(item["chat_id"]), document=doc, caption=item.get("caption") or ""
        )
        return True
    except Exception as e:
        print(f"[outbox] 补发失败（{item.get('attempts')} 次）：{e}")
        return False


async def worker(bot, interval: int = RETRY_INTERVAL) -> None:
    """后台死循环：到点的就试着补发。"""
    await asyncio.sleep(10)
    while True:
        try:
            if get_config_flag():
                now = time.time()
                for key, item in pending_items():
                    if now < float(item.get("next_at") or 0):
                        continue
                    if now - float(item.get("created") or now) > MAX_AGE:
                        _drop(key)
                        print(f"[outbox] 超过 24 小时发不出去，放弃：{item.get('tag')}")
                        await _notify_admin(bot, item)
                        continue
                    if await _deliver(bot, item):
                        _drop(key)
                        print(f"[outbox] 补发成功：{item.get('tag') or item.get('payload', '')[:40]}")
                    else:
                        _bump(key, item)
        except Exception as e:
            print(f"[outbox] 后台异常：{e}")
        await asyncio.sleep(interval)


def get_config_flag() -> bool:
    """补发开关（默认开），出问题可以后台关掉。"""
    try:
        with SessionLocal() as session:
            raw = (get_config(session, "outbox_enabled", "1") or "1").strip().lower()
        return raw not in ("0", "false", "off", "no")
    except Exception:
        return True


async def _notify_admin(bot, item: dict) -> None:
    try:
        from config import settings

        for admin in set(settings.ADMIN_IDS) | set(settings.SUPER_ADMIN_IDS):
            try:
                await bot.send_message(
                    admin,
                    "⚠️ 有一份结果文件 24 小时都没发出去：\n"
                    f"用户：{item.get('chat_id')}\n"
                    f"标签：{item.get('tag') or '-'}\n"
                    f"内容：{str(item.get('payload'))[:80]}\n\n请人工补发。",
                )
            except Exception:
                continue
    except Exception:
        pass
