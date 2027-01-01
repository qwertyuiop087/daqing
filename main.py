"""机器人入口：支持 Webhook（Railway 部署推荐）与长轮询（本地调试）两种模式。

内置功能（本文件自带，不依赖额外新模块，避免部署漏文件导致崩溃）：
- 支付自动到账轮询：每 1 秒扫一次待支付订单，已支付自动入账，5 分钟未支付作废；
- 网站/管理后台（可选）：webapp.py 存在则同进程提供 /（介绍页）与 /admin（后台）。
"""
import logging
import os
import secrets

import asyncio
import time
from datetime import datetime, timedelta

from aiohttp import web
from sqlalchemy import select, update

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message

from config import settings
from database import (
    PaymentOrder,
    SessionLocal,
    User,
    WashOrder,
    add_user_days,
    add_wash_balance,
    engine,
    get_usdt_rate_async,
    get_wash_balance,
    init_db,
    utcnow,
)
from handlers import register_all_routers
from services import image_zip_payment, letter_payment, vip_membership
from utils.dali_client import get_client
from utils.file_sessions import FileSessionCleanup
from utils.pay_credit import credit_order

logging.basicConfig(level=logging.INFO)


# ---------------- Telegram 连接加固 ----------------
# 问题现象（2026-11 排查）：
#   1) 普通 API 调用偶发挂满 HTTP_TIMEOUT 才失败，报 "Request timeout error"；
#   2) 用户上传的文件必定「下载失败：HTTP Client says - Request timeout error」。
# 根因有两层：
#   a) aiogram 的 Bot.download_file 默认 timeout=30 秒，而且是「整个下载」的总时长
#      （aiohttp ClientTimeout(total=30)）。20MB 文件要求 5.3Mbps 稳定带宽，
#      链路一抖就必然失败 —— 这是 (2) 的直接原因。
#   b) Railway 的 NAT 会回收空闲 TCP，aiohttp 连接池却还拿着死连接复用；
#      另外容器只有 IPv4 出口，DNS 若返回 AAAA，aiohttp 会先连 IPv6 黑洞。
import socket as _socket

import aiohttp as _aiohttp
from aiogram.client.session.aiohttp import AiohttpSession as _AiohttpSession


class TgSession(_AiohttpSession):
    """强制 IPv4、禁用连接复用（绕开 NAT 死连接 / IPv6 黑洞）。

    再叠一层「网络层重试」：Telegram 今天经常 reset，一次失败就丢文件/丢消息；
    这里对连接类错误做指数退避重试（1/2/4/8 秒），只重试连接失败，
    Telegram 明确返回的业务错误照常抛出。
    """

    NETWORK_RETRIES = 4

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        init = getattr(self, "_connector_init", None)
        if isinstance(init, dict):  # aiogram 3.2x 的连接池参数，直接改它
            init.update(limit=16, force_close=True, family=_socket.AF_INET)

    async def make_request(self, bot, method, timeout=None):
        import asyncio as _asyncio

        from aiogram.exceptions import TelegramNetworkError as _TgNetErr

        last: Exception | None = None
        for attempt in range(1, self.NETWORK_RETRIES + 1):
            try:
                return await super().make_request(bot, method, timeout)
            except (_TgNetErr, _aiohttp.ClientError, OSError) as e:  # noqa: PERF203
                last = e
                if attempt == self.NETWORK_RETRIES:
                    break
                wait = 2 ** (attempt - 1)
                logging.warning(
                    "🌐 Telegram 网络异常（第 %d/%d 次，%ss 后重试）：%s",
                    attempt,
                    self.NETWORK_RETRIES,
                    wait,
                    e,
                )
                await _asyncio.sleep(wait)
        raise last if last else RuntimeError("network request failed")


class TgBot(Bot):
    """文件下载：超时 30 秒 → 120 秒，失败重试一次，并把字节数写进日志。"""

    async def download_file(
        self,
        file_path,
        destination=None,
        timeout: int = 120,
        chunk_size: int = 65536,
        seek: bool = True,
    ):
        last_exc: Exception | None = None
        for attempt in (1, 2):
            t0 = time.perf_counter()
            try:
                result = await super().download_file(
                    file_path,
                    destination=destination,
                    timeout=timeout,
                    chunk_size=chunk_size,
                    seek=seek,
                )
                logging.info(
                    "⬇️ 文件下载完成 %.1fs（第 %d 次尝试）",
                    time.perf_counter() - t0,
                    attempt,
                )
                return result
            except Exception as e:  # noqa: BLE001
                last_exc = e
                size = -1
                try:
                    if isinstance(destination, (str, os.PathLike)):
                        size = os.path.getsize(destination)
                except OSError:
                    pass
                # 关键诊断信息：失败时已写入多少字节
                #   0 字节      → 连接根本没建立起来（死连接 / IPv6 黑洞）
                #   几 MB       → 带宽不够，属于链路慢
                logging.warning(
                    "⬇️ 文件下载失败 %.1fs（第 %d 次），已写入 %s 字节：%s",
                    time.perf_counter() - t0,
                    attempt,
                    size,
                    e,
                )
                if attempt == 1:
                    await asyncio.sleep(1)
        raise last_exc

# ---------------- 支付自动到账（内联在本文件，避免依赖单独模块） ----------------

_BOOT_TS = time.time()             # 进程启动时间（/负载 用来看运行时长）

AUTO_CREDIT_INTERVAL = 3           # 有待支付订单时的扫描间隔（要快到账）
AUTO_CREDIT_IDLE_INTERVAL = 900    # 没有待支付订单时：睡在事件上等叫醒，
                                   # 这个值只是兜底超时（多实例/回调漏推时才会用到）
ORDER_TIMEOUT_DEFAULT_MINUTES = 5   # 订单默认有效期（5 分钟），可用 /支付期限 改
ORDER_TIMEOUT_MIN_MINUTES = 1       # 最短 1 分钟
ORDER_TIMEOUT_MAX_MINUTES = 168 * 60  # 最长 7 天
ORDER_TIMEOUT_SECONDS = ORDER_TIMEOUT_DEFAULT_MINUTES * 60  # 兼容旧引用
ORDER_CHECK_EVERY = 5              # 同一订单最多每 5 秒查一次支付状态
AUTO_CREDIT_MAX_ORDERS = 50        # 每轮最多处理订单数

_last_checked: dict[str, float] = {}


async def _query_paid(order) -> tuple[bool, float, str]:
    """查单：返回 (是否已支付, USDT 金额, txid)。按订单渠道自动选择。"""
    if (order.coin or "").lower().startswith("okpay"):
        from utils import okaypay_client as okpay

        shop_id, token, _cb = okpay.get_config_values()
        if not (shop_id and token):
            return False, 0.0, ""
        try:
            data = await asyncio.to_thread(okpay.check_deposit, shop_id, token, order.order_id)
        except Exception as e:
            logging.warning("⚠️ OKPay 查单失败 %s：%s", order.order_id, e)
            return False, 0.0, ""
        if str(data.get("status", "0")) != "1":
            return False, 0.0, ""
        try:
            amount = float(data.get("amount") or order.amount or 0)
        except Exception:
            amount = float(order.amount or 0)
        return True, amount, str(data.get("order_id") or "")

    client = get_client()
    if not client:
        return False, 0.0, ""
    try:
        result = await asyncio.to_thread(
            client.call, "/merchant/checkDeposit", {"userOrder": order.order_id}
        )
    except Exception:
        return False, 0.0, ""
    if not result.get("ok"):
        return False, 0.0, ""
    data = result.get("data") or {}
    if data.get("statusText") != "paid":
        return False, 0.0, ""
    try:
        amount = float(data.get("amount") or 0)
    except Exception:
        amount = 0.0
    if amount <= 0:
        # 渠道没给金额：回退到订单金额，避免"付了钱按 0 入账"
        try:
            amount = float(order.amount or 0)
        except Exception:
            amount = 0.0
    return True, amount, data.get("txid", "") or ""


