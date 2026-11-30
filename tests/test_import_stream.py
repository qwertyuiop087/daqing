"""流式导入回归：大文件不能整份读进内存，结果要和原来一致。

运行：python tests/test_import_stream.py
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

_TMP = tempfile.mkdtemp(prefix="imp_db_")
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_TMP, 't.db')}"
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")

import handlers.wash as w  # noqa: E402
from database import PhoneProfile, SessionLocal, init_db  # noqa: E402
from sqlalchemy import func, select  # noqa: E402


class TestImportStream(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            s.query(PhoneProfile).delete()
            s.commit()
        w._invalidate_profile_total()

    def _write(self, text: str, enc: str = "utf-8") -> str:
        path = os.path.join(_TMP, f"lib_{abs(hash(text))}.txt")
        with open(path, "wb") as fh:
            fh.write(text.encode(enc))
        return path

    def _db_rows(self) -> int:
        with SessionLocal() as s:
            return int(s.scalar(select(func.count()).select_from(PhoneProfile)) or 0)

    def test_stream_matches_old_parser(self):
        lines = [f"1380000{i:04d}" for i in range(500)]
        lines += ["", "  ", "not-a-phone", "110101199003071234"]
        text = "\n".join(lines)
        path = self._write(text)

        stat = w._import_stream_into_db(path)
        pairs, bad = w._parse_phone_library(text)

        self.assertEqual(stat["rows"], len(pairs))
        self.assertEqual(stat["bad"], bad)
        self.assertEqual(stat["added"], self._db_rows())
        # 500 个正常号 + 18 位身份证归一化出来的 19900307123
        self.assertEqual(self._db_rows(), 501)

    def test_gbk_file(self):
        text = "\n".join([f"1390000{i:04d},张三" for i in range(100)])
        path = self._write(text, "gbk")
        stat = w._import_stream_into_db(path)
        self.assertEqual(stat["rows"], 100)
        self.assertEqual(self._db_rows(), 100)

    def test_crlf_and_bom(self):
        text = "\ufeff13800138000\r\n13900139000\r\n"
        path = self._write(text)
        stat = w._import_stream_into_db(path)
        self.assertEqual(stat["rows"], 2, "BOM 和 CRLF 都要处理掉")
        self.assertEqual(self._db_rows(), 2)

    def test_big_file_uses_batches(self):
        """20 万行要分多个 2 万行批次写库，行数不能丢。"""
        path = os.path.join(_TMP, "big.txt")
        with open(path, "w", encoding="utf-8") as fh:
            for i in range(200000):
                fh.write(f"1{i:010d}\n")
        stat = w._import_stream_into_db(path)
        self.assertEqual(stat["rows"], 200000)
        self.assertEqual(stat["added"], 200000)
        self.assertEqual(self._db_rows(), 200000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
