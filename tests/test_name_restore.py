"""结果文件名还原回归：带点号的原名（2.4.txt）不能被截成「2」。

背景：老板发现安卓那份叫 `2_安卓_13614.txt`，原名是 `2.4.txt` ——
`os.path.splitext("2.4")` 把 `.4` 当成扩展名，只剩 `2`。
同时客户看到的「原文件」还带着随机码前缀和 `_苹果_17903-苹果-10489` 尾巴。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "nm.db")
)

from services import im_prewash  # noqa: E402
from handlers.wash import _washed_original_name  # noqa: E402
from database import init_db  # noqa: E402


class TestNameRestore(unittest.TestCase):
    def setUp(self):
        init_db()
        im_prewash.invalidate_library_cache()

    def test_dotted_name_is_kept(self):
        self.assertEqual(im_prewash.file_stem("2.4.txt"), "2.4")
        self.assertEqual(im_prewash.file_stem("2026.11.30.txt"), "2026.11.30")
        self.assertEqual(im_prewash.file_stem("2.4"), "2.4")

    def test_clean_stem_strips_prefix_and_counts(self):
        for raw in (
            "4klbOa_2.4_苹果_17903-苹果-10489.txt",
            "4klbOa_2.4_苹果_17903-安卓_13614.txt",
            "abc1234_2.4_苹果_10.txt",
        ):
            self.assertEqual(im_prewash.clean_stem(raw), "2.4", raw)

    def test_caption_name_has_no_internal_prefix(self):
        raw = "4klbOa_2.4_苹果_17903-苹果-10489.txt"
        self.assertEqual(_washed_original_name(raw), "2.4.txt")

    def test_caption_name_plain_file_unchanged(self):
        self.assertEqual(_washed_original_name("名单.txt"), "名单.txt")

    def test_merged_android_name_matches_original(self):
        code = "MrgDot1"
        stem = im_prewash.clean_stem("4klbOa_2.4_苹果_17903-安卓_13614.txt")
        im_prewash.save_state(code, 1, stem, ["13900000001", "13900000002"], 1)
        im_prewash.add_washed_android(code, ["13900000003"])
        merged = im_prewash.build_merged(code)
        self.assertIsNotNone(merged)
        self.assertEqual(merged["name"], "2.4_安卓_3.txt")


if __name__ == "__main__":
    unittest.main(verbosity=2)
