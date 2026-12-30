"""号码提取：国内号 + 美加号 + 国际号都要认。

线上问题：`imessage blasting 1万个.txt` 里是 1 开头的 11 位美加号（12252357070），
旧规则要求第 2 位是 3-9（国内手机号规则），结果 1 万个号只提出 153 个。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "num.db")
)

from utils.phone_db import extract_numbers, extract_phones  # noqa: E402


class TestExtractNumbers(unittest.TestCase):
    def test_nanp_numbers_are_kept(self):
        text = "\n".join(
            ["12252357070", "12062276358", "12096107091", "12175499526"]
        )
        self.assertEqual(
            extract_numbers(text),
            ["12252357070", "12062276358", "12096107091", "12175499526"],
        )
        # 旧规则只认 1[3-9] 开头，这一批几乎全丢
        self.assertLess(len(extract_phones(text)), 4)

    def test_one_million_style_file(self):
        """模拟用户那份文件：10,000 行 1 开头的 11 位号，必须全部提出。"""
        lines = [f"1{(2000000000 + i):010d}" for i in range(10_000)]
        self.assertEqual(len(extract_numbers("\n".join(lines))), 10_000)

    def test_cn_numbers_still_work(self):
        text = "张三 13800138000，李四 +86 139-0013-9000，王五 19912345678"
        self.assertEqual(
            extract_numbers(text), ["13800138000", "13900139000", "19912345678"]
        )

    def test_international_prefix(self):
        self.assertEqual(
            extract_numbers("英国 +447911123456，俄罗斯 +79161234567"),
            ["447911123456", "79161234567"],
        )
        self.assertEqual(extract_numbers("00447911123456"), ["447911123456"])

    def test_no_duplicate_for_same_number(self):
        """同一个号不能既被国内规则、又被北美规则各算一次。"""
        self.assertEqual(extract_numbers("13800138000"), ["13800138000"])

    def test_ignores_long_digit_runs(self):
        """身份证/卡号这种超长数字串不能被当成号码。"""
        self.assertEqual(extract_numbers("卡号 6222021234567890123"), [])

    def test_order_preserved(self):
        text = "12252357070\n13800138000\n12062276358"
        self.assertEqual(
            extract_numbers(text), ["12252357070", "13800138000", "12062276358"]
        )


class TestExtractHandlerUsesShared(unittest.TestCase):
    def test_handler_delegates_to_phone_db(self):
        src = open(
            os.path.join(os.path.dirname(__file__), "..", "handlers", "extract.py"),
            encoding="utf-8",
        ).read()
        self.assertIn("from utils.phone_db import extract_numbers", src)
        self.assertNotIn("_RE_PHONE = re.compile", src)

    def test_wash_uses_wide_extractor(self):
        src = open(
            os.path.join(os.path.dirname(__file__), "..", "handlers", "wash.py"),
            encoding="utf-8",
        ).read()
        self.assertIn("extract_numbers as extract_phones", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
