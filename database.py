"""数据库：用户 / 卡密 / 会员时长。

- 配置了 DATABASE_URL（Railway Postgres 等）则使用该库；
- 未配置则回退到本地 SQLite 文件 bot_data.db（适合本地调试）。
"""
import asyncio
import json
import random
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete as sa_delete, BigInteger, DateTime, Integer, String, create_engine, func, select, update
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from config import settings
from services.phone_key import PhoneKey, configure_phone_storage, encode_phone, uses_bigint


def normalize_db_url(url: str) -> str:
    """把 Railway 常见的 postgres:// 转为 SQLAlchemy 需要的驱动格式。"""
    if not url:
        return "sqlite:///./bot_data.db"
    if url.startswith("postgres://"):
        return "postgresql+psycopg2://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg2://" + url[len("postgresql://"):]
    return url


BJT = timezone(timedelta(hours=8))     # 北京时间（UTC+8）


def utcnow() -> datetime:
    """统一返回无时区 UTC 时间，兼容 SQLite / Postgres。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_beijing(dt: datetime) -> datetime:
    """把库里的时间转成北京时间（UTC+8）。

    库里统一存「无时区 UTC」。但如果某张表的列是 timestamptz，驱动会返回
    带时区的 datetime —— 那种情况必须按时区真正换算，不能再硬加 8 小时，
    否则会变成 +16 小时（这是「对不上 8 小时」最经典的原因之一）。
    """
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(BJT).replace(tzinfo=None)
    return dt + timedelta(hours=8)


def beijing_str(dt: datetime) -> str:
    """把 UTC 时间转成北京时间字符串。"""
    if dt is None:
        return "无"
    return to_beijing(dt).strftime("%Y-%m-%d %H:%M")


if settings.DATABASE_URL:
    _db_url = normalize_db_url(settings.DATABASE_URL)
    # SQLite 不允许连接跨线程使用：洗数据预撞库、撞库入库这类重活都在
    # asyncio.to_thread 里跑，连接会被线程池复用，必须关掉这个检查
    # （Postgres 等其它库不需要，传空字典也不影响）
    _connect_args = {"check_same_thread": False} if _db_url.startswith("sqlite") else {}
    engine = create_engine(_db_url, pool_pre_ping=True, connect_args=_connect_args)
else:
    # 本地调试用的 SQLite：check_same_thread 需放在 connect_args 中
    engine = create_engine(
        "sqlite:///./bot_data.db", connect_args={"check_same_thread": False}
    )
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # Telegram user_id
    username: Mapped[str] = mapped_column(String(255), default="")
    first_name: Mapped[str] = mapped_column(String(255), default="")
    registered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    membership_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    wash_balance: Mapped[float] = mapped_column(default=0.0)  # 洗数据余额（人民币 元）
    image_zip_credits: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    lottery_tickets: Mapped[int] = mapped_column(Integer, default=0)  # 高级抽奖次数
    cash_balance: Mapped[float] = mapped_column(default=0.0)  # 用户余额（元，可提现）
    inviter_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # 邀请人 tg id
    invite_code: Mapped[str] = mapped_column(String(16), default="", index=True)  # 自己的邀请码
    note: Mapped[str] = mapped_column(String(255), default="")  # 管理员备注（到处显示）


class CardKey(Base):
    __tablename__ = "card_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    days: Mapped[int] = mapped_column(Integer, default=30)
    created_by: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    used_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ReferralReward(Base):
    """邀请返佣流水。"""
    __tablename__ = "referral_rewards"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    inviter_id: Mapped[int] = mapped_column(BigInteger, index=True)  # 拿返佣的人
    invitee_id: Mapped[int] = mapped_column(BigInteger)              # 被邀请人
    kind: Mapped[str] = mapped_column(String(16), default="")        # wash_recharge / member_buy
    base_amount: Mapped[float] = mapped_column(default=0.0)          # 计佣基数（元）
    rate: Mapped[float] = mapped_column(default=0.0)                 # 返佣比例（%）
    reward: Mapped[float] = mapped_column(default=0.0)               # 实发金额（元，进洗数据余额）
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CashTransaction(Base):
    """用户余额流水（正数入账，负数出账）。"""
    __tablename__ = "cash_transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    amount: Mapped[float] = mapped_column(default=0.0)
    kind: Mapped[str] = mapped_column(String(24), default="")
    # referral（返佣）/ transfer_out（转洗数据）/ withdraw（提现）/ withdraw_refund（提现退回）
    # manual（管理员调整）
    note: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class WithdrawRequest(Base):
    """提现申请。"""
    __tablename__ = "withdraw_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    amount: Mapped[float] = mapped_column(default=0.0)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/done/rejected
    note: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    handled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    handled_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class AppConfig(Base):
    """全局可配置项（key-value 结构），存欢迎语等可编辑文案。"""
    __tablename__ = "app_config"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String, default="")


class PaymentOrder(Base):
    """支付订单表。"""
    __tablename__ = "payment_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # 商户订单号
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)  # Telegram 用户 ID
    days: Mapped[int] = mapped_column(Integer)  # 购买的会员天数
    amount: Mapped[str] = mapped_column(String(32))  # 支付金额
    coin: Mapped[str] = mapped_column(String(16), default="usdt")  # 币种
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending/paid/timeout
    txid: Mapped[str | None] = mapped_column(String(64), nullable=True)  # 平台交易号
    pay_url: Mapped[str | None] = mapped_column(String, nullable=True)  # 支付链接
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WashOrder(Base):
    __tablename__ = "wash_orders"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)  # 用户ID
    filename: Mapped[str] = mapped_column(String(255))  # 文件名
    row_count: Mapped[int] = mapped_column(Integer)  # 行数
    cost: Mapped[float] = mapped_column(default=0.0)  # 费用（人民币）
    type: Mapped[str] = mapped_column(String(16))  # recharge（充值）/ deduct（洗数据扣费）
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class WashHistory(Base):
    __tablename__ = "wash_history"

    code: Mapped[str] = mapped_column(String(7), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    submitted_at: Mapped[int] = mapped_column(BigInteger)
    service: Mapped[str] = mapped_column(String(80))
    filenames: Mapped[str] = mapped_column(String)
    row_count: Mapped[int] = mapped_column(Integer)
    cost: Mapped[float] = mapped_column(default=0.0)


class PhoneProfile(Base):
    """号码画像库（撞库用）：号码 → 苹果/安卓。

    数据来源：恢复的苹果和安卓分段文件，以及洗数据结果自动入库。
    撞库时只查这张表，不调用外部洗数据服务。
    """

    __tablename__ = "phone_profiles"

    phone: Mapped[str] = mapped_column(PhoneKey(), primary_key=True)
    kind: Mapped[str] = mapped_column(String(8), index=True)  # 苹果 / 安卓
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


def normalize_profile_phone(raw: str) -> str:
    """从任意文本里取出一个手机号（优先匹配 1[3-9] 开头的 11 位）。"""
    import re as _re

    digits = _re.sub(r"\D", "", raw or "")
    m = _re.search(r"1[3-9]\d{9}", digits)
    if m:
        return m.group(0)
    if len(digits) > 11:
        digits = digits[-11:]
    return digits if len(digits) == 11 else ""


def upsert_phone_profiles(session, pairs) -> tuple[int, int]:
    """批量写入 (号码, 类型)，返回 (新增, 更新)。"""
    batch = {}
    for phone, kind in pairs:
        if phone and kind in ("苹果", "安卓"):
            batch[phone] = kind
    if not batch:
        return 0, 0

    existing: dict[str, str] = {}
    phones = list(batch)
    for i in range(0, len(phones), 500):
        chunk = phones[i : i + 500]
        for row in session.scalars(
            select(PhoneProfile).where(PhoneProfile.phone.in_(chunk))
        ):
            existing[row.phone] = row.kind

    added = updated = 0
    for phone, kind in batch.items():
        if phone in existing:
            if existing[phone] != kind:
                row = session.get(PhoneProfile, phone)
                if row is not None:
                    row.kind = kind
                    updated += 1
        else:
            session.add(PhoneProfile(phone=phone, kind=kind))
            added += 1
    session.commit()
    return added, updated


def bulk_add_phone_profiles(session, pairs, chunk: int = 5000) -> int:
    """批量写入 (号码, 类型)，用多行 INSERT + ON CONFLICT DO NOTHING。

    逐条 ORM add 对几十万行太慢，这里按方言生成多行 INSERT。
    返回实际提交的行数（重复的会被数据库忽略）。
    """
    from sqlalchemy import insert

    items = [
        {"phone": p, "kind": k}
        for p, k in pairs
        if p and k in ("苹果", "安卓")
    ]
    if not items:
        return 0

    dialect = ""
    try:
        dialect = session.bind.dialect.name if session.bind is not None else ""
    except Exception:
        dialect = ""

    stmt = None
    try:
        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert as _ins

            stmt = _ins(PhoneProfile).on_conflict_do_nothing(
                index_elements=["phone"]
            )
        elif dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert as _ins

            stmt = _ins(PhoneProfile).on_conflict_do_nothing(
                index_elements=["phone"]
            )
    except Exception:
        stmt = None
    if stmt is None:
        stmt = insert(PhoneProfile)

    written = 0
    for i in range(0, len(items), chunk):
        part = items[i : i + chunk]
        # 关键：把整批塞进 values()，生成「单条多行 INSERT」。
        # 直接 execute(stmt, part) 会走 executemany，一行一次往返，慢几十倍。
        res = session.execute(stmt.values(part))
        session.commit()
        # rowcount 才是真正插进去的行数：ON CONFLICT DO NOTHING 命中的重复行不算。
        # 拿不到就用本批长度兜底（有的驱动返回 -1）。
        rows = getattr(res, "rowcount", -1)
        written += rows if isinstance(rows, int) and rows >= 0 else len(part)
    if written:
        _invalidate_library_cache()
    return written


def bulk_upsert_phone_profiles(session, pairs, chunk: int = 5000) -> dict:
    """批量写入 (号码, 类型)，**先去重再写**。

    规则（洗完的苹果自动入库用）：
    · 这批里重复的号码只算一次；
    · 库里没有的 → 新增；
    · 库里已有但类型不同（安卓→苹果）→ 改正；
    · 库里已有且就是苹果 → 直接跳过，不写、不刷新时间（省 IO，也不产生重复）。

    返回 {"new": 新增, "updated": 改正, "skipped": 已存在跳过, "total": 去重后总数}。
    """
    # ① 批内去重：同一号码只留一次（后出现的类型优先）
    want: dict[str, str] = {}
    for p, k in pairs:
        if p and k in ("苹果", "安卓"):
            want[p] = k
    if not want:
        return {"new": 0, "updated": 0, "skipped": 0, "total": 0}

    # ② 查库里已有什么，分成「新增 / 改正 / 跳过」
    existing: dict[str, str] = {}
    phones = list(want)
    for i in range(0, len(phones), 500):
        part = phones[i : i + 500]
        for row in session.scalars(
            select(PhoneProfile).where(PhoneProfile.phone.in_(part))
        ):
            existing[row.phone] = row.kind

    to_insert: list[dict] = []
    to_update: list[dict] = []
    skipped = 0
    for phone, kind in want.items():
        old = existing.get(phone)
        if old is None:
            to_insert.append({"phone": phone, "kind": kind})
        elif old != kind:
            to_update.append({"phone": phone, "kind": kind})
        else:
            skipped += 1

    result = {
        "new": 0,
        "updated": 0,
        "skipped": skipped,
        "total": len(want),
    }

    dialect = ""
    try:
        dialect = session.bind.dialect.name if session.bind is not None else ""
    except Exception:
        dialect = ""

    def _stmt(mode: str):
        """mode=insert 只插不覆盖；mode=update 冲突时改类型。"""
        try:
            if dialect == "postgresql":
                from sqlalchemy.dialects.postgresql import insert as _ins
            elif dialect == "sqlite":
                from sqlalchemy.dialects.sqlite import insert as _ins
            else:
                return None
            base = _ins(PhoneProfile)
            if mode == "insert":
                return base.on_conflict_do_nothing(index_elements=["phone"])
            return base.on_conflict_do_update(
                index_elements=["phone"],
                set_={"kind": base.excluded.kind, "updated_at": func.now()},
            )
        except Exception:
            return None

    if to_insert:
        stmt = _stmt("insert")
        if stmt is None:
            for item in to_insert:
                session.add(PhoneProfile(phone=item["phone"], kind=item["kind"]))
            session.commit()
            result["new"] = len(to_insert)
        else:
            for i in range(0, len(to_insert), chunk):
                part = to_insert[i : i + chunk]
                session.execute(stmt.values(part))
                session.commit()
                result["new"] += len(part)

    if to_update:
        stmt = _stmt("update")
        if stmt is None:
            for item in to_update:
                row = session.get(PhoneProfile, item["phone"])
                if row is not None:
                    row.kind = item["kind"]
            session.commit()
            result["updated"] = len(to_update)
        else:
            for i in range(0, len(to_update), chunk):
                part = to_update[i : i + chunk]
                session.execute(stmt.values(part))
                session.commit()
                result["updated"] += len(part)

    if result["new"] or result["updated"]:
        _invalidate_library_cache()
    return result


def lookup_phone_profiles(session, phones, on_progress=None, chunk: int | None = None):
    """批量查询号码类型，返回 {号码: 苹果/安卓}。

    两个性能点（撞库 15 万号时会很明显）：
    1. PostgreSQL 走 `phone = ANY(:arr)`，一批 5000 个只用一条 SQL；
       以前是 500 个一条，15 万号要打 300 次库，慢的时候一条就要几十毫秒。
    2. 支持进度回调：每查完一批就回报一次，前端的进度条不会卡在 0%。
    """
    result: dict[str, str] = {}
    uniq = [p for p in dict.fromkeys(phones) if p]
    total = len(uniq)
    if not total:
        return result

    is_pg = False
    try:
        is_pg = session.bind is not None and session.bind.dialect.name == "postgresql"
    except Exception:
        is_pg = False

    step = chunk or (20000 if is_pg else 900)
    for i in range(0, total, step):
        part = uniq[i : i + step]
        if is_pg:
            from sqlalchemy import any_, bindparam
            from sqlalchemy.dialects.postgresql import ARRAY

            if uses_bigint(session.bind.dialect):
                # A key the numeric store cannot represent is a lookup miss.
                valid = []
                for phone in part:
                    try:
                        key = encode_phone(phone)
                    except ValueError:
                        continue
                    valid.append(key)
                key_type = BigInteger()
            else:
                valid = part
                key_type = String(20)
            array = bindparam("phones", type_=ARRAY(key_type))
            stmt = select(PhoneProfile.phone, PhoneProfile.kind).where(PhoneProfile.phone == any_(array))
            rows = session.execute(stmt, {"phones": valid})
            for phone, kind in rows:
                result[str(phone)] = str(kind)
        else:
            for row in session.scalars(
                select(PhoneProfile).where(PhoneProfile.phone.in_(part))
            ):
                result[row.phone] = row.kind
        if on_progress is not None:
            try:
                on_progress(min(i + step, total), total)
            except Exception:
                pass
    return result


def _invalidate_library_cache() -> None:
    """号码库变了：让预撞库的「苹果数量」缓存失效。

    services.im_prewash 只在函数里 import database，这里反向 import 也只是函数内，
    不会造成循环导入。
    """
    try:
        from services import im_prewash

        im_prewash.invalidate_library_cache()
    except Exception:
        pass


def downgrade_phone_profiles(session, phones, chunk: int = 5000) -> dict:
    """把库里的「苹果」降级成「安卓」：群里洗完判定不是苹果的那批号。

    场景：本地库说某 1.7 万个号是苹果，送去群洗只回来 1 万个苹果，
    剩下 7000 个被群里判成不是苹果 —— 那它们就该在库里改成安卓，
    否则下次还会被当苹果送群，白花钱、客户还等着。

    只改 kind='苹果' 的行（已经是安卓的不动），返回 {"checked", "downgraded"}。
    """
    items = [p for p in dict.fromkeys(phones or []) if p]
    if not items:
        return {"checked": 0, "downgraded": 0}

    updated = 0
    for i in range(0, len(items), chunk):
        part = items[i : i + chunk]
        res = session.execute(
            update(PhoneProfile)
            .where(PhoneProfile.phone.in_(part), PhoneProfile.kind == "苹果")
            .values(kind="安卓", updated_at=func.now())
        )
        session.commit()
        rows = getattr(res, "rowcount", -1)
        if isinstance(rows, int) and rows > 0:
            updated += rows
    if updated:
        _invalidate_library_cache()
    return {"checked": len(items), "downgraded": updated}


def count_phone_profiles(session) -> dict:
    """撞库号码库统计：{'total': 总数, 'apple': 苹果数, 'android': 安卓数}。"""
    total = int(
        session.scalar(select(func.count()).select_from(PhoneProfile)) or 0
    )
    apple = int(
        session.scalar(
            select(func.count())
            .select_from(PhoneProfile)
            .where(PhoneProfile.kind == "苹果")
        )
        or 0
    )
    return {"total": total, "apple": apple, "android": max(0, total - apple)}


def clear_phone_profiles(session, kind: str = "") -> int:
    """清空撞库号码库，返回删除条数（不可恢复）。

    kind 为空删除全部；传「苹果」/「安卓」只删那一类。

    库里有几千万行时，一条 DELETE 会长时间锁表、写爆 WAL，甚至把请求拖到
    超时（表现就是「点了按钮没反应」）。所以：
    - Postgres（线上）：整表清空直接 TRUNCATE，几千万行也是秒级；
    - SQLite / 只删某一类：分批删（每批 2 万行提交一次），不会一个长事务卡死。
    """
    one_kind = kind in ("苹果", "安卓")
    count_stmt = select(func.count()).select_from(PhoneProfile)
    if one_kind:
        count_stmt = count_stmt.where(PhoneProfile.kind == kind)
    removed = int(session.scalar(count_stmt) or 0)
    if removed <= 0:
        return 0

    try:
        dialect = session.bind.dialect.name if session.bind is not None else ""
    except Exception:
        dialect = ""

    if dialect == "postgresql" and not one_kind:
        # TRUNCATE 不逐行写 WAL，3000 万行也是秒级
        from sqlalchemy import text as sa_text

        session.execute(sa_text("TRUNCATE TABLE phone_profiles"))
        session.commit()
        _invalidate_library_cache()
        return removed

    batch = 20000
    while True:
        stmt = select(PhoneProfile.phone).limit(batch)
        if one_kind:
            stmt = stmt.where(PhoneProfile.kind == kind)
        keys = list(session.scalars(stmt))
        if not keys:
            break
        session.execute(sa_delete(PhoneProfile).where(PhoneProfile.phone.in_(keys)))
        session.commit()
    _invalidate_library_cache()
    return removed


class DropRecord(Base):
    """隐藏掉落记录：使用功能时概率掉落会员天数，管理员后台可查。"""

    __tablename__ = "drop_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)  # 用户ID
    username: Mapped[str] = mapped_column(String(255), default="")  # 用户名
    feature: Mapped[str] = mapped_column(String(64))  # 功能名（如 文件切割）
    days: Mapped[int] = mapped_column(Integer)  # 掉落天数
    is_wash: Mapped[bool] = mapped_column(default=False)  # 是否洗数据掉落
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class LotteryRecord(Base):
    """抽奖/兑换记录：用户抽奖结果，管理员后台可查。"""

    __tablename__ = "lottery_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)  # 用户ID
    username: Mapped[str] = mapped_column(String(255), default="")  # 用户名
    source: Mapped[str] = mapped_column(String(16), default="ordinary")  # ordinary / premium / redeem
    prize_type: Mapped[str] = mapped_column(String(16))  # days / wash_balance / ticket / none
    prize_value: Mapped[float] = mapped_column(default=0.0)
    prize_label: Mapped[str] = mapped_column(String(128), default="")  # 如 3 天会员
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditLog(Base):
    """后台操作审计：谁在什么时候做了什么。"""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    admin: Mapped[str] = mapped_column(String(64), default="")  # 操作者（后台登录用户名）
    action: Mapped[str] = mapped_column(String(64), default="")  # 操作类型
    detail: Mapped[str] = mapped_column(String(512), default="")  # 详情
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


def log_audit(session, admin: str, action: str, detail: str = "") -> None:
    """记录一条后台操作审计。"""
    session.add(AuditLog(admin=str(admin or "")[:64], action=str(action or "")[:64], detail=str(detail or "")[:512]))
    session.commit()


def get_audit_logs(session, limit: int = 50) -> list[AuditLog]:
    """最近操作记录（新→旧）。"""
    return list(session.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)))


def init_db(max_retries: int = 10, retry_interval: float = 3.0) -> None:
    """初始化数据库表，带重试机制（等数据库启动）。"""
    last_err = None
    for i in range(max_retries):
        try:
            configure_phone_storage(engine)
            Base.metadata.create_all(engine)
            # 自动迁移：给老表加新字段
            _auto_migrate()
            return
        except Exception as e:
            last_err = e
            if i < max_retries - 1:
                wait = retry_interval * (i + 1)  # 递增等待：3s, 6s, 9s...
                print(f"⚠️ 数据库连接失败，{wait:.0f} 秒后重试 ({i+1}/{max_retries})...")
                time.sleep(wait)
    # 重试完还是失败，打印错误但不直接崩，让机器人降级用 SQLite 或继续跑
    print(f"❌ 数据库连接最终失败：{last_err}")
    print("⚠️ 继续启动，但数据库相关功能可能不可用。")


def get_or_create_user(
    session, tg_id: int, username: str = "", first_name: str = ""
) -> User:
    user = session.get(User, tg_id)
    if user is None:
        user = User(id=tg_id, username=username, first_name=first_name)
        session.add(user)
        session.commit()
    else:
        changed = False
        if username and username != user.username:
            user.username = username
            changed = True
        if first_name and first_name != user.first_name:
            user.first_name = first_name
            changed = True
        if changed:
            session.commit()
    return user


def _auto_migrate() -> None:
    """自动迁移：给老表加新字段，避免老数据库报错。"""
    from sqlalchemy import text, inspect
    inspector = inspect(engine)
    # 检查 users 表有没有 wash_balance / lottery_tickets 字段
    if "users" in inspector.get_table_names():
        cols = [c["name"] for c in inspector.get_columns("users")]
        if "image_zip_credits" not in cols:
            with engine.begin() as conn:
                if engine.dialect.name == "postgresql":
                    conn.exec_driver_sql("ALTER TABLE users ADD COLUMN IF NOT EXISTS image_zip_credits INTEGER NOT NULL DEFAULT 0")
                else:
                    conn.exec_driver_sql("ALTER TABLE users ADD COLUMN image_zip_credits INTEGER NOT NULL DEFAULT 0")
        if "wash_balance" not in cols:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN wash_balance FLOAT DEFAULT 0.0"))
                conn.commit()
        if "lottery_tickets" not in cols:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN lottery_tickets INTEGER DEFAULT 0"))
                conn.commit()
        if "inviter_id" not in cols:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN inviter_id BIGINT"))
                conn.commit()
        if "invite_code" not in cols:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN invite_code VARCHAR(16) DEFAULT ''"))
                conn.commit()
        if "cash_balance" not in cols:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN cash_balance FLOAT DEFAULT 0.0"))
                conn.commit()
        if "note" not in cols:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN note VARCHAR(255) DEFAULT ''"))
                conn.commit()


def is_member(user: User) -> bool:
    return user.membership_expires_at is not None and user.membership_expires_at > utcnow()


def get_wash_balance(session, tg_id: int) -> float:
    """获取用户洗数据余额（万行）。"""
    user = session.get(User, tg_id)
    return user.wash_balance if user else 0.0


def add_wash_balance(session, tg_id: int, amount: float) -> None:
    """给用户增加洗数据余额（原子更新，并发不会丢钱）。"""
    from sqlalchemy import update

    session.execute(
        update(User)
        .where(User.id == tg_id)
        .values(wash_balance=func_coalesce(User.wash_balance) + amount)
    )
    session.commit()


def _add_wash_balance_stmt(session, tg_id: int, amount: float) -> int:
    """只执行加余额语句，不提交（供需要和其它写操作同一事务的场景）。

    返回受影响行数：0 表示用户不存在，调用方要告警而不是当成功。
    """
    from sqlalchemy import update

    result = session.execute(
        update(User)
        .where(User.id == tg_id)
        .values(wash_balance=func_coalesce(User.wash_balance) + amount)
    )
    return result.rowcount


def deduct_wash_balance(session, tg_id: int, amount: float) -> bool:
    """扣除用户洗数据余额，余额不足返回 False。

    用「条件更新」一次完成判断与扣减：并发提交多个任务时不会因为
    同时读到同一个余额而把余额扣成负数（那样等于白送洗数据）。
    """
    from sqlalchemy import update

    result = session.execute(
        update(User)
        .where(User.id == tg_id, func_coalesce(User.wash_balance) >= amount)
        .values(wash_balance=func_coalesce(User.wash_balance) - amount)
    )
    session.commit()
    return result.rowcount == 1


def func_coalesce(col):
    """COALESCE(col, 0)，兼容 SQLite / Postgres。"""
    from sqlalchemy import func

    return func.coalesce(col, 0)


def time_verdict(off_hours: float) -> str:
    """把「最近一条写入时间 − 现在(UTC)」的小时偏差翻译成结论（/时间 用）。

    ok                写入是 UTC，正常
    stored_beijing    库里存的是北京时间（写入多了 8 小时）
    stored_utc_minus8 库里比 UTC 少 8 小时（写反了）
    unknown           看起来不是整 8 小时，需要人工判断
    """
    if abs(off_hours) <= 0.1:
        return "ok"
    if 7.5 <= off_hours <= 8.5:
        return "stored_beijing"
    if -8.5 <= off_hours <= -7.5:
        return "stored_utc_minus8"
    return "unknown"


def shift_all_times(session, hours: float) -> dict:
    """一次性修正：把**所有表**里的时间列整体平移 N 小时（默认 -8）。

    只在确认「库里存的是北京时间」之后才用。Postgres 走 `col + interval`，
    SQLite 走 `datetime(col, '±N hours')`，每种方言都是一条 SQL，不会逐行慢跑。
    """
    dialect = ""
    try:
        dialect = session.bind.dialect.name if session.bind is not None else ""
    except Exception:
        dialect = ""

    delta = timedelta(hours=hours)
    sign = "+" if hours >= 0 else "-"
    hours_txt = f"{sign}{abs(hours):g} hours"

    report: dict[str, int] = {}
    for table in Base.metadata.sorted_tables:
        for col in table.columns:
            if not isinstance(col.type, DateTime):
                continue
            if dialect == "sqlite":
                expr = func.datetime(col, hours_txt)
            else:
                expr = col + delta  # Postgres 等支持 datetime + interval
            stmt = table.update().where(col.is_not(None)).values({col.name: expr})
            res = session.execute(stmt)
            report[f"{table.name}.{col.name}"] = int(res.rowcount or 0)
    session.commit()
    report["__hours__"] = int(hours)
    report["__rows__"] = sum(v for k, v in report.items() if not k.startswith("__"))
    return report


def remaining_days(user: User) -> int:
    if not user.membership_expires_at:
        return 0
    diff = user.membership_expires_at - utcnow()
    days = diff.days
    if diff.seconds > 0:
        days += 1
    return max(0, days)


def _gen_code() -> str:
    """生成卡密：XXXX-XXXX-XXXX（去掉易混淆字符 0/O/1/I）。

    用 secrets 而不是 random：random 是 Mersenne Twister，输出序列可预测，
    卡密属于凭据，必须用密码学安全随机源。
    """
    import secrets

    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "-".join(
        "".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3)
    )


def create_cards(session, count: int, days: int, admin_id: int) -> list[str]:
    codes: list[str] = []
    for _ in range(count):
        while True:
            code = _gen_code()
            exists = session.scalar(select(CardKey).where(CardKey.code == code))
            if not exists:
                break
        session.add(CardKey(code=code, days=days, created_by=admin_id))
        codes.append(code)
    session.commit()
    return codes


def redeem_card(session, tg_id: int, code: str) -> tuple[bool, str]:
    """兑换卡密：给用户增加使用天数。返回 (是否成功, 提示文本)。"""
    code = code.strip().upper()
    card = session.scalar(select(CardKey).where(CardKey.code == code))
    if card is None:
        return False, "❌ 卡密不存在，请检查后重试。"
    claimed = session.execute(update(CardKey).where(
        CardKey.id == card.id, CardKey.used_by.is_(None),
    ).values(used_by=tg_id, used_at=utcnow()))
    if claimed.rowcount != 1:
        return False, "❌ 该卡密已被使用，无法重复兑换。"

    expiry, first = grant_membership(session, tg_id, card.days, card_id=card.id)
    session.commit()
    return (
        True,
        f"✅ 兑换成功！会员有效期增加 {card.days} 天，"
        f"当前到期时间：{beijing_str(expiry)}（北京时间）。"
        + (MEMBERSHIP_GROUP_INVITE if first else ""),
    )


def delete_card(session, code: str) -> tuple[bool, str]:
    """按卡密删除（不区分大小写）。返回 (是否成功, 提示文本)。"""
    code = code.strip().upper()
    card = session.scalar(select(CardKey).where(CardKey.code == code))
    if card is None:
        return False, "❌ 卡密不存在。"
    used = card.used_by is not None
    session.delete(card)
    session.commit()
    if used:
        return True, "🗑️ 已删除该卡密（此前已被使用，不影响已发放的会员时长）。"
    return True, "🗑️ 已删除该未使用卡密。"


def find_user(session, key: str):
    """按数字 ID 或用户名（可带 @，不区分大小写）查找用户。"""
    key = key.strip()
    if key.isdigit():
        return session.get(User, int(key))
    name = key.lstrip("@").lower()
    return session.scalar(select(User).where(func.lower(User.username) == name))


def get_user_by_id(session, user_id: int):
    """按 Telegram ID 直接查用户。"""
    return session.get(User, user_id)


MEMBERSHIP_GROUP_INVITE = "\n\n👉 会员群：@sechou\n欢迎进群查看通知。"


def _lock_membership_user(session, user_id: int):
    # A write locks the user in PostgreSQL and serializes writers in SQLite.
    session.execute(update(User).where(User.id == user_id).values(membership_expires_at=User.membership_expires_at))
    return session.get(User, user_id, populate_existing=True)


def grant_membership(session, user_id: int, days: int, *, payment_id=None, card_id=None) -> tuple[datetime, bool]:
    """Extend membership and record its first activation in the caller's transaction."""
    user = _lock_membership_user(session, user_id)
    marker = f"membership_started:{user_id}"
    first = False
    if session.get(AppConfig, marker) is None:
        first = user.membership_expires_at is None
        if first:
            paid = select(PaymentOrder.id).where(
                PaymentOrder.user_id == user_id, PaymentOrder.status == "paid", PaymentOrder.days > 0,
            )
            redeemed = select(CardKey.id).where(CardKey.used_by == user_id)
            if payment_id is not None:
                paid = paid.where(PaymentOrder.id != payment_id)
            if card_id is not None:
                redeemed = redeemed.where(CardKey.id != card_id)
            first = session.scalar(paid.limit(1)) is None and session.scalar(redeemed.limit(1)) is None
        session.add(AppConfig(key=marker, value="1"))
    now = utcnow()
    expiry = max(now, user.membership_expires_at or now) + timedelta(days=days)
    user.membership_expires_at = expiry
    return expiry, first


