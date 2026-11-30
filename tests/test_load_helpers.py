"""负载自检的辅助函数回归（/负载 用到的几个纯函数）。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault("DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "l.db"))

import main as m  # noqa: E402
from database import init_db  # noqa: E402


class TestLoadHelpers(unittest.TestCase):
    def setUp(self):
        init_db()

    def test_rss_is_positive(self):
        self.assertGreater(m._rss_mb(), 1.0)

    def test_dir_mb_counts_files(self):
        d = tempfile.mkdtemp(prefix="loadtest_")
        for i in range(3):
            with open(os.path.join(d, f"f{i}.txt"), "wb") as fh:
                fh.write(b"x" * 1024)
        count, mb = m._dir_mb(d)
        self.assertEqual(count, 3)
        self.assertAlmostEqual(mb, 3 / 1024, places=3)

    def test_db_size_reports_sqlite(self):
        self.assertIn("MB", m._db_size_mb())

    def test_table_rows_hint_handles_non_postgres(self):
        self.assertIn("跳过", m._table_rows_hint())


if __name__ == "__main__":
    unittest.main(verbosity=2)
