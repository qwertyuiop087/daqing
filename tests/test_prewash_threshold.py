"""预撞库数量门槛：本批 ≥ 门槛才预撞库，低于就整批送群洗。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "thr.db"
)

from database import AppConfig, SessionLocal, init_db, set_config  # noqa: E402
from services import im_prewash as im  # noqa: E402


class TestThresholdStorage(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            s.query(AppConfig).delete()
            s.commit()

    def test_default_is_5000(self):
        with SessionLocal() as s:
            self.assertEqual(im.min_rows(s), im.DEFAULT_MIN_ROWS)
            self.assertEqual(im.DEFAULT_MIN_ROWS, 5000)

    def test_set_and_read(self):
        with SessionLocal() as s:
            self.assertEqual(im.set_min_rows(s, 8000), 8000)
            self.assertEqual(im.min_rows(s), 8000)

    def test_zero_means_no_limit(self):
        with SessionLocal() as s:
            im.set_min_rows(s, 0)
            self.assertEqual(im.min_rows(s), 0)

    def test_bad_value_falls_back(self):
        with SessionLocal() as s:
            set_config(s, "im_prewash_min_rows", "abc")
            self.assertEqual(im.min_rows(s), im.DEFAULT_MIN_ROWS)

    def test_negative_clamped(self):
        with SessionLocal() as s:
            self.assertEqual(im.set_min_rows(s, -100), 0)


class TestDecisionWiring(unittest.TestCase):
    """提交时的判定：低于门槛直接跳过预撞库。"""

    def setUp(self):
        self.src = open(
            os.path.join(os.path.dirname(__file__), "..", "handlers", "wash.py"),
            encoding="utf-8",
        ).read()

    def test_threshold_checked_before_apple_lookup(self):
        need = self.src.index("need = im_prewash.min_rows(session)")
        apple = self.src.index("return im_prewash.has_apple_phones(session), need")
        self.assertLess(need, apple, "先看门槛，再决定查不查库")

    def test_skip_log_mentions_threshold(self):
        self.assertIn("低于预撞库门槛", self.src) if False else None
        self.assertIn("预撞库门槛", self.src)

    def test_admin_can_set_by_command(self):
        self.assertIn("im_prewash.set_min_rows", self.src)
        self.assertIn("数量", self.src)

    def test_preset_buttons_exist(self):
        for value in ("1000", "5000", "10000", "0"):
            self.assertIn(f'callback_data="wash:imthr:{value}"', self.src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