def add_user_days(session, user: User, days: int) -> str:
    """给用户添加会员天数，已过期则从现在起算。"""
    expiry, _ = grant_membership(session, user.id, days)
    session.commit()
    return (
        f"✅ 已为 <b>{user.id}</b> 添加 {days} 天会员。\n"
        f"当前到期时间：{beijing_str(expiry)}（北京时间）。"
    )


def deduct_user_days(session, user: User, days: int) -> str:
    """扣除用户会员天数。扣到 0 或以下则会员失效。"""
    user = _lock_membership_user(session, user.id)
    if not user.membership_expires_at:
        return f"ℹ️ 用户 <b>{user.id}</b> 当前没有会员时长，无需扣除。"
    new_exp = user.membership_expires_at - timedelta(days=days)
    if new_exp <= utcnow():
        marker = f"membership_started:{user.id}"
        if session.get(AppConfig, marker) is None:
            session.add(AppConfig(key=marker, value="1"))
        user.membership_expires_at = None
        session.commit()
        return f"✅ 已为用户 <b>{user.id}</b> 扣除 {days} 天，该用户会员已到期失效。"
    user.membership_expires_at = new_exp
    session.commit()
    return (
        f"✅ 已为用户 <b>{user.id}</b> 扣除 {days} 天。\n"
        f"当前到期时间：{beijing_str(new_exp)}（北京时间）。"
    )


