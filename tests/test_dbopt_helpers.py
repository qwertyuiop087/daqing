"""号码库体积优化（/库优化）的辅助函数回归。

重点验证：非 Postgres 部署不会误跑 DROP INDEX / VACUUM FULL。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "d.db")
)

import main as m  # noqa: E402
from database import init_db  # noqa: E402


class TestDbOpt(unittest.TestCase):
    def setUp(self):
        init_db()

    def test_mb_formatting(self):
        self.assertEqual(m._mb(500 * 1024 * 1024), "500 MB")
        self.assertTrue(m._mb(int(4.2 * 1024**3)).endswith("GB"))

    def test_pg_sizes_empty_on_sqlite(self):
        self.assertEqual(m._pg_sizes(), [])

    def test_drop_indexes_is_noop_on_sqlite(self):
        self.assertFalse(m._drop_redundant_indexes())

    def test_vacuum_is_refused_on_sqlite(self):
        ok, err = m._vacuum_phone_profiles()
        self.assertFalse(ok)
        self.assertIn("Postgres", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
