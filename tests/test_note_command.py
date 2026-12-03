"""`/备注` 命令回归：查看、设置、清空（走的是后台那个 note 字段）。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
_DB = os.path.join(tempfile.mkdtemp(), "cmd.db")
os.environ["DATABASE_URL"] = "sqlite:///" + _DB

import handlers.membership as m  # noqa: E402
from database import SessionLocal, User, init_db  # noqa: E402

UID = 8253614014


class _Msg:
    def __init__(self, text, user_id=1):
        self.text = text
        self.answers = []
        self.from_user = type("U", (), {"id": user_id})()

    async def answer(self, text, **kw):
        self.answers.append(text)


class TestNoteCommand(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            s.query(User).delete()
            s.commit()
            s.add(User(id=UID, username="chaopiaol588", first_name="斯文人", wash_balance=10.0))
            s.commit()
        # 让 is_admin 永远通过
        self._orig_admin = m.is_admin
        m.is_admin = lambda _uid: True

    def tearDown(self):
        m.is_admin = self._orig_admin

    def _run(self, text):
        import asyncio

        msg = _Msg(text)
        asyncio.run(m.admin_note_cmd(msg))
        return msg.answers[-1] if msg.answers else ""

    def _note(self):
        with SessionLocal() as s:
            return s.get(User, UID).note or ""

    def test_usage_without_args(self):
        out = self._run("/备注")
        self.assertIn("用户备注", out)

    def test_view_empty(self):
        out = self._run(f"/备注 {UID}")
        self.assertIn("还没写", out)

    def test_set_note(self):
        out = self._run(f"/备注 {UID} 老客户/渠道A")
        self.assertIn("备注已保存", out)
        self.assertEqual(self._note(), "老客户/渠道A")

    def test_view_after_set(self):
        self._run(f"/备注 {UID} 老客户")
        out = self._run(f"/备注 {UID}")
        self.assertIn("老客户", out)

    def test_clear_with_dash(self):
        self._run(f"/备注 {UID} 要删掉")
        out = self._run(f"/备注 {UID} -")
        self.assertIn("已清空", out)
        self.assertEqual(self._note(), "")

    def test_unknown_user(self):
        out = self._run("/备注 999999999 测试")
        self.assertIn("找不到用户", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