def _fmt_duration(minutes: float) -> str:
    """把分钟数写成人话：5 分钟 / 1 小时 / 1 小时 30 分钟。"""
    minutes = float(minutes)
    if minutes < 60:
        return f"{minutes:g} 分钟"
    hours = minutes / 60
    if abs(hours - round(hours)) < 1e-9:
        return f"{int(round(hours))} 小时"
    h = int(hours)
    m = int(round(minutes - h * 60))
    return f"{h} 小时 {m} 分钟" if m else f"{h} 小时"


def _order_timeout_minutes() -> float:
    """订单有效期（分钟）：默认 5，可在 `/支付期限` 里改。

    存 `pay_timeout_minutes`；老部署如果只有 `pay_timeout_hours`，自动换算过来。
    """
    from database import get_config

    raw = None
    try:
        with SessionLocal() as session:
            raw = get_config(session, "pay_timeout_minutes", "")
            if not raw:
                legacy = get_config(session, "pay_timeout_hours", "")
                if legacy:
                    raw = str(float(legacy) * 60)
    except Exception:
        raw = None
    try:
        minutes = float(str(raw).strip()) if raw else float(ORDER_TIMEOUT_DEFAULT_MINUTES)
    except (TypeError, ValueError):
        minutes = float(ORDER_TIMEOUT_DEFAULT_MINUTES)
    return min(max(minutes, ORDER_TIMEOUT_MIN_MINUTES), ORDER_TIMEOUT_MAX_MINUTES)


def _order_timeout_seconds() -> int:
    return int(_order_timeout_minutes() * 60)


def parse_pay_term(text: str) -> float | None:
    """解析 `/支付期限` 的参数，返回分钟数；不合法返回 None。

    接受：`5`（默认分钟）、`5m`、`5分钟`、`2h`、`2小时`、`1.5h`、`90min`。
    """
    s = (text or "").strip().lower().replace(" ", "")
    if not s:
        return None
    unit = "min"
    for suffix, u in (
        ("分钟", "min"),
        ("小時", "hour"),
        ("小时", "hour"),
        ("hours", "hour"),
        ("hour", "hour"),
        ("mins", "min"),
        ("min", "min"),
        ("分钟", "min"),
        ("h", "hour"),
        ("m", "min"),
    ):
        if s.endswith(suffix) and len(s) > len(suffix):
            unit = u
            s = s[: -len(suffix)]
            break
    try:
        value = float(s)
    except ValueError:
        return None
    if value <= 0:
        return None
    return value * 60 if unit == "hour" else value


async def _sweep_payments(bot) -> int:
    """扫一遍待支付订单，返回**本次看到的待支付订单数**（给循环判断忙闲用）。"""
    now = time.time()
    timeout_minutes = _order_timeout_minutes()
    timeout_cutoff = utcnow() - timedelta(minutes=timeout_minutes)

    with SessionLocal() as session:
        orders = list(
            session.scalars(
                select(PaymentOrder)
                .where(PaymentOrder.status == "pending")
                .order_by(PaymentOrder.id.asc())  # 最旧的先处理，避免大量订单时饿死
                .limit(AUTO_CREDIT_MAX_ORDERS)
            )
        )
    pending_seen = len(orders)
    for order in orders:
        expired = order.created_at is not None and order.created_at < timeout_cutoff

        # 节流：同一订单最多每 5 秒查一次（过期订单不节流，直接查最后一次）
        if not expired:
            last = _last_checked.get(order.order_id, 0.0)
            if now - last < ORDER_CHECK_EVERY:
                continue
            _last_checked[order.order_id] = now

        direct = (image_zip_payment.is_image_order(order.order_id)
                  or letter_payment.is_letter_order(order.order_id)
                  or vip_membership.is_vip_order(order.order_id))
        if direct:
            try:
                paid, amount, txid = await asyncio.to_thread(image_zip_payment.query_payment, order)
            except Exception:
                if not expired:
                    continue
                paid, amount, txid = False, None, ""
            if paid and image_zip_payment.received_amount(amount) is None and expired:
                paid = False
        else:
            paid, amount, txid = await _query_paid(order)

        # 1) 超时且未付款：标记失效并提醒用户
        if not paid:
            if expired:
                with SessionLocal() as session:
                    fresh = session.scalar(
                        select(PaymentOrder)
                        .where(PaymentOrder.order_id == order.order_id)
                        .with_for_update()
                    )
                    if fresh is not None and session.execute(update(PaymentOrder).where(
                        PaymentOrder.id == fresh.id, PaymentOrder.status == "pending",
                    ).values(status="timeout")).rowcount == 1:
                        session.commit()
                        detail = (f"{_fmt_duration(timeout_minutes)}内未确认付款。"
                                  "如已付款，请在原订单中查询支付状态。"
                                  if direct else
                                  f"{_fmt_duration(timeout_minutes)}内未完成支付，订单已失效，请重新下单。\n"
                                  "（已付款但刚确认的订单会自动补上，无需担心）")
                        try:
                            await bot.send_message(
                                fresh.user_id,
                                "⚠️ <b>订单已超时</b>\n\n"
                                f"订单号：<code>{fresh.order_id}</code>\n"
                                f"{detail}",
                                parse_mode="HTML",
                            )
                        except Exception:
                            pass
            continue

        # 2) 已付款：行锁 + 幂等入账（与「我已支付」按钮互斥）
        notify_text = None
        # 汇率是网络请求，必须在进入行锁事务之前取好：
        # 在事务里 await 外部 HTTP 会长时间持锁，SQLite 下 FOR UPDATE 又形同虚设，
        # 容易导致同一订单被并发入账两次。
        rate = 0.0
        if not direct:
            with SessionLocal() as session:
                rate = await get_usdt_rate_async(session)
        with SessionLocal() as session:
            fresh = session.scalar(
                select(PaymentOrder)
                .where(PaymentOrder.order_id == order.order_id)
                .with_for_update()
            )
            if fresh is None or fresh.status == "paid":
                continue
            notify_text = credit_order(session, fresh, amount, rate, txid)
            if notify_text is None:
                continue
            session.commit()

        if notify_text:
            try:
                await bot.send_message(fresh.user_id, notify_text, parse_mode="HTML")
            except Exception:
                pass
        await asyncio.sleep(0.2)

    if len(_last_checked) > 500:
        for k in [k for k, v in _last_checked.items() if now - v > 600]:
            _last_checked.pop(k, None)
    return pending_seen


async def start_auto_credit(bot) -> None:
    """后台循环：扫待支付订单（事件驱动，没有单就完全不查库）。

    · 有新订单落库 → `utils.payment_wake.wake_payment_loop()` 立刻叫醒；
    · 有待支付订单 → 每 AUTO_CREDIT_INTERVAL 秒扫一次（3 秒，付款后马上到账）；
    · 没有待支付订单 → 睡在 Event 上，**零查询**；只留 AUTO_CREDIT_IDLE_INTERVAL
      这么长的兜底超时（多实例部署、回调漏推时才用得上）。
    """
    from utils import payment_wake

    while True:
        # 先清信号再扫：扫的过程中来了新订单，这一轮的 wait 会立刻返回
        payment_wake.clear()
        try:
            pending = await _sweep_payments(bot)
        except Exception as e:
            logging.warning("⚠️ 自动到账扫描异常：%s", e)
            pending = 0
        if pending:
            await asyncio.sleep(AUTO_CREDIT_INTERVAL)
            continue
        await payment_wake.wait_for_order(AUTO_CREDIT_IDLE_INTERVAL)


# ---------------- 废弃临时目录清理 ----------------

TEMP_CLEANUP_INTERVAL = 1800      # 每 30 分钟一次（磁盘更紧，扫得勤一点）
TEMP_KEEP_SECONDS = 2 * 3600      # 只留 2 小时：上传件、结果文件都用完就没价值了，
                                  # 留着纯粹占卷（Railway 卷按 GB 计费，7GB 就是这么来的）


