"""日报「会员总数」口径回归：只算有效期内的，过期的单独统计。

背景：老板发现日报里的会员总数是错的 —— 原来用 `membership_expires_at IS NOT NULL`，
把早就过期的人也算了进去，数字只涨不落。
"""
import os
import sys
import tempfile
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "rep.db")
)

from database import SessionLocal, User, init_db, utcnow  # noqa: E402
from utils import reminders  # noqa: E402


class TestMembershipCount(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            s.query(User).delete()
            s.commit()
        now = utcnow()
        with SessionLocal() as s:
            s.add_all(
                [
                    # 2 个有效会员
                    User(id=1, username="a", membership_expires_at=now + timedelta(days=10)),
                    User(id=2, username="b", membership_expires_at=now + timedelta(days=1)),
                    # 1 个已过期
                    User(id=3, username="c", membership_expires_at=now - timedelta(days=30)),
                    # 1 个从没开过会员
                    User(id=4, username="d", membership_expires_at=None),
                ]
            )
            s.commit()

    def test_report_counts_only_active_members(self):
        text = reminders.collect_daily_report()
        self.assertIn("有效会员：2 人", text)
        self.assertIn("1 人已到期", text)
        # 老口径（把过期也算上）应该是 3，绝不能出现
        self.assertNotIn("会员总数：3", text)

    def test_report_still_lists_other_sections(self):
        text = reminders.collect_daily_report()
        for needle in ("对账日报", "收入（当日）", "消耗（当日）", "对账（全期累计）"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
