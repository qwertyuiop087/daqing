"""🎬 使用教程：把每个功能「演」一遍。

为什么做成聊天气泡动画：机器人本来就在 Telegram 里，
一条条带打字动画的气泡 = 最像 Telegram 聊天页的演示，
不用额外做 GIF，也不会因为界面改版而过时。
"""
import asyncio

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from utils import tutorials
from utils.keyboards import menu_kb

router = Router(name="tutorial")

SPEED = 1.0          # 全局倍速，方便测试或整体调快调慢
MAX_STEPS = 40


def _list_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for key, feat in tutorials.FEATURES.items():
        b.button(text=f"{feat['icon']} {feat['title']}", callback_data=f"tut:play:{key}")
    b.button(text="❌ 关闭", callback_data="cancel")
    b.adjust(2)
    return b.as_markup()


def _play_kb(key: str) -> InlineKeyboardMarkup:
    feat = tutorials.get(key) or {}
    b = InlineKeyboardBuilder()
    b.button(text="🔁 再看一遍", callback_data=f"tut:play:{key}")
    if feat.get("menu"):
        b.button(text="▶️ 直接去用", callback_data=str(feat["menu"]))
    b.button(text="📚 换个功能", callback_data="tut:list")
    b.adjust(2, 1)
    return b.as_markup()


def _list_text() -> str:
    lines = ["🎬 <b>使用教程</b>", "", "点功能名，我用动画演示一遍（不会真的扣费）。", ""]
    for feat in tutorials.FEATURES.values():
        lines.append(f"{feat['icon']} <b>{feat['title']}</b> — {feat['intro']}")
    return "\n".join(lines)


def _bubble(who: str, text: str) -> str:
    """模拟聊天气泡：用户靠左、机器人靠右，用引用块做出「对话」的观感。"""
    if who == "user":
        return f"🧑 <b>你：</b>\n<blockquote>{text}</blockquote>"
    if who == "tip":
        return f"💡 <i>{text}</i>"
    return f"🤖 <b>机器人：</b>\n<blockquote>{text}</blockquote>"


async def _play(bot: Bot, chat_id: int, key: str) -> None:
    """按脚本一条条「打字 → 发气泡」。"""
    feat = tutorials.get(key)
    if not feat:
        await bot.send_message(chat_id, "找不到这个教程。")
        return

    await bot.send_message(
        chat_id,
        f"🎬 <b>{feat['icon']} {feat['title']} · 演示开始</b>\n"
        f"<i>{feat['intro']}</i>",
    )
    for who, text, delay in tutorials.steps(key)[:MAX_STEPS]:
        pause = max(0.05, float(delay) * SPEED)
        if who != "tip":
            try:
                await bot.send_chat_action(chat_id, "typing")
            except Exception:
                pass
            await asyncio.sleep(pause)
        else:
            await asyncio.sleep(min(pause, 0.4))
        try:
            await bot.send_message(chat_id, _bubble(who, text))
        except Exception as e:
            print(f"[tut] 发送演示步骤失败：{e}")
            return

    await bot.send_message(
        chat_id,
        f"✅ 演示结束：{feat['icon']} {feat['title']}\n要现在试一下吗？",
        reply_markup=_play_kb(key),
    )


@router.message(Command("教程", "howto", "演示", "使用教程"))
async def tut_command(message: Message):
    await message.answer(_list_text(), reply_markup=_list_kb())


@router.callback_query(F.data == "tut:list")
async def tut_list(cq: CallbackQuery):
    await cq.answer()
    try:
        await cq.message.edit_text(_list_text(), reply_markup=_list_kb())
    except Exception:
        await cq.message.answer(_list_text(), reply_markup=_list_kb())


@router.callback_query(F.data.startswith("tut:play:"))
async def tut_play(cq: CallbackQuery, bot: Bot):
    key = (cq.data or "").split(":", 2)[-1]
    feat = tutorials.get(key)
    if not feat:
        await cq.answer("没有这个教程", show_alert=True)
        return
    await cq.answer(f"开始演示：{feat['title']}")
    await _play(bot, cq.message.chat.id, key)


@router.callback_query(F.data == "menu:tutorial")
async def tut_from_menu(cq: CallbackQuery):
    await cq.answer()
    try:
        await cq.message.edit_text(_list_text(), reply_markup=_list_kb())
    except Exception:
        await cq.message.answer(_list_text(), reply_markup=_list_kb())