def _cleanup_stale_config_keys() -> None:
    """清理过期映射（phone_check_code:* 无限增长防护）。

    该表没有时间戳列，采用保守策略：只在总量异常多（>10 万条）时
    删除最早的一批，防止查询退化和数据库膨胀；日常量级下不误删。
    """
    from database import AppConfig, SessionLocal
    with SessionLocal() as session:
        rows = list(session.scalars(
            select(AppConfig).where(AppConfig.key.like("phone_check_code:%"))
        ))
        total = len(rows)
        if total > 100000:
            removed = 0
            for row in rows[: total - 90000]:
                session.delete(row)
                removed += 1
            session.commit()
            logging.info("🧹 已清理 %d 条过期空号检测映射", removed)


def _cleanup_stale_tempdirs(managed_workdirs: set[str] | None = None) -> None:
    """删除超过保留时间的孤立工作目录。"""
    import tempfile
    from utils.helpers import remove_workdir

    root = tempfile.gettempdir()
    cutoff = time.time() - TEMP_KEEP_SECONDS
    removed = 0
    try:
        for name in os.listdir(root):
            if not name.startswith("bot_"):
                continue
            p = os.path.join(root, name)
            if p in (managed_workdirs or ()) or not os.path.isdir(p):
                continue
            try:
                if os.path.getmtime(p) < cutoff:
                    remove_workdir(p)
                    removed += 1
            except Exception:
                pass
    except Exception:
        pass
    if removed:
        logging.info("🧹 已清理 %d 个废弃临时目录", removed)


async def start_temp_cleanup(file_sessions: FileSessionCleanup) -> None:
    """定期清理孤立临时目录和过期的空号检测映射。"""
    from services.image_zip_billing import refund_abandoned_uses

    while True:
        # 先清一次再睡：重启那一刻就把上次留下的垃圾收掉，避免磁盘被历史文件占满
        try:
            await asyncio.to_thread(_cleanup_stale_tempdirs, file_sessions.managed_workdirs())
        except Exception as e:
            logging.warning("⚠️ 临时目录清理异常：%s", e)
        try:
            await asyncio.to_thread(_cleanup_stale_config_keys)
        except Exception as e:
            logging.warning("⚠️ 配置键清理异常：%s", e)
        try:
            await asyncio.to_thread(refund_abandoned_uses)
        except Exception:
            logging.exception("图片处理次数预留清理失败")
        await asyncio.sleep(TEMP_CLEANUP_INTERVAL)


# ---------------- 主流程 ----------------

async def _set_webhook_with_retry(
    bot, url: str, secret_token: str, allowed_updates, attempts: int = 8
) -> bool:
    """设置 webhook，失败自动重试。

    网络抖动时 set_webhook 会抛 TelegramNetworkError / TelegramServerError，
    以前这里没有重试，异常直接退出进程 → Railway 反复重启 → 死循环。
    """
    from aiogram.exceptions import TelegramNetworkError, TelegramServerError

    delay = 2.0
    for attempt in range(1, attempts + 1):
        try:
            await bot.set_webhook(
                url=url, secret_token=secret_token, allowed_updates=allowed_updates
            )
            logging.info("✅ Webhook 已设置：%s", url)
            return True
        except (TelegramNetworkError, TelegramServerError) as e:
            logging.warning(
                "set_webhook 失败（%d/%d）：%s，%.0fs 后重试",
                attempt,
                attempts,
                e,
                delay,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, 30)
    logging.error("❌ set_webhook 连续失败 %d 次，服务继续运行但暂时收不到消息", attempts)
    return False


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


async def _time_handler(message: Message) -> None:
    """管理员 /时间：查「北京时间对不上」到底差在哪一步。

    分两层看：
    1) 显示层：`utcnow()` 换算成北京时间，跟管理员手机上的时间比 —— 一致就说明
       时钟和换算公式都没问题；
    2) 写入层：看最近一条自己写进去的记录，比 UTC 现在快 8 小时还是慢 8 小时，
       直接说明库里存的是北京时间还是 UTC。
    """
    from utils.roles import admin_id_list

    if message.from_user is None or message.from_user.id not in admin_id_list():
        return

    from sqlalchemy import func as _func

    from database import beijing_str, time_verdict, to_beijing

    now_utc = utcnow()
    local = datetime.now().astimezone()
    lines = [
        "🕒 <b>时间自检</b>",
        "",
        f"① 服务器本地：<code>{local:%Y-%m-%d %H:%M:%S}</code>"
        f"（{local.tzname()}，UTC{local:%z}）",
        f"② 换算北京时间：<b>{beijing_str(now_utc)}</b>",
        f"③ 数据库 UTC 现在：<code>{now_utc:%Y-%m-%d %H:%M:%S}</code>",
        "",
        "👉 ② 和你手机上的北京时间一致（差 1 分钟内），说明时钟和换算公式没问题，"
        "问题只可能出在库里存的值上。",
    ]

    # 写入层：最近一条记录 vs 现在
    try:
        with SessionLocal() as s:
            dialect = s.bind.dialect.name if s.bind is not None else "?"
            last_user = s.scalar(select(User).order_by(User.registered_at.desc()).limit(1))
            last_order = s.scalar(select(WashOrder).order_by(WashOrder.id.desc()).limit(1))
            expiry_cnt = int(
                s.scalar(
                    select(_func.count(User.id)).where(
                        User.membership_expires_at.is_not(None)
                    )
                )
                or 0
            )
            # 先把要用的时间取成普通值，别把 ORM 对象带到会话外面
            reg = last_user.registered_at if last_user is not None else None
            order_at = last_order.created_at if last_order is not None else None
        lines.append(f"④ 数据库：{dialect}，有到期时间的用户 {expiry_cnt} 个")
        if reg is not None:
            off = (reg - now_utc).total_seconds() / 3600
            lines.append(
                f"⑤ 最近注册用户：<code>{reg:%Y-%m-%d %H:%M}</code>（原值，无时区）"
                f"→ 换算 {beijing_str(reg)}；相对现在偏差 {off:+.1f} 小时"
            )
            verdict = time_verdict(off)
            if verdict == "ok":
                lines.append("   结论：✅ 写入是 UTC，正常。")
            elif verdict == "stored_beijing":
                lines.append(
                    "   结论：⚠️ 库里存的是<b>北京时间</b>（写入时多了 8 小时），"
                    "所以显示又加了 8 小时 → 全体偏晚 8 小时。"
                )
            elif verdict == "stored_utc_minus8":
                lines.append(
                    "   结论：⚠️ 库里比 UTC 少 8 小时（写反了），显示会偏早 8 小时。"
                )
            else:
                lines.append(f"   结论：偏差 {off:+.1f} 小时，不像整 8 小时，需人工看。")
        else:
            lines.append("⑤ 还没有注册用户，无法判断写入层。")

        # 第二个锚点：洗数据订单每天都在产生，比注册时间更能代表「现在写进去的值」
        if order_at is not None:
            off2 = (order_at - now_utc).total_seconds() / 3600
            lines.append(
                f"⑥ 最近一笔订单：<code>{order_at:%Y-%m-%d %H:%M}</code>"
                f" → 换算 {beijing_str(order_at)}；偏差 {off2:+.1f} 小时"
                f"（{time_verdict(off2)}）"
            )
    except Exception as e:  # 诊断命令不能因为查库失败就哑掉
        lines.append(f"④ 数据库检查失败：{type(e).__name__}: {e}")

    lines += [
        "",
        "如果 ② 正确、但会员到期时间整体偏晚/偏早 8 小时，"
        "发 <code>/时间 修正</code> 按上面的结论自动修正（会先让你确认，不可撤销）。",
    ]
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


def _time_fix_kb(hours: float):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    word = "减" if hours < 0 else "加"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"⚠️ 确认全部时间{word} {abs(hours):g} 小时",
                    callback_data=f"time:fix:{hours:g}",
                )
            ],
            [InlineKeyboardButton(text="取消", callback_data="time:cancel")],
        ]
    )