# ──────────────────────────────────────────────
# 全局配置读写
# ──────────────────────────────────────────────

DEFAULT_WELCOME_TEXT = (
    "<b>👋 欢迎使用 TXT 文件处理机器人</b>\n\n"
    "选择下方按钮开始使用：\n\n"
    "📄 文件切割 —— 按行数切割 TXT，可选插入手机号\n"
    "🗜️ 解压Zip提取TXT —— 从 ZIP 中提取 TXT 文件\n"
    "✏️ 批量重命名 —— 批量重命名 TXT 文件\n"
    "📇 号码转VCF —— 手机号列表转通讯录 VCF\n"
    "📱 单转双排 —— 一行一个手机号转换为一行两个，空格分隔\n"
    "🔄 号码去重 —— 去除重复手机号\n"
    "📊 号码分类 —— 按运营商/地区批量分组\n"
    "📚 合并文本 —— 多个 TXT 合并为一个\n"
    "🔀 定制分包 —— 识别字段类型并按指定顺序重排\n\n"
    "普通会员可使用普通会员功能；VIP 月卡另含图片会员，可不限次数使用图片工具。"
)


def get_config(session, key: str, default: str = "") -> str:
    """读取配置项，不存在返回默认值。"""
    row = session.get(AppConfig, key)
    return row.value if row else default


