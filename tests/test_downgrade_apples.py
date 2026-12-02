"""群里判定不是苹果的号，要能在库里从「苹果」降级成「安卓」。

场景：本地库说有 1.7 万苹果，送群只洗回来 1 万，剩下 7000 被判成不是苹果 ——
不降级的话下次还会被当苹果送群，白花钱。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "dg.db")
)

from database import (  # noqa: E402
    PhoneProfile,
    SessionLocal,
    bulk_add_phone_profiles,
    downgrade_phone_profiles,
    init_db,
)
from services import im_prewash  # noqa: E402


class TestDowngrade(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            s.query(PhoneProfile).delete()
            s.commit()
        im_prewash.invalidate_library_cache()
        with SessionLocal() as s:
            bulk_add_phone_profiles(
                s,
                [
                    ("13800000001", "苹果"),
                    ("13800000002", "苹果"),
                    ("13800000003", "苹果"),
                    ("13800000004", "安卓"),
                ],
            )

    def _kinds(self):
        with SessionLocal() as s:
            return {p: k for p, k in s.query(PhoneProfile.phone, PhoneProfile.kind)}

    def test_downgrade_only_touched_phones(self):
        with SessionLocal() as s:
            stat = downgrade_phone_profiles(
                s, ["13800000001", "13800000002", "13800000004", "19900000000"]
            )
        kinds = self._kinds()
        self.assertEqual(kinds["13800000001"], "安卓")
        self.assertEqual(kinds["13800000002"], "安卓")
        self.assertEqual(kinds["13800000003"], "苹果", "没在名单里的不能动")
        self.assertEqual(kinds["13800000004"], "安卓")
        self.assertEqual(stat["checked"], 4)
        self.assertEqual(stat["downgraded"], 2, "只算真正被改的苹果行")

    def test_downgrade_is_idempotent(self):
        with SessionLocal() as s:
            first = downgrade_phone_profiles(s, ["13800000001"])
        with SessionLocal() as s:
            second = downgrade_phone_profiles(s, ["13800000001"])
        self.assertEqual(first["downgraded"], 1)
        self.assertEqual(second["downgraded"], 0, "第二次没有苹果行可改")

    def test_downgrade_invalidates_library_cache(self):
        with SessionLocal() as s:
            self.assertTrue(im_prewash.has_apple_phones(s))
        with SessionLocal() as s:
            downgrade_phone_profiles(
                s, ["13800000001", "13800000002", "13800000003"]
            )
        with SessionLocal() as s:
            self.assertFalse(
                im_prewash.has_apple_phones(s),
                "全降级后「库里有苹果号」必须变成 False（缓存要失效）",
            )

    def test_empty_input_is_noop(self):
        with SessionLocal() as s:
            self.assertEqual(
                downgrade_phone_profiles(s, []), {"checked": 0, "downgraded": 0}
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