async def _time_fix_confirm(message: Message) -> None:
    """`/时间 修正`：先按诊断结果算出该挪几小时，再让管理员点确认。

    没检测到 8 小时偏差就不给修正，避免手一抖把全库时间挪错。
    """
    from utils.roles import admin_id_list

    if message.from_user is None or message.from_user.id not in admin_id_list():
        return
    from sqlalchemy import func as _func

    from database import time_verdict

    now_utc = utcnow()
    with SessionLocal() as s:
        total = int(s.scalar(select(_func.count(User.id))) or 0)
        with_exp = int(
            s.scalar(
                select(_func.count(User.id)).where(User.membership_expires_at.is_not(None))
            )
            or 0
        )
        last_user = s.scalar(select(User).order_by(User.registered_at.desc()).limit(1))
        last_order = s.scalar(select(WashOrder).order_by(WashOrder.id.desc()).limit(1))
        reg = last_user.registered_at if last_user is not None else None
        order_at = last_order.created_at if last_order is not None else None

    # 用「离现在最近的那条记录」判断方向：注册时间和订单时间取偏差更小的那个
    cands = []
    if reg is not None:
        cands.append((reg, "注册时间"))
    if order_at is not None:
        cands.append((order_at, "订单时间"))
    if not cands:
        await message.answer("没有可用的参照记录，先发 /时间 看看情况。")
        return
    anchor, label = max(cands, key=lambda x: x[0])
    off = (anchor - now_utc).total_seconds() / 3600
    verdict = time_verdict(off)

    if verdict == "ok":
        await message.answer(
            f"✅ 参照记录（{label} {anchor:%Y-%m-%d %H:%M}）跟 UTC 现在只差 "
            f"{off:+.1f} 小时，说明库里存的就是 UTC —— 不需要修正。\n\n"
            "如果会员到期时间还是对不上，先看 /时间 的 ② 是否和你手机一致：\n"
            "· ② 正确 → 库里个别老数据有问题，把具体用户 ID 发我，单独查；\n"
            "· ② 差 8 小时 → 是服务器时钟问题，不用动库。",
            parse_mode=ParseMode.HTML,
        )
        return
    if verdict == "unknown":
        await message.answer(
            f"⚠️ 参照记录（{label}）偏差 {off:+.1f} 小时，不像整 8 小时，"
            "先别修正 —— 把 /时间 的完整输出发我看看。",
            parse_mode=ParseMode.HTML,
        )
        return

    hours = -8 if verdict == "stored_beijing" else 8
    word = "减" if hours < 0 else "加"
    await message.answer(
        "⚠️ <b>时间修正（一次性）</b>\n\n"
        f"诊断结论：库里存的是{'北京时间（比 UTC 多 8 小时）' if hours < 0 else '比 UTC 少 8 小时的值'}，"
        f"参照记录「{label}」偏差 {off:+.1f} 小时。\n\n"
        f"将执行：全库 <b>所有表</b>的时间列一律 <b>{word} {abs(hours):g} 小时</b>"
        f"（{total:,} 个用户，其中 {with_exp:,} 条会员到期时间）\n\n"
        "<b>不可撤销</b>。做完再发 /时间 复核一次。",
        parse_mode=ParseMode.HTML,
        reply_markup=_time_fix_kb(hours),
    )


async def _time_fix_cb(cq) -> None:
    from utils.roles import admin_id_list

    if cq.from_user is None or cq.from_user.id not in admin_id_list():
        await cq.answer("没有权限", show_alert=True)
        return

    if cq.data == "time:cancel":
        await cq.answer("已取消")
        try:
            await cq.message.edit_text("已取消，没有改动任何数据。")
        except Exception:
            pass
        return

    try:
        hours = float((cq.data or "time:fix:-8").rsplit(":", 1)[-1])
    except ValueError:
        hours = -8.0

    await cq.answer("正在修正…")
    from database import shift_all_times

    try:
        with SessionLocal() as s:
            stat = shift_all_times(s, hours)
        word = "减少" if hours < 0 else "增加"
        await cq.message.edit_text(
            f"✅ 已修正：{stat['__rows__']:,} 个时间值{word} {abs(hours):g} 小时"
            f"（{len([k for k in stat if not k.startswith('__')])} 个时间列）。\n\n"
            "现在发 /时间 再看一次，① ② 应该和你手机一致，"
            "会员到期时间也会变回正常的北京时间。",
        )
        logging.warning("[time] 管理员 %s 执行了 %+gh 时间修正", cq.from_user.id, hours)
    except Exception as e:
        await cq.message.edit_text(f"❌ 修正失败：{type(e).__name__}: {e}")


async def _time_entry(message: Message) -> None:
    """`/时间` 看诊断，`/时间 修正` 进修正确认页。"""
    raw = (message.text or "").split(maxsplit=1)
    arg = raw[1].strip().lower() if len(raw) > 1 else ""
    if arg in ("修正", "fix", "-8"):
        await _time_fix_confirm(message)
        return
    await _time_handler(message)