def set_config(session, key: str, value: str) -> None:
    """写入配置项。"""
    row = session.get(AppConfig, key)
    if row:
        row.value = value
    else:
        session.add(AppConfig(key=key, value=value))
    session.commit()


def delete_config(session, key: str) -> None:
    """删除配置项。"""
    row = session.get(AppConfig, key)
    if row:
        session.delete(row)
        session.commit()


# ──────────────────────────────────────────────
# 管理员列表（数据库动态管理，总管理员通过管理面板增删）
# ──────────────────────────────────────────────

def get_admin_ids(session) -> list[int]:
    """读取数据库中的动态管理员 ID 列表。"""
    raw = get_config(session, "admin_ids", "")
    ids = []
    for x in raw.replace(",", " ").split():
        if x.strip().isdigit():
            ids.append(int(x.strip()))
    return ids


def add_admin_id(session, tg_id: int) -> bool:
    """添加动态管理员，已存在返回 False。"""
    ids = get_admin_ids(session)
    if tg_id in ids:
        return False
    ids.append(tg_id)
    set_config(session, "admin_ids", ",".join(str(i) for i in ids))
    return True


def remove_admin_id(session, tg_id: int) -> bool:
    """删除动态管理员，不存在返回 False。"""
    ids = get_admin_ids(session)
    if tg_id not in ids:
        return False
    ids.remove(tg_id)
    set_config(session, "admin_ids", ",".join(str(i) for i in ids))
    return True


# ──────────────────────────────────────────────
# 套餐配置（默认值，后台可改）
# 格式：JSON 字符串，[{"days": 7, "price": 5}, {"days": 30, "price": 15}, ...]
# ──────────────────────────────────────────────

DEFAULT_PLANS = '[{"days": 7, "price": 1}, {"days": 30, "price": 3}, {"days": 90, "price": 8}, {"days": 365, "price": 25}]'


def get_plans(session) -> list[dict]:
    """读取套餐列表，返回 [{days, price}, ...]。"""
    import json
    raw = get_config(session, "plans", DEFAULT_PLANS)
    try:
        plans = json.loads(raw)
        # 简单校验
        result = []
        for p in plans:
            if "days" in p and "price" in p:
                result.append({"days": int(p["days"]), "price": float(p["price"])})
        return sorted(result, key=lambda x: x["days"])
    except Exception:
        return [{"days": 7, "price": 5}, {"days": 30, "price": 15}]


def set_plans(session, plans: list[dict]) -> None:
    """保存套餐列表。"""
    import json
    set_config(session, "plans", json.dumps(plans, ensure_ascii=False))


# ---------------- 洗数据定价 ----------------

DEFAULT_WASH_PRICES = [
    {"min_rows": 0, "price_per_row": 0.0013},  # 约 0.13 厘/行
    {"min_rows": 100000, "price_per_row": 0.0010},  # 约 0.1 厘/行
]

DEFAULT_USDT_RATE = 6.8  # 1 USDT = 6.8 人民币（兜底用）


def _fetch_usdt_rate_online() -> float | None:
    """同步请求免费汇率 API，返回 USD→CNY 汇率；失败返回 None。

    注意：这是阻塞的网络请求，不要在事件循环里直接调用，
    async 场景请用 get_usdt_rate_async（内部丢线程池执行）。
    """
    try:
        import requests
        # 用免费的汇率 API
        resp = requests.get("https://api.exchangerate-api.com/v4/latest/USD", timeout=5)
        data = resp.json()
        return float(data.get("rates", {}).get("CNY", DEFAULT_USDT_RATE))
    except Exception:
        return None


