"""调整通知里带备注：扣费 10 元也要把备注一起发给用户。

走网页后台的 /api/members/adjust，用假 bot 抓实际发出的文本。
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "notify.db"
)

import webapp  # noqa: E402
from database import SessionLocal, User, init_db  # noqa: E402


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))


class TestAdjustNotice(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            s.query(User).delete()
            s.commit()
            s.add(User(id=555001, username="c", wash_balance=100.0, cash_balance=0.0))
            s.commit()
        self.bot = FakeBot()
        webapp._bot = self.bot

    def _adjust(self, payload: dict):
        async def flow():
            req = type(
                "Req",
                (),
                {
                    "json": staticmethod(lambda: _async_val(payload)),
                    "headers": {},
                    "cookies": {},
                },
            )()
            # 绕过登录校验：直接替换 _auth
            orig = webapp._auth
            webapp._auth = lambda _r: "tester"
            try:
                resp = await webapp.members_adjust_api(req)
                return json.loads(resp.text)
            finally:
                webapp._auth = orig

        return asyncio.run(flow())

    def test_deduct_notice_contains_note(self):
        out = self._adjust(
            {"user_id": 555001, "balance_delta": -10, "note": "补扣上次多给的额度"}
        )
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(len(self.bot.sent), 1, self.bot.sent)
        text = self.bot.sent[0][1]
        self.assertIn("账户调整通知", text)
        self.assertIn("−<b>¥10.0000</b>", text)
        self.assertIn("📝 备注：补扣上次多给的额度", text)
        self.assertIn("洗数据余额：¥90.0000", text)

    def test_add_notice_contains_note(self):
        self._adjust({"user_id": 555001, "balance_delta": 20, "note": "活动返现"})
        text = self.bot.sent[0][1]
        self.assertIn("到账通知", text)
        self.assertIn("📝 备注：活动返现", text)

    def test_no_note_no_note_line(self):
        self._adjust({"user_id": 555001, "balance_delta": -5})
        text = self.bot.sent[0][1]
        self.assertNotIn("📝 备注", text)

    def test_uses_existing_note_when_not_provided(self):
        self._adjust({"user_id": 555001, "note": "老客户"})
        self.bot.sent.clear()
        self._adjust({"user_id": 555001, "balance_delta": -3})
        text = self.bot.sent[0][1]
        self.assertIn("📝 备注：老客户", text, "没传备注时用库里已有的备注")


async def _async_val(v):
    return v


if __name__ == "__main__":
    unittest.main(verbosity=2)