def _rss_mb() -> float:
    """当前进程常驻内存（MB）。优先 psutil，没装就读 /proc，最后用 resource。"""
    try:
        import psutil  # type: ignore

        return psutil.Process().memory_info().rss / 1024 / 1024
    except Exception:
        pass
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except Exception:
        pass
    try:
        import resource  # type: ignore

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Linux 是 KB，macOS 是字节
        return usage / 1024 if usage < 10**9 else usage / 1024 / 1024
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class _PMC(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _PMC()
            counters.cb = ctypes.sizeof(counters)
            # 必须声明 argtypes/restype：GetCurrentProcess() 返回的是 64 位伪句柄，
            # 不声明的话 ctypes 会按 int 传，拿到的是无效句柄（错误码 6）。
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            fn = getattr(k32, "K32GetProcessMemoryInfo", None)
            if fn is None:
                fn = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
            fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PMC), wintypes.DWORD]
            fn.restype = wintypes.BOOL
            if fn(k32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
                return counters.WorkingSetSize / 1024 / 1024
        except Exception:
            pass
    return 0.0


def _dir_mb(path: str) -> tuple[int, float]:
    """目录里的文件数 + 总大小（MB）。"""
    total = 0
    count = 0
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                    count += 1
                except OSError:
                    pass
    except Exception:
        pass
    return count, total / 1024 / 1024


def _db_size_mb() -> str:
    """数据库占用：PG 走 pg_database_size，SQLite 看文件大小。"""
    from sqlalchemy import text as _text

    try:
        with SessionLocal() as s:
            dialect = s.bind.dialect.name if s.bind is not None else ""
            if dialect == "postgresql":
                size = s.scalar(_text("SELECT pg_database_size(current_database())"))
                return f"{int(size or 0) / 1024 / 1024:.0f} MB（Postgres）"
            if dialect == "sqlite":
                path = str(getattr(s.bind.url, "database", "") or "")
                if path and os.path.exists(path):
                    return f"{os.path.getsize(path) / 1024 / 1024:.0f} MB（SQLite 文件）"
            return dialect or "?"
    except Exception as e:
        return f"查不到（{type(e).__name__}）"


def _table_rows_hint() -> str:
    """表行数：PG 用 reltuples 估算（不扫表），其它直接跳过。"""
    from sqlalchemy import text as _text

    try:
        with SessionLocal() as s:
            if (s.bind.dialect.name if s.bind is not None else "") != "postgresql":
                return "（非 Postgres，跳过估算）"
            rows = s.execute(
                _text(
                    "SELECT relname, GREATEST(reltuples, 0)::bigint FROM pg_class "
                    "WHERE relkind='r' AND relname IN "
                    "('users','phone_profiles','wash_orders','card_keys','payment_orders') "
                    "ORDER BY 2 DESC"
                )
            ).all()
            if not rows:
                return "（没查到表）"
            return " · ".join(f"{name}≈{int(n):,}" for name, n in rows)
    except Exception as e:
        return f"查不到（{type(e).__name__}）"


def _disk_lines() -> list[str]:
    """卷占用明细：总容量、程序目录、临时目录各占多少。"""
    import shutil
    import tempfile

    out: list[str] = []
    app_root = os.path.dirname(os.path.abspath(__file__))
    try:
        total, used, free = shutil.disk_usage(app_root)
        out.append(
            f"· 卷：已用 {used / 1024**3:.1f} GB / 共 {total / 1024**3:.1f} GB"
            f"（剩 {free / 1024**3:.1f} GB）"
        )
    except Exception:
        pass
    files, mb = _dir_mb(app_root)
    out.append(f"· 程序目录：{files} 个文件 / {mb:.0f} MB")
    try:
        tmp_root = tempfile.gettempdir()
        f2, mb2 = _dir_mb(tmp_root)
        out.append(f"· 临时目录合计：{f2} 个文件 / {mb2:.0f} MB")
    except Exception:
        pass
    return out


async def _load_handler(message: Message) -> None:
    """管理员 /负载：看这台机器现在到底在吃什么资源，顺带给出建议。"""
    from utils.roles import admin_id_list

    if message.from_user is None or message.from_user.id not in admin_id_list():
        return

    started = _BOOT_TS
    up = max(0, int(time.time() - started)) if started else 0
    up_txt = f"{up // 3600} 小时 {up % 3600 // 60} 分钟"
    rss = _rss_mb()

    cpu = 0.0
    try:
        import resource  # type: ignore

        cpu = resource.getrusage(resource.RUSAGE_SELF).ru_utime + resource.getrusage(
            resource.RUSAGE_SELF
        ).ru_stime
    except Exception:
        pass

    import threading

    tasks = 0
    try:
        tasks = len([t for t in asyncio.all_tasks() if not t.done()])
    except Exception:
        pass

    tmp_root = __import__("tempfile").gettempdir()
    work_files = 0
    work_mb = 0.0
    try:
        for name in os.listdir(tmp_root):
            if name.startswith("bot_"):
                c, m = _dir_mb(os.path.join(tmp_root, name))
                work_files += c
                work_mb += m
    except Exception:
        pass
    state_files, state_mb = _dir_mb(os.path.join(tmp_root, "dq_im_prewash"))

    pool = "?"
    try:
        with SessionLocal() as s:
            engine = s.get_bind()
            p = engine.pool
            pool = f"{p.__class__.__name__} 在用 {p.checkedout()} / 空闲 {p.checkedin()}"
    except Exception:
        pass

    lines = [
        "🖥 <b>负载自检</b>",
        "",
        f"· 运行时长：{up_txt}",
        f"· 内存 RSS：<b>{rss:.0f} MB</b>",
        f"· 累计 CPU：<b>{cpu:.0f} 秒</b>（线程 {threading.active_count()} 个）",
        f"· 事件循环任务：{tasks} 个",
        "",
        f"· 数据库：{_db_size_mb()}",
        f"· 连接池：{pool}",
        f"· 表行数：{_table_rows_hint()}",
        "",
        f"· 用户临时目录：{work_files} 个文件 / <b>{work_mb:.0f} MB</b>",
        f"· 预撞库状态：{state_files} 个文件 / {state_mb:.1f} MB",
        *_disk_lines(),
    ]

    tips: list[str] = []
    if rss > 700:
        tips.append("RSS 偏高：多半是同时处理大文件，考虑限制并发或把上传上限压到 10MB。")
    if work_mb > 500:
        tips.append("临时目录很占盘：把 TEMP_KEEP_SECONDS 调小，或让用户别一次传几十个文件。")
    if state_mb > 100:
        tips.append("预撞库状态文件多：STATE_TTL 到期会自动删，重启也会清，属正常。")
    if tasks > 120:
        tips.append("协程任务偏多：检查有没有卡住的上传/回传任务在等超时。")
    if not tips:
        tips.append("各项都在正常范围，没有明显浪费。")

    lines += ["", "💡 <b>建议</b>", *[f"· {t}" for t in tips]]
    lines += [
        "",
        "省钱三步（按收益排序）：",
        "1. 库大的话「加区号 / 撞库 / 预撞库」的计数已经缓存 10 分钟，别反复点开面板刷新；",
        "2. 支付扫描已经改成忙闲自适应：没待支付订单时 20 秒才扫一次；",
        "3. 内存是最贵的：Railway 上把实例内存从「实际峰值 + 30%」给，别按高峰的 2 倍买。",
    ]
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


def _pg_sizes() -> list[tuple[str, int]]:
    """phone_profiles 相关对象占多少。

    用 `pg_relation_size`（对象自身）：表行取出来是**堆**的大小，
    索引各算各的 —— 不能对表用 `pg_total_relation_size`，那已经把索引算进去了，
    再加一遍索引会重复计算（以前「合计 6.26GB」对不上 `/负载` 的 4.2GB 就是这个原因）。
    """
    from sqlalchemy import text as _text

    with SessionLocal() as s:
        if (s.bind.dialect.name if s.bind is not None else "") != "postgresql":
            return []
        rows = s.execute(
            _text(
                "SELECT c.relname, pg_relation_size(c.oid) AS bytes, c.relkind "
                "FROM pg_class c "
                "WHERE (c.relname = 'phone_profiles' AND c.relkind = 'r') "
                "   OR (c.relkind = 'i' AND ("
                "        c.relname LIKE 'ix_phone_profiles%' "
                "     OR c.relname LIKE 'phone_profiles_pkey%')) "
                "ORDER BY 2 DESC"
            )
        ).all()
    return [(str(name), int(size or 0)) for name, size, _kind in rows]


def _mb(n: int) -> str:
    return f"{n / 1024 / 1024:.0f} MB" if n < 1024**3 else f"{n / 1024**3:.2f} GB"


def _dbopt_kb():
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🧹 确认清理（删冗余索引 + VACUUM）", callback_data="dbopt:run")],
            [InlineKeyboardButton(text="取消", callback_data="dbopt:cancel")],
        ]
    )


async def _dbopt_handler(message: Message) -> None:
    """管理员 /库优化：看清楚号码库到底把 4GB 花在哪，然后一键回收。"""
    from utils.roles import admin_id_list

    if message.from_user is None or message.from_user.id not in admin_id_list():
        return

    try:
        sizes = await asyncio.to_thread(_pg_sizes)
    except Exception as e:
        await message.answer(f"⚠️ 查不到表大小：{type(e).__name__}: {e}")
        return
    if not sizes:
        await message.answer(
            "这个部署不是 Postgres（或表还没建），没有可优化的大表。\n"
            "SQLite 的话体积主要看 .db / -wal 文件，导入后已经会自动 checkpoint。"
        )
        return

    total = sum(n for _name, n in sizes)
    heap = sum(n for name, n in sizes if name == "phone_profiles")
    idx_bytes = total - heap
    lines = ["🗄 <b>号码库体积明细</b>", ""]
    for name, size in sizes:
        mark = ""
        if name == "phone_profiles":
            mark = "  ← 表数据本身"
        elif name == "phone_profiles_pkey":
            mark = "  ← 号码主键索引（撞库点查靠它，必须留）"
        elif name == "ix_phone_profiles_updated_at":
            mark = "  ← 全库没有任何查询用它，可以删"
        elif name == "ix_phone_profiles_kind":
            mark = "  ← 只在「按类型计数」用，已缓存，可以删"
        lines.append(f"· <code>{name}</code>：{_mb(size)}{mark}")
    lines.append(
        f"\n小计：表数据 <b>{_mb(heap)}</b> + 索引 <b>{_mb(idx_bytes)}</b>"
        f" = 合计 <b>{_mb(total)}</b>"
    )

    drop_bytes = sum(n for name, n in sizes if name in ("ix_phone_profiles_updated_at", "ix_phone_profiles_kind"))
    lines += [
        "",
        "🧹 清理会做三件事：",
        f"1. 删两个冗余索引（预计立刻回收 <b>{_mb(drop_bytes)}</b>）；",
        "2. <code>VACUUM FULL</code> 把删完留下的空洞压掉（会锁表，几千万行可能要几分钟，"
        "期间撞库/预撞库会排队，用户看到的是「转圈」而不是报错）；",
        "3. <code>ANALYZE</code> 刷新统计，让查询计划更准。",
        "",
        f"⚠️ VACUUM FULL 重写表期间，数据库盘要能放下约 <b>{_mb(heap)}</b> 的空闲空间"
        "（先删索引正好腾出来一部分）。",
        "数据一行都不会少，只是把库压小。做完再发 /负载 看新体积。",
    ]
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=_dbopt_kb())


