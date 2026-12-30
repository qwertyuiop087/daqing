"""数据库：用户 / 卡密 / 会员时长。

- 配置了 DATABASE_URL（Railway Postgres 等）则使用该库；
- 未配置则回退到本地 SQLite 文件 bot_data.db（适合本地调试）。
"""
import asyncio
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import BigInteger, DateTime, Integer, String, create_engine, func, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from config import settings
from services.phone_key import PhoneKey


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
    # SQLite 不允许连接跨线程使用：文件处理等操作可能在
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
    days: Mapped[int] = mapped_column(Integer)  # 旧版会员订单天数，图片次数订单为 0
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
    """旧版号码画像表。"""

    __tablename__ = "phone_profiles"

    phone: Mapped[str] = mapped_column(PhoneKey(), primary_key=True)
    kind: Mapped[str] = mapped_column(String(8), index=True)  # 苹果 / 安卓
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


# 历史表结构用于读取已有数据库和恢复旧备份。
class DropRecord(Base):
    """旧版随机会员时长记录。"""

    __tablename__ = "drop_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)  # 用户ID
    username: Mapped[str] = mapped_column(String(255), default="")  # 用户名
    feature: Mapped[str] = mapped_column(String(64))  # 功能名（如 文件切割）
    days: Mapped[int] = mapped_column(Integer)  # 掉落天数
    is_wash: Mapped[bool] = mapped_column(default=False)  # 是否洗数据掉落
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class LotteryRecord(Base):
    """旧版抽奖和奖品兑换记录。"""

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
    if card.used_by is not None:
        return False, "❌ 该卡密已被使用，无法重复兑换。"

    card.used_by = tg_id
    card.used_at = utcnow()

    user = session.get(User, tg_id)
    now = utcnow()
    base = user.membership_expires_at if user.membership_expires_at and user.membership_expires_at > now else now
    user.membership_expires_at = base + timedelta(days=card.days)
    session.commit()
    return (
        True,
        f"✅ 兑换成功！会员有效期增加 {card.days} 天，"
        f"当前到期时间：{beijing_str(user.membership_expires_at)}（北京时间）。",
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


def add_user_days(session, user: User, days: int, *, commit: bool = True) -> str:
    """给用户添加会员天数（在原到期时间基础上累加，已过期则从现在起算）。

    行锁避免同时添加会员时长时覆盖已有变更。
    """
    locked = session.get(User, user.id, with_for_update=True) or user
    now = utcnow()
    base = (
        locked.membership_expires_at
        if locked.membership_expires_at and locked.membership_expires_at > now
        else now
    )
    locked.membership_expires_at = base + timedelta(days=days)
    expires_text = beijing_str(locked.membership_expires_at)
    if commit:
        session.commit()
    return (
        f"✅ 已为 <b>{locked.id}</b> 添加 {days} 天会员。\n"
        f"当前到期时间：{expires_text}（北京时间）。"
    )


def deduct_user_days(session, user: User, days: int, *, commit: bool = True) -> str:
    """扣除用户会员天数。扣到 0 或以下则会员失效。"""
    if not user.membership_expires_at:
        return f"ℹ️ 用户 <b>{user.id}</b> 当前没有会员时长，无需扣除。"
    new_exp = user.membership_expires_at - timedelta(days=days)
    if new_exp <= utcnow():
        user.membership_expires_at = None
        if commit:
            session.commit()
        return f"✅ 已为用户 <b>{user.id}</b> 扣除 {days} 天，该用户会员已到期失效。"
    user.membership_expires_at = new_exp
    if commit:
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
    "本机器人采用 <b>会员制</b>，请在「会员中心」兑换卡密后使用全部功能。"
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

MIN_WITHDRAW = 1.0        # 提现最少金额（元）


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
