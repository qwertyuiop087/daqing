"""「/交付 <任务码>」查询的回归：要能说清某个任务发没发出去。"""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "dl.db")
)

import handlers.wash as w  # noqa: E402
from database import AppConfig, SessionLocal, init_db, set_config  # noqa: E402


class TestDeliveryQuery(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            s.query(AppConfig).delete()
            s.commit()

    def _meta(self, code: str, cost: float = 43.3854):
        with SessionLocal() as s:
            set_config(s, f"wash_code:{code}", "123456:1796000000")
            set_config(
                s,
                f"wash_meta:{code}",
                json.dumps(
                    {
                        "files": 1,
                        "lines": 24103,
                        "phones": 24103,
                        "cost": cost,
                        "service": "苹果 iMessage",
                        "ts": 1796000000,
                    },
                    ensure_ascii=False,
                ),
            )

    def test_shows_delivered_files(self):
        self._meta("Ab12Cd3")
        w._remember_delivery("Ab12Cd3", "Ab12Cd3_2.4-苹果-10489.txt|uniq1")
        w._remember_delivery("Ab12Cd3", "2.4_安卓_13614.txt|uniq2")
        text = w._delivery_report_text("Ab12Cd3")
        self.assertIn("已投递结果文件：<b>2</b>", text)
        self.assertIn("Ab12Cd3_2.4-苹果-10489.txt", text)
        self.assertIn("2.4_安卓_13614.txt", text)
        self.assertIn("✅ 已送达", text)
        self.assertIn("123456", text)

    def test_shows_pending_when_nothing_delivered(self):
        self._meta("Zz99Yy8")
        text = w._delivery_report_text("Zz99Yy8")
        self.assertIn("已投递结果文件：<b>0</b>", text)
        self.assertIn("还没收到任何结果", text)

    def test_unknown_code(self):
        text = w._delivery_report_text("Nope123")
        self.assertIn("查不到这个任务", text)

    def test_recent_tasks_listed(self):
        self._meta("Ab12Cd3")
        text = w._recent_tasks_text()
        self.assertIn("Ab12Cd3", text)

    def test_delivery_writes_readable_log(self):
        w._remember_delivery("Log1234", "某名单_苹果_5.txt|uniq")
        with SessionLocal() as s:
            all_rows = (
                s.query(AppConfig)
                .filter(AppConfig.key.like("wash_file:Log1234:%"))
                .all()
            )
        self.assertEqual(len(all_rows), 1, "每个结果文件要有一条可读日志")
        data = json.loads(all_rows[0].value)
        self.assertEqual(data["key"].split("|")[0], "某名单_苹果_5.txt")
        self.assertIn("ts", data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