async def _dbopt_cb(cq) -> None:
    from utils.roles import admin_id_list

    if cq.from_user is None or cq.from_user.id not in admin_id_list():
        await cq.answer("没有权限", show_alert=True)
        return
    if cq.data == "dbopt:cancel":
        await cq.answer("已取消")
        try:
            await cq.message.edit_text("已取消，没有改动数据库。")
        except Exception:
            pass
        return

    await cq.answer("开始清理…", show_alert=False)
    try:
        await cq.message.edit_text(
            "⏳ <b>正在优化号码库…</b>\n\n"
            "删索引 → VACUUM FULL → ANALYZE。几千万行可能要几分钟，"
            "期间撞库会暂时排队，别重复点。",
        )
    except Exception:
        pass

    before = await asyncio.to_thread(_pg_sizes)
    ok_drop = await asyncio.to_thread(_drop_redundant_indexes)
    ok_vacuum, err = await asyncio.to_thread(_vacuum_phone_profiles)
    after = await asyncio.to_thread(_pg_sizes)

    before_total = sum(n for _n, n in before)
    after_total = sum(n for _n, n in after)
    saved = max(0, before_total - after_total)
    text = (
        f"✅ <b>号码库优化完成</b>\n\n"
        f"清理前：{_mb(before_total)}\n"
        f"清理后：<b>{_mb(after_total)}</b>\n"
        f"回收：<b>{_mb(saved)}</b>\n\n"
        f"删索引：{'成功' if ok_drop else '跳过（可能本来就没有）'}\n"
        f"VACUUM：{'成功' if ok_vacuum else f'失败：{err}'}\n\n"
        "再发 /负载 看「数据库」那一行确认。"
    )
    try:
        await cq.message.edit_text(text)
    except Exception:
        await cq.message.answer(text)


def _drop_redundant_indexes() -> bool:
    """删掉没人用的两个索引（kind / updated_at）。"""
    from sqlalchemy import text as _text

    try:
        with SessionLocal() as s:
            if (s.bind.dialect.name if s.bind is not None else "") != "postgresql":
                return False
            s.execute(_text("DROP INDEX IF EXISTS ix_phone_profiles_updated_at"))
            s.execute(_text("DROP INDEX IF EXISTS ix_phone_profiles_kind"))
            s.commit()
        logging.warning("[dbopt] 已删除 phone_profiles 的冗余索引")
        return True
    except Exception as e:
        logging.warning("[dbopt] 删索引失败：%s", e)
        return False


def _vacuum_phone_profiles() -> tuple[bool, str]:
    """VACUUM FULL 必须在事务外跑，所以要 AUTOCOMMIT 连接（仅 Postgres）。"""
    from sqlalchemy import text as _text

    try:
        if engine.dialect.name != "postgresql":
            return False, "只有 Postgres 需要这一步"
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(_text("VACUUM (FULL, ANALYZE) phone_profiles"))
        logging.warning("[dbopt] VACUUM FULL phone_profiles 完成")
        return True, ""
    except Exception as e:
        logging.warning("[dbopt] VACUUM 失败：%s", e)
        return False, f"{type(e).__name__}: {e}"


async def _pay_term_handler(message: Message) -> None:
    """管理员 `/支付期限`：看/改订单有效期。

    用法：`/支付期限` 看当前值；`/支付期限 5` 改成 5 分钟（默认按分钟）；
    `/支付期限 2h` 或 `/支付期限 2小时` 改成 2 小时。范围 1 分钟 ~ 7 天。
    """
    from database import get_config, set_config
    from utils.roles import admin_id_list

    if message.from_user is None or message.from_user.id not in admin_id_list():
        return

    parts = (message.text or "").split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""

    if arg:
        minutes = parse_pay_term(arg)
        if minutes is None or not (
            ORDER_TIMEOUT_MIN_MINUTES <= minutes <= ORDER_TIMEOUT_MAX_MINUTES
        ):
            await message.answer(
                "⚠️ 格式不对，可以这样写：\n"
                "<code>/支付期限 5</code>（5 分钟，默认按分钟）\n"
                "<code>/支付期限 30</code>（30 分钟）\n"
                "<code>/支付期限 2h</code>（2 小时）\n"
                f"范围：{ORDER_TIMEOUT_MIN_MINUTES} 分钟 ~ "
                f"{_fmt_duration(ORDER_TIMEOUT_MAX_MINUTES)}。",
                parse_mode=ParseMode.HTML,
            )
            return
        with SessionLocal() as session:
            set_config(session, "pay_timeout_minutes", f"{minutes:g}")
        await message.answer(
            f"✅ 订单有效期已改为 <b>{_fmt_duration(minutes)}</b>。\n\n"
            "· 超时判定与「订单已超时」提示立即按新值走；\n"
            "· 超时后订单变 timeout、停止扫描，但平台回调 / 「✅ 我已支付」仍能补到账。",
            parse_mode=ParseMode.HTML,
        )
        logging.warning(
            "[pay] 管理员 %s 把订单有效期改为 %g 分钟", message.from_user.id, minutes
        )
        return

    minutes = _order_timeout_minutes()
    await message.answer(
        "💳 <b>支付订单有效期</b>\n\n"
        f"当前：<b>{_fmt_duration(minutes)}</b>\n"
        f"范围：{ORDER_TIMEOUT_MIN_MINUTES} 分钟 ~ {_fmt_duration(ORDER_TIMEOUT_MAX_MINUTES)}\n\n"
        "· 超时判定与给用户的「订单已超时」提示都按这个值；\n"
        "· 超时后订单状态变 timeout，扫描器不再查它；\n"
        "· 但平台回调、以及用户点「✅ 我已支付」仍然能把钱补到账（只拦已支付）。\n\n"
        "改法：<code>/支付期限 5</code>（5 分钟）或 <code>/支付期限 2h</code>（2 小时）。",
        parse_mode=ParseMode.HTML,
    )


