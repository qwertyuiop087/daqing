"""北京时间换算回归：会员到期时间必须和真实的北京时间对得上。

背景：用户反馈「开通会员后显示的北京时间对不上」。
三种典型原因都要能被这套用例覆盖：
  1. 换算公式对（naive UTC + 8）；
  2. 驱动返回带时区的 datetime 时不能重复加 8 小时；
  3. 库里被旧数据写成了北京时间时，`time_verdict` 要能判定出来，且 `shift_user_times` 能修回去。

运行：python tests/test_time_shift.py
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

_TMP = tempfile.mkdtemp(prefix="tz_db_")
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_TMP, 't.db')}"
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")

from sqlalchemy import select  # noqa: E402

from database import (  # noqa: E402
    SessionLocal,
    User,
    WashOrder,
    add_user_days,
    beijing_str,
    get_or_create_user,
    init_db,
    shift_all_times,
    time_verdict,
    to_beijing,
    utcnow,
)

BJT = timezone(timedelta(hours=8))


class TestBeijingTime(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            for row in s.query(User).all():
                s.delete(row)
            s.commit()

    def test_naive_utc_plus_8(self):
        now = utcnow()
        got = beijing_str(now)
        want = (now + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")
        self.assertEqual(got, want)
        # 跟真实北京时间比，误差不超过 2 分钟（含取整）
        real = datetime.now(BJT).strftime("%Y-%m-%d %H:%M")
        self.assertEqual(got[:15], real[:15])

    def test_aware_datetime_is_not_double_shifted(self):
        """带时区的值（timestamptz 列）要按时区换算，不能再硬加 8 小时。"""
        aware_utc = datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(to_beijing(aware_utc), datetime(2026, 11, 29, 8, 0))
        # 已经是北京时区的带值，换算后仍然 08:00，不会变成 16:00
        aware_bj = datetime(2026, 11, 29, 8, 0, tzinfo=BJT)
        self.assertEqual(to_beijing(aware_bj), datetime(2026, 11, 29, 8, 0))

    def test_add_days_lands_on_same_beijing_clock_time(self):
        with SessionLocal() as s:
            u = get_or_create_user(s, 900001, "t", "T")
            add_user_days(s, u, 30)
            exp = u.membership_expires_at
        diff = (to_beijing(exp) - (utcnow() + timedelta(hours=8))).total_seconds()
        self.assertLess(abs(diff - 30 * 86400), 120, "到期时间应该正好是 30 天后的同一时刻")

    def test_verdict_detects_each_case(self):
        self.assertEqual(time_verdict(0.0), "ok")
        self.assertEqual(time_verdict(0.05), "ok")
        self.assertEqual(time_verdict(8.0), "stored_beijing")
        self.assertEqual(time_verdict(7.9), "stored_beijing")
        self.assertEqual(time_verdict(-8.0), "stored_utc_minus8")
        self.assertEqual(time_verdict(3.2), "unknown")

    def test_shift_repairs_beijing_stored_rows(self):
        with SessionLocal() as s:
            get_or_create_user(s, 900002, "t", "T")
            s.add(
                WashOrder(
                    user_id=900002, filename="a.txt", row_count=5, type="deduct", cost=1.0
                )
            )
            s.commit()
        with SessionLocal() as s:
            before_order = s.scalar(
                select(WashOrder).where(WashOrder.user_id == 900002)
            ).created_at
        with SessionLocal() as s:
            stat = shift_all_times(s, hours=8)  # 模拟旧版本写成了北京时间
        self.assertGreater(stat["__rows__"], 0)
        with SessionLocal() as s:
            u = s.get(User, 900002)
            off = (u.registered_at - utcnow()).total_seconds() / 3600
            after_order = s.scalar(
                select(WashOrder).where(WashOrder.user_id == 900002)
            ).created_at
            # 订单表的时间列也要跟着挪，不能只修 users
            self.assertGreater((after_order - before_order).total_seconds(), 7 * 3600)
        self.assertEqual(time_verdict(off), "stored_beijing")

        with SessionLocal() as s:
            shift_all_times(s, hours=-8)  # 修正回 UTC
        with SessionLocal() as s:
            u = s.get(User, 900002)
            off = (u.registered_at - utcnow()).total_seconds() / 3600
            back_order = s.scalar(
                select(WashOrder).where(WashOrder.user_id == 900002)
            ).created_at
        self.assertEqual(time_verdict(off), "ok")
        self.assertLess(abs((back_order - before_order).total_seconds()), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