def _fallback_usdt_rate(session) -> float:
    """汇率 API 不可用时：先取管理员配置的固定汇率，再兜底默认值。"""
    raw = get_config(session, "usdt_rate", "")
    if raw:
        try:
            return float(raw)
        except Exception:
            pass
    return DEFAULT_USDT_RATE


def get_usdt_rate(session) -> float:
    """获取 USDT 对人民币汇率（实时，失败则用配置/默认值）。同步版本。"""
    rate = _fetch_usdt_rate_online()
    return rate if rate is not None else _fallback_usdt_rate(session)


async def get_usdt_rate_async(session) -> float:
    """获取 USDT 汇率的异步版本：网络请求丢线程池，不阻塞机器人事件循环。"""
    rate = await asyncio.to_thread(_fetch_usdt_rate_online)
    return rate if rate is not None else _fallback_usdt_rate(session)


def set_usdt_rate(session, rate: float) -> None:
    """设置固定 USDT 对人民币汇率（实时失败时用这个兜底）。"""
    set_config(session, "usdt_rate", str(rate))


def get_wash_prices(session) -> list[dict]:
    """读取洗数据阶梯定价。
    格式：[{"min_rows": 0, "price_per_row": 0.0018}, {"min_rows": 100000, "price_per_row": 0.0014}]
    """
    import json
    raw = get_config(session, "wash_prices", "")
    if not raw:
        return DEFAULT_WASH_PRICES
    try:
        prices = json.loads(raw)
        result = []
        for p in prices:
            if "min_rows" in p and "price_per_row" in p:
                result.append({"min_rows": int(p["min_rows"]), "price_per_row": float(p["price_per_row"])})
        return sorted(result, key=lambda x: x["min_rows"])
    except Exception:
        return DEFAULT_WASH_PRICES


def set_wash_prices(session, prices: list[dict]) -> None:
    """保存洗数据阶梯定价。"""
    import json
    set_config(session, "wash_prices", json.dumps(prices, ensure_ascii=False))


# ---------------- 各洗数据类型单价（元/万行） ----------------
# 规则：im（苹果）不在表里，继续走上面的阶梯价；
# 其它类型一律按「元/万行 × 行数/10000」计费。
DEFAULT_WASH_SVC_PRICES: dict[str, float] = {
    "ZFB": 50.0,     # 支付宝
    "男女": 35.0,    # 微信（男女）
    "DZ": 100.0,     # 地址
    "XM": 60.0,      # 姓名
    "SFZ": 120.0,    # 身份证
    "XN": 85.0,      # 姓名年龄
    "SN": 60.0,      # 年龄
    "手转Q": 30.0,   # 手洗 Q
    "Q转手": 30.0,   # Q 洗手
    "IMDB": 7.0,     # 苹果iM撞库（按提交数计费）
    "PC": 0.0,       # 空号检测（默认免费；pc_billing=1 时按此价收费）
}


def get_phone_check_price(session) -> float:
    """空号检测单价（元/万号）。

    2026-12-14 起默认免费：只有把配置 pc_billing 设成 1（后台/命令）
    才会按 wash_svc_prices 里的 PC 单价收费。
    """
    raw = (get_config(session, "pc_billing", "0") or "0").strip().lower()
    if raw not in ("1", "true", "on", "yes"):
        return 0.0
    return float(get_wash_svc_prices(session).get("PC", 0.0) or 0.0)


def get_wash_svc_prices(session) -> dict[str, float]:
    """读取各类型单价（元/万行）。存储格式：ZFB:50,男女:35"""
    prices = dict(DEFAULT_WASH_SVC_PRICES)
    raw = get_config(session, "wash_svc_prices", "")
    if not raw:
        return prices
    for item in raw.replace("，", ",").split(","):
        item = item.strip()
        if not item:
            continue
        sep = ":" if ":" in item else ("：" if "：" in item else "")
        if not sep:
            continue
        k, _, v = item.partition(sep)
        k, v = k.strip(), v.strip()
        try:
            prices[k] = float(v)
        except ValueError:
            continue
    return prices


def set_wash_svc_prices(session, prices: dict[str, float]) -> None:
    """保存各类型单价。"""
    text = ",".join(f"{k}:{float(v):g}" for k, v in prices.items())
    set_config(session, "wash_svc_prices", text)


def calc_wash_service_cost(session, code: str, row_count: int) -> float:
    """按「洗数据类型」计算费用。

    - im / 未知类型：走原有阶梯价（calc_wash_cost）
    - 其它类型：单价（元/万行）× 行数 / 10000
    """
    if not code or code == "im":
        return calc_wash_cost(session, row_count)
    if code == "PC":
        # 空号检测：默认免费（pc_billing=0 → 0 元），不走阶梯价兜底
        price = get_phone_check_price(session)
        if price <= 0:
            return 0.0
        return round(price * row_count / 10000.0, 4)
    per_wan = float(get_wash_svc_prices(session).get(code, 0.0) or 0.0)
    if per_wan <= 0:
        return calc_wash_cost(session, row_count)
    return round(per_wan * row_count / 10000.0, 4)


# ---------------- 洗数据价格下限 / 累计配额 ----------------

DEFAULT_WASH_PRICE_FLOOR = 0.0010  # 每行最低单价（元），设置的档位单价不得低于此值


def get_wash_price_floor(session) -> float:
    """读取洗数据价格下限（元/行）。"""
    raw = get_config(session, "wash_price_floor", "")
    if raw:
        try:
            return float(raw)
        except Exception:
            pass
    return DEFAULT_WASH_PRICE_FLOOR


def set_wash_price_floor(session, value: float) -> None:
    """设置洗数据价格下限（元/行）。"""
    set_config(session, "wash_price_floor", str(value))


def get_wash_quota(session) -> int:
    """读取累计可洗数据总量（行数），0 表示不限制。"""
    raw = get_config(session, "wash_quota", "")
    if raw:
        try:
            return int(raw)
        except Exception:
            pass
    return 0


def set_wash_quota(session, value: int) -> None:
    """设置累计可洗数据总量（行数），0 表示不限制。"""
    set_config(session, "wash_quota", str(value))


# 待扣费任务超过该时长未回传视为作废，不再占用累计洗数据配额
WASH_PENDING_TTL_SECONDS = 48 * 60 * 60
# 已结清任务记录（补发兜底用）的保留时长
WASH_DONE_TTL_SECONDS = 3 * 60 * 60
# wash_code 映射的过期清理时间：多个结果文件共用同一映射，不能随首个文件到达删除，
# 只按提交时间戳做保守的 30 天清理，防止旧记录无限增长
WASH_CODE_TTL_SECONDS = 30 * 24 * 60 * 60


