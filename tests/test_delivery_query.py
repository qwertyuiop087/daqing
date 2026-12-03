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
        self.assertIn("服务端记录：<b>2</b>", text)
        self.assertIn("Ab12Cd3_2.4-苹果-10489.txt", text)
        self.assertIn("2.4_安卓_13614.txt", text)
        self.assertIn("✅ 服务端记录", text)
        self.assertIn("123456", text)

    def test_shows_pending_when_nothing_delivered(self):
        self._meta("Zz99Yy8")
        text = w._delivery_report_text("Zz99Yy8")
        self.assertIn("服务端记录：<b>0</b>", text)
        self.assertIn("服务端没有收到任何结果", text)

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


class TestTelegramProbe(unittest.TestCase):
    """实查部分：拿 message_id 去 Telegram 试一下消息还在不在。"""

    class _Bot:
        def __init__(self, mode):
            self.mode = mode

        async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
            from aiogram.exceptions import TelegramBadRequest

            if self.mode == "ok":
                return True
            if self.mode == "not_modified":
                raise TelegramBadRequest(method=None, message="Bad Request: message is not modified")
            if self.mode == "gone":
                raise TelegramBadRequest(
                    method=None, message="Bad Request: message to edit not found"
                )
            if self.mode == "blocked":
                raise TelegramBadRequest(
                    method=None, message="Forbidden: bot was blocked by the user"
                )
            raise RuntimeError("boom")

    def test_probe_alive(self):
        import asyncio

        out = asyncio.run(w._probe_message(self._Bot("ok"), 1, 2))
        self.assertIn("还在", out)

    def test_probe_not_modified_counts_as_alive(self):
        import asyncio

        out = asyncio.run(w._probe_message(self._Bot("not_modified"), 1, 2))
        self.assertIn("还在", out)

    def test_probe_message_deleted(self):
        import asyncio

        out = asyncio.run(w._probe_message(self._Bot("gone"), 1, 2))
        self.assertIn("找不到这条消息", out)

    def test_probe_blocked(self):
        import asyncio

        out = asyncio.run(w._probe_message(self._Bot("blocked"), 1, 2))
        self.assertIn("拉黑", out)

    def test_probe_other_error(self):
        import asyncio

        out = asyncio.run(w._probe_message(self._Bot("boom"), 1, 2))
        self.assertIn("实查失败", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
