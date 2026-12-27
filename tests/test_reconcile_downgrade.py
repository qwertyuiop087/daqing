"""降级对账回归：送群苹果 − 回来苹果 = 被否掉的号，要能算出来并降级。

以前只看「群里有没有单独回一份安卓结果」，群里只回苹果时就永远降不了级。
"""
import asyncio
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "rec.db")
)

import handlers.wash as w  # noqa: E402
from database import (  # noqa: E402
    PhoneProfile,
    SessionLocal,
    bulk_add_phone_profiles,
    init_db,
    set_config,
)
from services import im_prewash  # noqa: E402


class TestReconcile(unittest.TestCase):
    def setUp(self):
        init_db()
        im_prewash.STATE_DIR = tempfile.mkdtemp(prefix="rec_state_")
        with SessionLocal() as s:
            s.query(PhoneProfile).delete()
            s.commit()
            set_config(s, "im_prewash_downgrade", "1")
        with SessionLocal() as s:
            bulk_add_phone_profiles(
                s,
                [
                    ("13800000001", "苹果"),
                    ("13800000002", "苹果"),
                    ("13800000003", "苹果"),
                ],
            )
        im_prewash.invalidate_library_cache()

    def _kinds(self):
        with SessionLocal() as s:
            return {p: k for p, k in s.query(PhoneProfile.phone, PhoneProfile.kind)}

    def test_sent_minus_got(self):
        im_prewash.save_sent("Rec0001", ["13800000001", "13800000002", "13800000003"])
        im_prewash.add_got("Rec0001", ["13800000001"])
        stat = im_prewash.reconcile_rejects("Rec0001")
        self.assertEqual(stat["sent"], 3)
        self.assertEqual(stat["got"], 1)
        self.assertEqual(sorted(stat["rejects"]), ["13800000002", "13800000003"])

    def test_end_to_end_downgrades_rejects(self):
        im_prewash.save_sent("Rec0002", ["13800000001", "13800000002", "13800000003"])
        im_prewash.add_got("Rec0002", ["13800000001"])
        asyncio.run(w._reconcile_rejected_apples("Rec0002"))
        kinds = self._kinds()
        self.assertEqual(kinds["13800000001"], "苹果", "回来的苹果不能动")
        self.assertEqual(kinds["13800000002"], "安卓")
        self.assertEqual(kinds["13800000003"], "安卓")
        # 处理完清掉对账文件，避免重复降级
        self.assertEqual(im_prewash.reconcile_rejects("Rec0002")["sent"], 0)

    def test_no_sent_record_is_noop(self):
        asyncio.run(w._reconcile_rejected_apples("NoSuch1"))
        self.assertEqual(self._kinds()["13800000001"], "苹果")

    def test_switch_off_does_nothing(self):
        with SessionLocal() as s:
            set_config(s, "im_prewash_downgrade", "0")
        im_prewash.save_sent("Rec0003", ["13800000002"])
        asyncio.run(w._reconcile_rejected_apples("Rec0003"))
        self.assertEqual(self._kinds()["13800000002"], "苹果", "开关关了不许动库")

    def test_duplicate_got_not_double_counted(self):
        im_prewash.save_sent("Rec0004", ["13800000001", "13800000002"])
        im_prewash.add_got("Rec0004", ["13800000001"])
        im_prewash.add_got("Rec0004", ["13800000001"])
        self.assertEqual(im_prewash.reconcile_rejects("Rec0004")["got"], 1)

    def test_admin_reconcile_command(self):
        import io as _io

        src = _io.open(
            os.path.join(os.path.dirname(__file__), "..", "handlers", "wash.py"),
            encoding="utf-8",
        ).read()
        self.assertIn('Command("对账", "reconcile")', src)
        self.assertIn("送群苹果", src)
        self.assertIn("没有送群清单", src)

    def test_washed_android_reader(self):
        im_prewash.save_state("Wash001", 1, "名单", ["13800000009"], 1)
        im_prewash.add_washed_android("Wash001", ["13800000008", "13800000007"])
        self.assertEqual(
            sorted(im_prewash.washed_android("Wash001")),
            ["13800000007", "13800000008"],
        )

    def test_manual_downgrade_command(self):
        import io as _io

        src = _io.open(
            os.path.join(os.path.dirname(__file__), "..", "handlers", "wash.py"),
            encoding="utf-8",
        ).read()
        self.assertIn('Command("降级", "downgrade")', src)
        self.assertIn("洗完安卓", src)
        self.assertIn("/降级", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
