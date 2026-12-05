"""送群文件名清洗：别把旧任务码 / 计数尾巴叠上去。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "nm.db")
)

import handlers.wash as w  # noqa: E402
import webapp  # noqa: E402
from database import init_db  # noqa: E402


class TestGroupNameCleaning(unittest.TestCase):
    def setUp(self):
        init_db()

    def test_strips_old_code_and_counters(self):
        cases = {
            # 上次下载的结果又传回来：旧码 + 两段计数
            "vehT4Zl_YnkxETI_提取手机号-苹果-967-苹果-962.txt": "提取手机号.txt",
            # 安卓合计文件名里的数量
            "提取手机号_安卓_5.txt": "提取手机号.txt",
            # 带旧码的安卓结果
            "abc1234_名单-安卓-832.txt": "名单.txt",
            # 正常名字不能被动
            "2.4.txt": "2.4.txt",
            "客户名单.txt": "客户名单.txt",
        }
        for raw, want in cases.items():
            self.assertEqual(w._clean_name_for_group(raw), want, raw)
            self.assertEqual(webapp._clean_upload_name(raw), want, raw)

    def test_portal_parse_keeps_clean_name(self):
        # portal 解析时把 clean 一起带出来，发小号时用它
        src = open(
            os.path.join(os.path.dirname(__file__), "..", "webapp.py"), encoding="utf-8"
        ).read()
        self.assertIn('"clean": _clean_upload_name(name)', src)
        self.assertIn('filename=f"{code}_{clean}"', src)

    def test_bot_forward_uses_clean_name(self):
        src = open(
            os.path.join(os.path.dirname(__file__), "..", "handlers", "wash.py"),
            encoding="utf-8",
        ).read()
        self.assertIn("_clean_name_for_group(f[\"name\"])", src)
        self.assertNotIn("new_filename = f\"{random_code}_{f['name']}\"", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
