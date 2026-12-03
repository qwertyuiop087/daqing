"""管理员备注（note）回归：能写、能改、能清空、能搜到、到处能显示。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "nt.db")
)

from sqlalchemy import inspect  # noqa: E402

import database  # noqa: E402
from database import SessionLocal, User, engine, init_db  # noqa: E402
from utils import config_api  # noqa: E402


class TestUserNote(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            s.query(User).delete()
            s.commit()
            s.add(User(id=700001, username="a", first_name="阿A"))
            s.add(User(id=700002, username="b", first_name="阿B"))
            s.commit()

    def test_column_exists(self):
        cols = [c["name"] for c in inspect(engine).get_columns("users")]
        self.assertIn("note", cols, "users 表要有 note 字段（老库靠 _auto_migrate 补）")

    def test_set_and_read_note(self):
        with SessionLocal() as s:
            res = config_api.adjust_member(s, 700001, note="老客户 / 渠道A")
        self.assertEqual(res["note"], "老客户 / 渠道A")
        self.assertTrue(any("备注" in c for c in res["changed"]))
        with SessionLocal() as s:
            self.assertEqual(s.get(User, 700001).note, "老客户 / 渠道A")

    def test_note_only_change_is_allowed(self):
        """只改备注、不动任何数值，也要成功。"""
        with SessionLocal() as s:
            res = config_api.adjust_member(s, 700002, note="只备注")
        self.assertEqual(res["note"], "只备注")
        self.assertEqual(res["changed"], ["备注：只备注"])

    def test_none_keeps_note(self):
        with SessionLocal() as s:
            config_api.adjust_member(s, 700001, note="保留我")
        with SessionLocal() as s:
            res = config_api.adjust_member(s, 700001, days_delta=1, note=None)
        self.assertEqual(res["note"], "保留我", "不传 note 不能把备注清掉")

    def test_empty_string_clears_note(self):
        with SessionLocal() as s:
            config_api.adjust_member(s, 700001, note="要删掉")
        with SessionLocal() as s:
            res = config_api.adjust_member(s, 700001, note="")
        self.assertEqual(res["note"], "")

    def test_note_is_truncated(self):
        with SessionLocal() as s:
            res = config_api.adjust_member(s, 700001, note="长" * 400)
        self.assertEqual(len(res["note"]), 255)

    def test_searchable_by_note(self):
        with SessionLocal() as s:
            config_api.adjust_member(s, 700001, note="渠道X专属")
            rows = config_api.search_members(s, "渠道X")
        self.assertEqual([r["id"] for r in rows], [700001])
        self.assertEqual(rows[0]["note"], "渠道X专属")


if __name__ == "__main__":
    unittest.main(verbosity=2)
