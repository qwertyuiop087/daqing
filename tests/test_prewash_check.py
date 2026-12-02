"""预撞库判空检查的回归：只要能判断「有没有苹果号」，不能做全表 count。

背景：老板开了预撞库后点洗数据没反应 —— 提交路径里同步跑
`count(*) where kind='苹果'`，几千万行又没有 kind 索引，把事件循环冻住了。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "pre.db")
)

from services import im_prewash  # noqa: E402
from database import (  # noqa: E402
    PhoneProfile,
    SessionLocal,
    bulk_add_phone_profiles,
    init_db,
)


class TestHasApplePhones(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            s.query(PhoneProfile).delete()
            s.commit()
        im_prewash.invalidate_library_cache()

    def test_empty_library_is_false(self):
        with SessionLocal() as s:
            self.assertFalse(im_prewash.has_apple_phones(s))

    def test_android_only_is_false(self):
        with SessionLocal() as s:
            bulk_add_phone_profiles(s, [("13900000001", "安卓"), ("13900000002", "安卓")])
        with SessionLocal() as s:
            self.assertFalse(im_prewash.has_apple_phones(s))

    def test_apple_present_is_true(self):
        with SessionLocal() as s:
            bulk_add_phone_profiles(s, [("13900000003", "安卓"), ("13900000004", "苹果")])
        with SessionLocal() as s:
            self.assertTrue(im_prewash.has_apple_phones(s))

    def test_cached_until_invalidated(self):
        with SessionLocal() as s:
            bulk_add_phone_profiles(s, [("13900000005", "苹果")])
        with SessionLocal() as s:
            self.assertTrue(im_prewash.has_apple_phones(s))
            # 绕过 bulk_add 的失效钩子直接删，缓存仍应返回旧值（True）
            s.query(PhoneProfile).delete()
            s.commit()
        with SessionLocal() as s:
            self.assertTrue(im_prewash.has_apple_phones(s), "缓存期内不重查")
        im_prewash.invalidate_library_cache()
        with SessionLocal() as s:
            self.assertFalse(im_prewash.has_apple_phones(s), "失效后必须重查")

    def test_db_error_falls_back_to_true(self):
        """查库出错时不能判成「没有苹果号」，否则整批会被当安卓免费放走。"""

        class Broken:
            def execute(self, *a, **kw):
                raise RuntimeError("boom")

        im_prewash.invalidate_library_cache()
        self.assertTrue(im_prewash.has_apple_phones(Broken(), ttl=0))


class TestSubmitPathNoCount(unittest.TestCase):
    def test_submit_uses_has_apple_not_count(self):
        src = open(
            os.path.join(
                os.path.dirname(__file__), "..", "handlers", "wash.py"
            ),
            encoding="utf-8",
        ).read()
        # 提交路径里不能再出现同步的全表 count
        self.assertNotIn("im_prewash.library_size(session) <= 0", src)
        self.assertIn("im_prewash.has_apple_phones(session)", src)
        self.assertIn("asyncio.to_thread(_precheck)", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