def get_washed_breakdown(session) -> tuple[int, int]:
    """累计已洗数据：返回 (已完成已扣费行数, 处理中待扣费行数)。

    待扣费任务格式：wash_pending:{随机码} = user_id:line_count:cost[:提交时间戳]
    带时间戳且超过 WASH_PENDING_TTL_SECONDS 未回传的任务视为作废：不再计入
    待扣费，并顺手删除，避免记录无限增长、配额被永久占用。
    因为费用在提交时已预扣，作废时会把预扣费用退回用户余额并记退款流水。
    旧格式（3 段、无时间戳）保持兼容，仍正常计入。
    """
    pending = 0
    now = time.time()
    stale_rows = []
    # 待扣费任务：wash_pending:{随机码} = user_id:line_count:cost[:时间戳[:批量JSON]]
    # 行锁：防并发调用（后台统计与洗数据提交同时跑）对同一任务重复退款
    for row in session.scalars(
        select(AppConfig).where(AppConfig.key.like("wash_pending:%")).with_for_update()
    ):
        parts = (row.value or "").split(":", 4)
        if len(parts) < 3 or not parts[1].isdigit():
            stale_rows.append(row)
            continue
        # 已结清（done）的记录只为补发兜底保留，3 小时后清掉，
        # 免得 wash_pending 越堆越多、每次提交都要整表 FOR UPDATE
        if len(parts) >= 5:
            try:
                _fm = json.loads(parts[4])
            except Exception:
                _fm = None
            if isinstance(_fm, dict) and _fm.get("done"):
                if parts[3].isdigit() and now - int(parts[3]) > WASH_DONE_TTL_SECONDS:
                    stale_rows.append(row)
                    continue
        if len(parts) >= 4 and parts[3].isdigit():
            if now - int(parts[3]) > WASH_PENDING_TTL_SECONDS:
                # 先条件删除认领这条超时任务：并发调用（菜单 + 提交）里
                # 只有一个能删成功，避免同一任务被退两次款
                claimed = session.execute(
                    sa_delete(AppConfig).where(
                        AppConfig.key == row.key, AppConfig.value == row.value
                    )
                )
                if claimed.rowcount != 1:
                    continue
                # 任务超时未回传：不再自动退款，改成落一条待审批请求，
                # 由管理员在聊天里点「允许退款」才真退（2026-12-09.3 需求）。
                # 批量任务（第 5 段为 JSON：各文件行数与已结算金额）按剩余比例算金额。
                try:
                    uid = int(parts[0])
                    total_lines = int(parts[1])
                    cost = float(parts[2])
                    refund_amount = cost
                    refund_lines = total_lines
                    if len(parts) >= 5:
                        try:
                            fm = json.loads(parts[4])
                            rem_lines = int(sum(fm.get("files") or []))
                            charged = float(fm.get("charged", 0.0))
                            refund_amount = round(cost - charged, 4)
                            refund_lines = rem_lines
                        except Exception:
                            pass
                    if refund_amount > 0:
                        code = (row.key or "").split(":", 1)[-1]
                        session.add(
                            AppConfig(
                                key=f"wash_refund_req:{code}",
                                value=json.dumps(
                                    {
                                        "uid": uid,
                                        "lines": refund_lines,
                                        "amount": refund_amount,
                                        "code": code,
                                        "ts": int(now),
                                        "notified": 0,
                                    },
                                    ensure_ascii=False,
                                ),
                            )
                        )
                        print(
                            f"[wash] {code} 超时未回传，已登记待审批退款 "
                            f"¥{refund_amount}（用户 {uid}）"
                        )
                except Exception:
                    pass
                continue
        # 处理中行数：批量任务只算尚未回传的部分（已结算的不再占用配额）
        if len(parts) >= 5:
            try:
                fm = json.loads(parts[4])
                pending += int(sum(fm.get("files") or []))
                continue
            except Exception:
                pass
        pending += int(parts[1])
    # wash_code:{随机码} = user_id[:提交时间戳]：同一任务多个结果文件共用的映射，
    # 只按时间戳做过期清理；旧格式（无时间戳）保持原样不清除
    expired_codes = []
    for row in session.scalars(
        select(AppConfig).where(AppConfig.key.like("wash_code:%")).with_for_update()
    ):
        parts = (row.value or "").split(":")
        if len(parts) == 2 and parts[1].isdigit():
            if now - int(parts[1]) > WASH_CODE_TTL_SECONDS:
                stale_rows.append(row)
                expired_codes.append((row.key or "").split(":", 1)[-1])
    # 结果投递去重键跟着任务一起过期，避免 wash_sent:* 无限增长
    if expired_codes:
        for row in session.scalars(
            select(AppConfig).where(
                AppConfig.key.like("wash_sent:%")
                | AppConfig.key.like("im_prewash_sent:%")
                | AppConfig.key.like("wash_file:%")
            )
        ):
            key = row.key or ""
            # 两种格式都要认：旧 wash_sent:{码}（JSON 列表）、新 wash_sent:{码}:{摘要}
            code = key.split(":", 2)[1] if key.count(":") >= 1 else ""
            if code in expired_codes:
                stale_rows.append(row)
    # 撞库任务记录（imdb_code / imdb_meta）同样按时间清，别让它一直堆
    expired_imdb: list[str] = []
    for row in session.scalars(
        select(AppConfig).where(AppConfig.key.like("imdb_code:%"))
    ):
        parts = (row.value or "").split(":")
        if len(parts) == 2 and parts[1].isdigit():
            if now - int(parts[1]) > WASH_CODE_TTL_SECONDS:
                stale_rows.append(row)
                expired_imdb.append((row.key or "").split(":", 1)[-1])
    if expired_imdb:
        for row in session.scalars(
            select(AppConfig).where(AppConfig.key.like("imdb_meta:%"))
        ):
            code = (row.key or "").split(":", 1)[-1]
            if code in expired_imdb:
                stale_rows.append(row)
    for row in stale_rows:
        session.delete(row)
    # 无条件提交：超时退款可能没有任何 stale_rows（那些行已被条件删除），
    # 如果只在 stale_rows 非空时提交，退款与删除都会丢。
    session.commit()
    # 已完成行数 = 扣费 + 退款（退款行为负数行数/负数金额，自然冲减）。
    # 必须在清理提交之后再统计，确保本次新产生的退款流水计入结果。
    charged = session.scalar(
        select(func.coalesce(func.sum(WashOrder.row_count), 0)).where(
            WashOrder.type.in_(("deduct", "refund"))
        )
    ) or 0
    return int(charged), int(pending)


# 空号检测任务超过这么久还没回结果，就当它没了（上游丢单/客户取消了），
# 不再挡着用户提交下一批；顺手把这条脏记录删掉。
PHONE_CHECK_PENDING_MINUTES = 60


def pending_phone_checks(
    session, user_id: int, max_age_minutes: int | None = None
) -> list[str]:
    """这个用户「最近的」空号检测任务里还没回结果的（phone_check_code:{码} = uid:时间戳）。

    只挡**新鲜**的任务：上游忙的时候一批几分钟，这期间再提交会重复扣费；
    但超过 PHONE_CHECK_PENDING_MINUTES 还没动静的，说明这批基本废了，
    继续挡着只会让用户永远提交不了（旧版本还把映射永久留着，越积越多）。
    """
    import time as _time

    limit = PHONE_CHECK_PENDING_MINUTES if max_age_minutes is None else max_age_minutes
    cutoff = _time.time() - limit * 60
    prefix = "phone_check_code:"
    out: list[str] = []
    stale: list = []
    try:
        rows = session.query(AppConfig).filter(AppConfig.key.like(prefix + "%")).all()
    except Exception:
        return out

    for row in rows:
        raw = str(row.value or "").strip()
        parts = raw.split(":")
        if len(parts) == 1:
            # 老格式（只有 uid，没有时间）：无法判断，按过期处理并清掉
            if parts[0] == str(user_id):
                stale.append(row)
            continue
        if parts[0] != str(user_id):
            continue
        try:
            ts = float(parts[1])
        except ValueError:
            stale.append(row)
            continue
        done = len(parts) > 2 and parts[2] == "done"
        if done:
            # 已经回过结果：还剩几个文件要发，但不再挡人
            if _time.time() - ts > 2 * 3600:
                stale.append(row)
            continue
        if ts >= cutoff:
            out.append((row.key or "")[len(prefix):])
        else:
            stale.append(row)

    if stale:
        try:
            for row in stale:
                session.delete(row)
            session.commit()
            print(f"[phonecheck] 清理过期任务映射 {len(stale)} 条")
        except Exception as exc:
            session.rollback()
            print(f"[phonecheck] 清理过期映射失败：{exc}")
    return out



# ---------------- 超时退款审批（管理员点按钮才退） ----------------

REFUND_REQ_PREFIX = "wash_refund_req:"


def list_refund_requests(session) -> list[dict]:
    """还没审批的超时退款请求。"""
    out: list[dict] = []
    for row in session.scalars(
        select(AppConfig).where(AppConfig.key.like(REFUND_REQ_PREFIX + "%"))
    ):
        try:
            data = json.loads(row.value or "{}")
        except Exception:
            continue
        data["key"] = row.key
        out.append(data)
    return out


def approve_refund(code: str) -> dict:
    """管理员允许退款：真退钱 + 记流水 + 删请求。返回 {ok, amount, uid}。"""
    key = f"{REFUND_REQ_PREFIX}{code}"
    with SessionLocal() as session:
        row = session.get(AppConfig, key)
        if row is None:
            return {"ok": False, "reason": "请求不存在"}
        try:
            data = json.loads(row.value or "{}")
        except Exception:
            data = {}
        uid = int(data.get("uid") or 0)
        amount = float(data.get("amount") or 0)
        lines = int(data.get("lines") or 0)
        if not uid or amount <= 0:
            session.delete(row)
            session.commit()
            return {"ok": False, "reason": "请求数据损坏"}
        if _add_wash_balance_stmt(session, uid, amount) != 1:
            return {"ok": False, "reason": "用户不存在"}
        session.add(
            WashOrder(
                user_id=uid,
                filename=f"超时退款（{code}）",
                row_count=-lines,
                cost=-amount,
                type="refund",
            )
        )
        session.add(
            AppConfig(
                key=f"refund_notice:{int(time.time())}:{uid}:{code}",
                value=f"{uid}:{amount}:{lines}:{code}",
            )
        )
        session.delete(row)
        session.commit()
        return {"ok": True, "amount": amount, "uid": uid, "lines": lines}


def reject_refund(code: str) -> bool:
    """管理员拒绝退款：删掉请求（钱不退，任务作废）。"""
    key = f"{REFUND_REQ_PREFIX}{code}"
    with SessionLocal() as session:
        row = session.get(AppConfig, key)
        if row is None:
            return False
        session.delete(row)
        session.commit()
        return True


def mark_refund_notified(code: str) -> None:
    key = f"{REFUND_REQ_PREFIX}{code}"
    with SessionLocal() as session:
        row = session.get(AppConfig, key)
        if row is None:
            return
        try:
            data = json.loads(row.value or "{}")
        except Exception:
            data = {}
        data["notified"] = 1
        row.value = json.dumps(data, ensure_ascii=False)
        session.commit()

def get_washed_total(session) -> int:
    """累计已洗数据行数 = 已扣费行数 + 待扣费行数（已提交但未完成的任务）。"""
    charged, pending = get_washed_breakdown(session)
    return charged + pending


def calc_wash_cost(session, row_count: int) -> float:
    """计算洗数据费用（人民币元），单价不低于价格下限。"""
    prices = get_wash_prices(session)
    floor = get_wash_price_floor(session)
    price_per_row = prices[0]["price_per_row"]
    for p in prices:
        if row_count >= p["min_rows"]:
            price_per_row = p["price_per_row"]
    price_per_row = max(price_per_row, floor)
    return round(row_count * price_per_row, 4)


# ---------------- 隐藏掉落（概率掉落会员天数） ----------------