async def _diag_handler(message: Message) -> None:
    """管理员自检命令 /diag：一条命令看完所有关键状态。"""
    from utils.roles import admin_id_list

    if message.from_user is None or message.from_user.id not in admin_id_list():
        return

    bot = message.bot
    parts: list[str] = ["🩺 <b>自检报告</b>", ""]

    # Telegram 连通性 + 延迟
    t0 = time.perf_counter()
    try:
        await bot.get_me()
        parts.append(f"· Telegram：正常 {(time.perf_counter() - t0) * 1000:.0f} ms")
    except Exception as e:
        parts.append(f"· Telegram：<b>异常</b> {type(e).__name__}: {str(e)[:60]}")

    # 数据库
    t0 = time.perf_counter()
    try:
        with SessionLocal() as s:
            s.execute(select(User).limit(1))
        parts.append(f"· 数据库：正常 {(time.perf_counter() - t0) * 1000:.0f} ms")
    except Exception as e:
        parts.append(f"· 数据库：<b>异常</b> {type(e).__name__}: {str(e)[:60]}")

    # 小号（洗数据中转）
    try:
        from database import get_config as _gc
        from utils.telethon_client import userbot as _ub

        with SessionLocal() as s:
            alt_id = _gc(s, "alt_user_id", "") or "未记录"
            alt_status = _gc(s, "alt_status", "unknown")
        if _ub is not None and _ub.is_connected():
            parts.append(f"· 小号：在线（{alt_id}）")
        else:
            parts.append(f"· 小号：<b>离线</b>（状态 {alt_status}，ID {alt_id}）")
    except Exception as e:
        parts.append(f"· 小号：检测失败 {type(e).__name__}")

    # 磁盘（满了会导致所有文件下载失败）
    try:
        import tempfile as _tf
        import shutil as _sh

        u = _sh.disk_usage(_tf.gettempdir())
        parts.append(f"· 磁盘：剩余 {_fmt_bytes(u.free)} / 共 {_fmt_bytes(u.total)}")
    except Exception:
        pass

    # 待支付订单
    try:
        with SessionLocal() as s:
            n = len(
                list(
                    s.scalars(
                        select(PaymentOrder)
                        .where(PaymentOrder.status == "pending")
                        .limit(1000)
                    )
                )
            )
        parts.append(f"· 待支付订单：{n}")
    except Exception:
        pass

    # 账目对账：余额合计 vs 全期流水推算
    try:
        from sqlalchemy import func as _func

        from database import WashOrder

        with SessionLocal() as s:
            balance = float(
                s.scalar(select(_func.coalesce(_func.sum(User.wash_balance), 0.0)))
                or 0.0
            )

            def _total(t: str) -> float:
                return float(
                    s.scalar(
                        select(_func.coalesce(_func.sum(WashOrder.cost), 0.0)).where(
                            WashOrder.type == t
                        )
                    )
                    or 0.0
                )

            check = _total("recharge") + _total("lottery") - _total("deduct") + _total(
                "refund"
            )
        diff = balance - check
        flag = "✅" if abs(diff) < 1 else "⚠️"
        parts.append(
            f"· 账目：余额 ¥{balance:,.2f} / 流水 ¥{check:,.2f} / 差 ¥{diff:,.2f} {flag}"
        )
    except Exception as e:
        parts.append(f"· 账目：检查失败 {type(e).__name__}")

    try:
        from database import beijing_str as _bj_str

        _local = datetime.now().astimezone()
        parts.append(
            f"· 服务器时间：{_local:%Y-%m-%d %H:%M:%S}"
            f"（{_local.tzname()}，UTC{_local:%z}）｜北京时间：{_bj_str(utcnow())}"
        )
    except Exception:
        parts.append(f"· 服务器时间：{time.strftime('%Y-%m-%d %H:%M:%S')}")

    await message.answer("\n".join(parts), parse_mode=ParseMode.HTML)


async def _net_selftest(bot) -> None:
    """启动时连打 3 次 getMe，把耗时写进日志：用于判断链路是否稳定。

    正常应该 100~800 ms；如果出现接近超时（>5 秒）或失败，
    说明是网络层问题，不是业务代码问题。
    """
    for i in range(3):
        t0 = time.perf_counter()
        try:
            await bot.get_me()
            logging.info(
                "🛰 自检 getMe #%d 成功 %.0f ms",
                i + 1,
                (time.perf_counter() - t0) * 1000,
            )
        except Exception as e:
            logging.warning(
                "🛰 自检 getMe #%d 失败 %.0f ms：%s",
                i + 1,
                (time.perf_counter() - t0) * 1000,
                e,
            )
        await asyncio.sleep(1)

async def start_refund_notices(bot) -> None:
    """补发「洗数据超时退款」通知。

    退款本身是在 database.get_washed_breakdown() 里做的：那是同步的数据库层，
    拿不到 bot，所以只把通知落库（refund_notice:*），这里负责发出去并清理。
    """
    while True:
        await asyncio.sleep(20)
        try:
            from database import AppConfig, SessionLocal, delete_config

            with SessionLocal() as session:
                rows = list(
                    session.scalars(
                        select(AppConfig)
                        .where(AppConfig.key.like("refund_notice:%"))
                        .limit(20)
                    )
                )
                items = [(r.key or "", r.value or "") for r in rows]

            for key, value in items:
                try:
                    uid_s, amount_s, lines_s, code = (value.split(":", 3) + ["", "", "", ""])[:4]
                    uid = int(uid_s)
                    text = (
                        "💸 <b>洗数据超时退款</b>\n\n"
                        f"任务编号：<code>{code}</code>\n"
                        f"未回传行数：{int(lines_s or 0):,} 行\n"
                        f"退款金额：¥{float(amount_s or 0):.4f}\n\n"
                        "48 小时内没有收到洗数据结果，已按未回传部分退款到洗数据余额。"
                    )
                    await bot.send_message(uid, text, parse_mode=ParseMode.HTML)
                    logging.info("💸 已发送超时退款通知：用户 %s 任务 %s", uid, code)
                except Exception as e:
                    logging.warning("退款通知发送失败（%s）：%s", key, e)
                # 不论成功失败都删掉，避免坏数据反复重试刷屏
                try:
                    with SessionLocal() as session:
                        delete_config(session, key)
                except Exception:
                    pass
        except Exception as e:
            logging.warning("退款通知扫描异常：%s", e)


async def _refund_watch(bot) -> None:
    """后台：把超时退款请求推给管理员，让他们点按钮决定。"""
    from aiogram.utils.keyboard import InlineKeyboardBuilder

    from database import list_refund_requests, mark_refund_notified
    from database import SessionLocal as _S

    await asyncio.sleep(20)
    while True:
        try:
            with _S() as session:
                items = [i for i in list_refund_requests(session) if not i.get("notified")]
            admins = set(settings.ADMIN_IDS) | set(settings.SUPER_ADMIN_IDS)
            for item in items:
                code = item.get("code")
                kb = InlineKeyboardBuilder()
                kb.button(text="✅ 允许退款", callback_data=f"wash:refund:ok:{code}")
                kb.button(text="⛔ 不退（作废）", callback_data=f"wash:refund:no:{code}")
                kb.adjust(2)
                text = (
                    "💸 <b>超时退款待审批</b>\n\n"
                    f"· 任务码：<code>{code}</code>\n"
                    f"· 用户：<code>{item.get('uid')}</code>\n"
                    f"· 未回传行数：{int(item.get('lines') or 0):,}\n"
                    f"· 应退金额：<b>¥{float(item.get('amount') or 0):.4f}</b>\n\n"
                    "钱先留在账上，你点「允许退款」才真的退。"
                )
                sent = 0
                for admin in admins:
                    try:
                        await bot.send_message(admin, text, reply_markup=kb.as_markup())
                        sent += 1
                    except Exception:
                        continue
                mark_refund_notified(code)
                print(f"[wash] 已推送待审批退款 {code} 给 {sent} 个管理员")
        except Exception as e:
            print(f"[wash] 退款审批推送异常：{e}")
        await asyncio.sleep(120)