DEFAULT_DROP_NOTIFY_TEMPLATE = (
    "🎁 会员掉落通知\n\n"
    "用户：{username}（{user_id}）\n"
    "使用功能：{feature}\n"
    "掉落天数：+{days} 天\n"
    "当前到期：{expires}\n\n"
    "已自动到账。"
)


def get_drop_notify_template(session) -> str:
    """读取掉落通知模板，未设置则用默认。"""
    raw = get_config(session, "drop_notify_template", "")
    return raw if raw else DEFAULT_DROP_NOTIFY_TEMPLATE


def set_drop_notify_template(session, template: str) -> None:
    """保存掉落通知模板。"""
    set_config(session, "drop_notify_template", template)


def get_drop_notify_chat(session) -> str:
    """读取掉落通知群 ID（未绑定返回空串）。"""
    return get_config(session, "drop_notify_chat", "")


def set_drop_notify_chat(session, chat_id: str) -> None:
    """绑定掉落通知群。"""
    set_config(session, "drop_notify_chat", str(chat_id))


def get_drop_stats(session) -> dict:
    """掉落统计：总次数/总天数、洗数据次数/天数、今日次数/今日天数。"""
    now = utcnow()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    def _agg(where_extra=None):
        q = select(func.coalesce(func.count(DropRecord.id), 0), func.coalesce(func.sum(DropRecord.days), 0))
        if where_extra is not None:
            q = q.where(where_extra)
        row = session.execute(q).one()
        return int(row[0]), int(row[1])

    total_cnt, total_days = _agg()
    wash_cnt, wash_days = _agg(DropRecord.is_wash.is_(True))
    today_cnt, today_days = _agg(DropRecord.created_at >= today_start)
    other_cnt = total_cnt - wash_cnt
    other_days = total_days - wash_days
    return {
        "total_cnt": total_cnt,
        "total_days": total_days,
        "wash_cnt": wash_cnt,
        "wash_days": wash_days,
        "other_cnt": other_cnt,
        "other_days": other_days,
        "today_cnt": today_cnt,
        "today_days": today_days,
    }


def get_drop_records(session, limit: int = 30) -> list[DropRecord]:
    """最近掉落记录（新→旧）。"""
    return list(
        session.scalars(
            select(DropRecord).order_by(DropRecord.id.desc()).limit(limit)
        )
    )


# ---------------- 抽奖系统（普通抽奖 / 高级抽奖 / 兑换） ----------------

DEFAULT_LOTTERY_PRIZES = [
    {"type": "days", "value": 1, "prob": 10},
    {"type": "days", "value": 5, "prob": 5},
    {"type": "days", "value": 8, "prob": 3},
    {"type": "days", "value": 20, "prob": 1},
    {"type": "wash_balance", "value": 5, "prob": 3},
    {"type": "wash_balance", "value": 20, "prob": 1},
    {"type": "ticket", "value": 1, "prob": 5},
    {"type": "days", "value": 50, "prob": 0.5},
]

DEFAULT_LOTTERY_PREMIUM_PRIZES = [
    {"type": "days", "value": 5, "prob": 15},
    {"type": "days", "value": 10, "prob": 10},
    {"type": "days", "value": 15, "prob": 5},
    {"type": "days", "value": 20, "prob": 3},
    {"type": "wash_balance", "value": 20, "prob": 5},
    {"type": "wash_balance", "value": 50, "prob": 1},
    {"type": "days", "value": 90, "prob": 0.5},
    {"type": "days", "value": 180, "prob": 0.5},
]

DEFAULT_LOTTERY_REDEEM = [
    {"cost": 1, "type": "days", "value": 3},
    {"cost": 1, "type": "wash_balance", "value": 10},
    {"cost": 2, "type": "days", "value": 7},
    {"cost": 2, "type": "wash_balance", "value": 30},
]

DEFAULT_LOTTERY_NOTIFY_TEMPLATE = (
    "🎰 抽奖到账通知\n\n"
    "用户：{username}（{user_id}）\n"
    "来源：{source}\n"
    "奖品：{prize}\n\n"
    "已自动到账。"
)


def _load_prizes(raw: str, default: list[dict]) -> list[dict]:
    import json
    if not raw:
        return default
    try:
        data = json.loads(raw)
        out = []
        for p in data:
            if "type" in p and "value" in p and "prob" in p:
                out.append({"type": p["type"], "value": float(p["value"]), "prob": float(p["prob"])})
        return out
    except Exception:
        return default


def get_lottery_prizes(session) -> list[dict]:
    """普通抽奖奖品池。"""
    return _load_prizes(get_config(session, "lottery_prizes", ""), DEFAULT_LOTTERY_PRIZES)


def set_lottery_prizes(session, prizes: list[dict]) -> None:
    import json
    set_config(session, "lottery_prizes", json.dumps(prizes, ensure_ascii=False))


def get_lottery_premium_prizes(session) -> list[dict]:
    """高级抽奖奖品池。"""
    return _load_prizes(get_config(session, "lottery_premium_prizes", ""), DEFAULT_LOTTERY_PREMIUM_PRIZES)


def set_lottery_premium_prizes(session, prizes: list[dict]) -> None:
    import json
    set_config(session, "lottery_premium_prizes", json.dumps(prizes, ensure_ascii=False))


def get_lottery_redeem(session) -> list[dict]:
    """高级券兑换价目表。"""
    import json
    raw = get_config(session, "lottery_redeem", "")
    if not raw:
        return DEFAULT_LOTTERY_REDEEM
    try:
        data = json.loads(raw)
        out = []
        for p in data:
            if "cost" in p and "type" in p and "value" in p:
                out.append({"cost": int(p["cost"]), "type": p["type"], "value": float(p["value"])})
        return out
    except Exception:
        return DEFAULT_LOTTERY_REDEEM


def set_lottery_redeem(session, items: list[dict]) -> None:
    import json
    set_config(session, "lottery_redeem", json.dumps(items, ensure_ascii=False))


def get_lottery_notify_template(session) -> str:
    raw = get_config(session, "lottery_notify_template", "")
    return raw if raw else DEFAULT_LOTTERY_NOTIFY_TEMPLATE


def set_lottery_notify_template(session, template: str) -> None:
    """保存抽奖通知模板（占位符：{user_id} {username} {source} {prize}）。"""
    set_config(session, "lottery_notify_template", template)


def beijing_today_start() -> datetime:
    """北京时间的今天 00:00，换算成 naive UTC（与 utcnow() 同尺度比较）。"""
    bj = utcnow() + timedelta(hours=8)
    return bj.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=8)


def get_today_lottery_record(session, user_id: int):
    """用户今天（北京时间）是否已抽过普通抽奖，返回最近一条记录或 None。"""
    start = beijing_today_start()
    return session.scalar(
        select(LotteryRecord)
        .where(
            LotteryRecord.user_id == user_id,
            LotteryRecord.source == "ordinary",
            LotteryRecord.created_at >= start,
        )
        .order_by(LotteryRecord.id.desc())
        .limit(1)
    )


def get_lottery_records(session, limit: int = 30) -> list[LotteryRecord]:
    """最近抽奖/兑换记录（新→旧）。"""
    return list(session.scalars(select(LotteryRecord).order_by(LotteryRecord.id.desc()).limit(limit)))


def get_lottery_stats(session) -> dict:
    today_start = beijing_today_start()
    total = session.scalar(select(func.count()).select_from(LotteryRecord)) or 0
    today = session.scalar(
        select(func.count()).select_from(LotteryRecord).where(LotteryRecord.created_at >= today_start)
    ) or 0
    return {"total": int(total), "today": int(today)}


def add_lottery_tickets(session, user_id: int, n: int) -> None:
    """给用户加高级抽奖次数。"""
    user = session.get(User, user_id)
    if user:
        user.lottery_tickets = (user.lottery_tickets or 0) + n
        session.commit()


def spend_lottery_ticket(session, user_id: int) -> bool:
    """消耗一张高级抽奖券，返回是否成功。"""
    user = session.get(User, user_id)
    if not user or (user.lottery_tickets or 0) < 1:
        return False
    user.lottery_tickets -= 1
    session.commit()
    return True

# ---------------- 邀请返佣 ----------------

DEFAULT_REFERRAL_WASH_RATE = 4.0      # 洗数据充值返佣 4%
DEFAULT_REFERRAL_MEMBER_RATE = 10.0   # 开通会员返佣 10%


def get_referral_enabled(session) -> bool:
    return get_config(session, "referral_enabled", "1") != "0"


def get_referral_rates(session) -> tuple[float, float]:
    """返回 (洗数据充值返佣比例%, 开通会员返佣比例%)。"""
    try:
        wash_rate = float(get_config(session, "referral_wash_rate", "") or DEFAULT_REFERRAL_WASH_RATE)
    except ValueError:
        wash_rate = DEFAULT_REFERRAL_WASH_RATE
    try:
        member_rate = float(
            get_config(session, "referral_member_rate", "") or DEFAULT_REFERRAL_MEMBER_RATE
        )
    except ValueError:
        member_rate = DEFAULT_REFERRAL_MEMBER_RATE
    return max(0.0, min(wash_rate, 100.0)), max(0.0, min(member_rate, 100.0))


def ensure_invite_code(session, user: User) -> str:
    """给用户分配一个邀请码（幂等）。"""
    if user.invite_code:
        return user.invite_code
    import secrets as _secrets

    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(20):
        code = "".join(_secrets.choice(alphabet) for _ in range(7))
        exists = session.scalar(select(User).where(User.invite_code == code))
        if not exists:
            user.invite_code = code
            session.commit()
            return code
    user.invite_code = f"U{user.id}"
    session.commit()
    return user.invite_code


def get_user_by_invite_code(session, code: str) -> User | None:
    code = (code or "").strip().upper()
    if not code:
        return None
    return session.scalar(select(User).where(User.invite_code == code))


def bind_inviter(session, user: User, inviter: User) -> bool:
    """绑定邀请人：只能绑一次，且不能邀请自己。"""
    if not inviter or inviter.id == user.id:
        return False
    if user.inviter_id:
        return False
    user.inviter_id = inviter.id
    session.commit()
    return True


def get_referrer(session, uid: int) -> User | None:
    """我的邀请人（没绑定返回 None）。"""
    user = session.get(User, uid)
    if not user or not user.inviter_id:
        return None
    return session.get(User, user.inviter_id)


def get_invitees(session, uid: int, limit: int = 10) -> list[User]:
    """我邀请的人，最近注册的在前。"""
    return list(
        session.scalars(
            select(User)
            .where(User.inviter_id == uid)
            .order_by(User.registered_at.desc())
            .limit(limit)
        )
    )


def get_referral_stats(session, uid: int) -> dict:
    """邀请统计：人数、累计返佣、最近记录。"""
    count = session.scalar(
        select(func.count(User.id)).where(User.inviter_id == uid)
    ) or 0
    total = session.scalar(
        select(func.coalesce(func.sum(ReferralReward.reward), 0.0)).where(
            ReferralReward.inviter_id == uid
        )
    ) or 0.0
    recent = list(
        session.scalars(
            select(ReferralReward)
            .where(ReferralReward.inviter_id == uid)
            .order_by(ReferralReward.id.desc())
            .limit(5)
        )
    )
    return {"count": int(count), "total": float(total), "recent": recent}


def add_referral_reward(
    session, inviter_id: int, invitee_id: int, kind: str, base_amount: float, rate: float
) -> float:
    """给邀请人发返佣（进洗数据余额），返回实发金额。"""
    if inviter_id <= 0 or invitee_id <= 0 or inviter_id == invitee_id:
        return 0.0
    if rate <= 0 or base_amount <= 0:
        return 0.0
    reward = round(base_amount * rate / 100.0, 4)
    if reward <= 0:
        return 0.0
    inviter = session.get(User, inviter_id)
    if not inviter:
        return 0.0
    # 返佣进「用户余额」：可以提现，也可以自己转进洗数据余额
    _add_cash_balance_stmt(session, inviter_id, reward)
    session.add(
        CashTransaction(
            user_id=inviter_id,
            amount=reward,
            kind="referral",
            note=("洗数据充值返佣" if kind == "wash_recharge" else "开通会员返佣")
            + f" ¥{float(base_amount):.2f} × {rate:g}%",
        )
    )
    session.add(
        ReferralReward(
            inviter_id=inviter_id,
            invitee_id=invitee_id,
            kind=kind,
            base_amount=round(float(base_amount), 4),
            rate=float(rate),
            reward=reward,
        )
    )
    session.commit()
    return reward

# ---------------- 用户余额（可提现） ----------------

MIN_WITHDRAW = 1.0        # 提现最少金额（元）
MIN_TRANSFER = 1.0        # 转入洗数据最少金额（元）


def get_cash_balance(session, tg_id: int) -> float:
    user = session.get(User, tg_id)
    return float(user.cash_balance or 0.0) if user else 0.0


def _add_cash_balance_stmt(session, tg_id: int, amount: float) -> int:
    """只改余额不提交，返回受影响行数。"""
    from sqlalchemy import update

    result = session.execute(
        update(User)
        .where(User.id == tg_id)
        .values(cash_balance=func_coalesce(User.cash_balance) + amount)
    )
    return result.rowcount


def add_cash_balance(session, tg_id: int, amount: float, kind: str, note: str = "") -> bool:
    """给用户余额入账（返佣、充值等），并记流水。"""
    if amount == 0:
        return False
    affected = _add_cash_balance_stmt(session, tg_id, amount)
    if affected != 1:
        return False
    session.add(
        CashTransaction(user_id=tg_id, amount=round(float(amount), 4), kind=kind, note=note[:255])
    )
    session.commit()
    return True


def transfer_cash_to_wash(session, tg_id: int, amount: float) -> tuple[bool, str]:
    """用户余额 → 洗数据余额（单向）。返回 (是否成功, 说明)。"""
    from sqlalchemy import update

    amount = round(float(amount), 4)
    if amount <= 0:
        return False, "金额需大于 0"
    if amount < MIN_TRANSFER:
        return False, f"最少转 {MIN_TRANSFER:g} 元"
    # 条件更新：余额足够才扣，原子且不会扣成负数
    result = session.execute(
        update(User)
        .where(
            User.id == tg_id,
            func_coalesce(User.cash_balance) >= amount,
        )
        .values(
            cash_balance=func_coalesce(User.cash_balance) - amount,
            wash_balance=func_coalesce(User.wash_balance) + amount,
        )
    )
    if result.rowcount != 1:
        session.rollback()
        return False, "用户余额不足"
    session.add(
        CashTransaction(
            user_id=tg_id, amount=-amount, kind="transfer_out", note="转入洗数据余额"
        )
    )
    session.commit()
    return True, f"已转入洗数据余额 ¥{amount:.4f} 元"


def create_withdraw_request(session, tg_id: int, amount: float) -> tuple[bool, str, int]:
    """创建提现申请：先从余额里冻结（扣掉），管理员拒绝时再退回。"""
    from sqlalchemy import update

    amount = round(float(amount), 4)
    if amount <= 0:
        return False, "金额需大于 0", 0
    if amount < MIN_WITHDRAW:
        return False, f"最少提现 {MIN_WITHDRAW:g} 元", 0
    existing = session.scalar(
        select(func.count(WithdrawRequest.id)).where(
            WithdrawRequest.user_id == tg_id, WithdrawRequest.status == "pending"
        )
    )
    if existing:
        return False, "你还有一笔提现申请在处理中，请等管理员处理后再提交", 0
    result = session.execute(
        update(User)
        .where(User.id == tg_id, func_coalesce(User.cash_balance) >= amount)
        .values(cash_balance=func_coalesce(User.cash_balance) - amount)
    )
    if result.rowcount != 1:
        session.rollback()
        return False, "用户余额不足", 0
    req = WithdrawRequest(user_id=tg_id, amount=amount, status="pending")
    session.add(req)
    session.add(
        CashTransaction(user_id=tg_id, amount=-amount, kind="withdraw", note="提现申请（冻结）")
    )
    session.commit()
    return True, "提现申请已提交，请联系管理员处理", int(req.id)


def list_withdraw_requests(session, status: str = "pending", limit: int = 20) -> list:
    return list(
        session.scalars(
            select(WithdrawRequest)
            .where(WithdrawRequest.status == status)
            .order_by(WithdrawRequest.id.asc())
            .limit(limit)
        )
    )


def finish_withdraw(
    session, request_id: int, approve: bool, admin_id: int, note: str = ""
) -> tuple[bool, str, int, float]:
    """处理提现：通过=已打款；拒绝=退回余额。返回 (ok, 说明, 用户ID, 金额)。"""
    req = session.get(WithdrawRequest, request_id)
    if req is None:
        return False, "申请不存在", 0, 0.0
    if req.status != "pending":
        return False, "该申请已处理过", req.user_id, float(req.amount)
    if approve:
        req.status = "done"
        req.note = (note or "")[:255]
    else:
        req.status = "rejected"
        req.note = (note or "")[:255]
        _add_cash_balance_stmt(session, req.user_id, float(req.amount))
        session.add(
            CashTransaction(
                user_id=req.user_id,
                amount=round(float(req.amount), 4),
                kind="withdraw_refund",
                note=f"提现被拒绝退回（#{request_id}）",
            )
        )
    req.handled_at = utcnow()
    req.handled_by = admin_id
    session.commit()
    return True, ("已标记打款" if approve else "已拒绝并退回余额"), req.user_id, float(req.amount)


def get_cash_transactions(session, tg_id: int, limit: int = 10) -> list:
    return list(
        session.scalars(
            select(CashTransaction)
            .where(CashTransaction.user_id == tg_id)
            .order_by(CashTransaction.id.desc())
            .limit(limit)
        )
    )

REFERRAL_DEFAULTS_REV = "2"   # 改一次默认值就 +1，只迁移一次，之后手动改的不再被覆盖


def migrate_referral_defaults(session) -> list[str]:
    """按版本一次性把返佣默认值写进库（当前版：洗数据 4% / 会员 10%）。

    用版本标记保证只覆盖一次：以后管理员在后台改的比例不会被重启冲掉。
    """
    current_rev = get_config(session, "referral_defaults_rev", "")
    if current_rev == REFERRAL_DEFAULTS_REV:
        return []

    changed: list[str] = []
    for key, new_value in (
        ("referral_wash_rate", f"{DEFAULT_REFERRAL_WASH_RATE:g}"),
        ("referral_member_rate", f"{DEFAULT_REFERRAL_MEMBER_RATE:g}"),
    ):
        old_value = (get_config(session, key, "") or "").strip()
        if old_value != new_value:
            set_config(session, key, new_value)
            changed.append(f"{key}: {old_value or '空'} → {new_value}")
    set_config(session, "referral_defaults_rev", REFERRAL_DEFAULTS_REV)
    return changed