async def main() -> None:
    if not settings.BOT_TOKEN:
        raise SystemExit(
            "缺少 BOT_TOKEN 环境变量。请参考 .env.example 配置后再启动。"
        )

    init_db()

    # 启动时加载按钮图标配置到内存，避免每次构建菜单都查数据库
    from utils.keyboards import load_btn_icons
    load_btn_icons()

    # 显式设置连接超时：跨境网络抖动时不要让请求无限期挂着，
    # 超时后 aiogram 会抛 TelegramNetworkError，轮询/webhook 会自动重试。
    # 超时从 30 秒下调到 15 秒：挂死的请求尽快失败，用户等待时间减半。
    http_timeout = float(getattr(settings, "HTTP_TIMEOUT", 15) or 15)
    session_options = {"timeout": http_timeout}
    if settings.TELEGRAM_LOCAL_API_URL:
        from aiogram.client.telegram import TelegramAPIServer

        session_options["api"] = TelegramAPIServer.from_base(settings.TELEGRAM_LOCAL_API_URL, is_local=True)
    session = TgSession(**session_options)
    bot = TgBot(
        token=settings.BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    # 一次性的返佣默认值迁移：把旧默认（洗数据 5% / 会员 10%）改成 3% / 5%
    try:
        from database import SessionLocal as _SessionLocal
        from database import migrate_referral_defaults

        with _SessionLocal() as _s:
            _changed = migrate_referral_defaults(_s)
        if _changed:
            logging.info("返佣默认值已更新：%s", "；".join(_changed))
    except Exception as e:
        logging.warning("返佣默认值迁移失败：%s", e)

    storage = MemoryStorage()
    dp = Dispatcher(storage=storage)
    file_sessions = FileSessionCleanup(storage, idle_seconds=TEMP_KEEP_SECONDS, bot=bot)
    dp.update.outer_middleware(file_sessions)
    register_all_routers(dp)

    # 管理员自检命令：/diag（一条命令看完 Telegram/DB/小号/磁盘）
    from aiogram.filters import Command as _Command

    dp.message.register(_diag_handler, _Command("diag", "诊断"))
    # 时间自检 / 一次性修正
    from aiogram import F as _F

    dp.message.register(_time_entry, _Command("时间", "time", "tz"))
    dp.callback_query.register(_time_fix_cb, _F.data.startswith("time:"))
    dp.message.register(_load_handler, _Command("负载", "load", "资源"))
    dp.message.register(_dbopt_handler, _Command("库优化", "dbopt"))
    dp.message.register(_pay_term_handler, _Command("支付期限", "payterm"))
    dp.callback_query.register(_dbopt_cb, _F.data.startswith("dbopt:"))

    # 启动自检：把 getMe 的耗时打进日志，方便判断是不是网络层在拖
    asyncio.create_task(_net_selftest(bot))

    # 记录机器人用户名：邀请链接要用它拼 t.me/xxx?start=ref_<id>
    try:
        me = await bot.get_me()
        if me and me.username:
            from database import SessionLocal, set_config

            with SessionLocal() as _s:
                set_config(_s, "bot_username", me.username)
            logging.info("机器人用户名：@%s", me.username)
    except Exception as e:
        logging.warning("获取机器人用户名失败：%s", e)

    # 启动小号客户端（洗数据中转）
    from utils.telethon_client import start_userbot
    asyncio.create_task(start_userbot(bot))
    # 超时退款审批：把待审批的请求推给管理员（每条只推一次）
    asyncio.create_task(_refund_watch(bot))

    # 投递补发队列：网络恢复后自动把没发出去的结果补上
    try:
        from utils import outbox as _outbox

        asyncio.create_task(_outbox.worker(bot))
        print("[outbox] 补发队列已启动")
    except Exception as _e:
        print(f"[outbox] 启动失败：{_e}")

    # 启动会员到期提醒 + 每日对账日报
    from utils.reminders import start_reminders
    asyncio.create_task(start_reminders(bot))

    # 启动支付自动到账轮询（本文件自带，不依赖额外文件）
    asyncio.create_task(start_auto_credit(bot))

    asyncio.create_task(file_sessions.run())
    asyncio.create_task(start_temp_cleanup(file_sessions))

    # 启动超时退款通知补发（退款在数据库层静默发生，这里负责告知用户）
    asyncio.create_task(start_refund_notices(bot))

    # 启动洗数据结果补发：每分钟扫一次洗数据群最近 30 分钟的消息，
    # 把「已经处理好但没送到用户手上」的结果文件补发过去
    from utils.wash_resend import start_wash_resend
    asyncio.create_task(start_wash_resend(bot))

    # 全局异常兜底：记录日志并通知管理员（节流：30 分钟最多一条）
    _err_notify_state = {"ts": 0.0}

    @dp.errors()
    async def _on_global_error(event):
        exc = event.exception
        # 用户连点按钮 / 点开很久以前的按钮这类情况，Telegram 会返回 400，
        # 属于正常现象，不记录也不打扰管理员
        from utils.helpers import is_benign_update_error, is_network_error
        if is_benign_update_error(exc):
            logging.debug("忽略用户操作类异常：%s", exc)
            return
        if is_network_error(exc):
            # 连不上 Telegram（连接被重置/超时）：不是代码问题，
            # 30 分钟最多提示一次，避免网络抖动时刷屏。
            logging.warning("网络异常：%s", exc)
            now = time.time()
            if now - _err_notify_state["ts"] < 1800:
                return
            _err_notify_state["ts"] = now
            from utils.roles import admin_id_list

            for uid in admin_id_list():
                try:
                    await bot.send_message(
                        uid,
                        "🌐 <b>网络异常（不是程序故障）</b>\n\n"
                        "服务器暂时连不上 Telegram（连接被重置或超时）。\n"
                        "消息收发可能延迟，机器人会自动重试；"
                        "如果持续超过 10 分钟，建议检查服务器网络。",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
            return
        logging.error("未处理异常：%s", exc, exc_info=(type(exc), exc, exc.__traceback__))
        # 把出错的文件:行号也带上，否则只看到「类型」根本无从查起
        try:
            import traceback as _tb

            _frames = _tb.extract_tb(exc.__traceback__)
            _last = _frames[-1] if _frames else None
            where = (
                f"{_last.filename.rsplit('/', 1)[-1]}:{_last.lineno}（{_last.name}）"
                if _last
                else "未知"
            )
        except Exception:
            where = "未知"
        now = time.time()
        if now - _err_notify_state["ts"] < 1800:
            return
        _err_notify_state["ts"] = now
        from utils.roles import admin_id_list
        for uid in admin_id_list():
            try:
                await bot.send_message(
                    uid,
                    f"⚠️ <b>机器人出现异常</b>\n\n"
                    f"类型：{type(exc).__name__}\n"
                    f"位置：<code>{where}</code>\n"
                    f"详情：{str(exc)[:300]}",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

    # 内置网站 + 管理后台（可选模块：缺失时机器人照常运行，仅网站/后台不启用）
    try:
        from webapp import build_app
        app = build_app(bot)
    except ImportError:
        logging.warning("⚠️ 缺少 webapp.py（代码没传全），网站/后台未启用。请重新完整上传代码。")
        app = web.Application()

    if settings.WEBHOOK_DOMAIN:
        # ---- Webhook 模式（Railway 部署推荐） ----
        from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

        # webhook 密钥：未配置时自动生成随机值，防止任何人伪造 update 打我们的接口。
        # set_webhook 与请求校验用的是同一份值，双方都能对上，无需额外配置。
        webhook_secret = settings.WEBHOOK_SECRET or secrets.token_hex(32)
        await _set_webhook_with_retry(
            bot,
            url=f"{settings.WEBHOOK_DOMAIN}{settings.WEBHOOK_PATH}",
            secret_token=webhook_secret,
            allowed_updates=dp.resolve_used_update_types(),
        )
        SimpleRequestHandler(
            dispatcher=dp, bot=bot, secret_token=webhook_secret
        ).register(app, path=settings.WEBHOOK_PATH)
        setup_application(app, dp, bot=bot)

        logging.info("Webhook 模式：%s%s（端口 %s）", settings.WEBHOOK_DOMAIN, settings.WEBHOOK_PATH, settings.PORT)
    else:
        # ---- 长轮询模式（本地调试） ----
        logging.info("长轮询模式启动")
        # drop_pending_updates=True 会把重启期间积压的消息直接丢掉（不是延迟，是消失）。
        # 这里改成 False：重启后先把积压的 update 处理完，用户不会「发了没反应」。
        await bot.delete_webhook(drop_pending_updates=False)
        asyncio.create_task(dp.start_polling(bot))

    runner = web.AppRunner(app, access_log=None)  # 关闭访问日志，避免被刷时刷爆日志
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=settings.PORT)
    await site.start()
    logging.info("网站/后台已启动：http://0.0.0.0:%s （/ 介绍页，/admin 后台）", settings.PORT)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
