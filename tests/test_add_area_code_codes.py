"""加区号的多区号回归：+86 保持原样，其它区号能加、能自填、不重复加。

运行：python tests/test_add_area_code_codes.py
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")

from handlers.add_area_code import (  # noqa: E402
    POPULAR_CODES,
    add_plus86,
    apply_code,
    codes_kb,
    normalize_code,
)


class TestNormalizeCode(unittest.TestCase):
    def test_accepts_common_forms(self):
        self.assertEqual(normalize_code("86"), "+86")
        self.assertEqual(normalize_code("+852"), "+852")
        self.assertEqual(normalize_code("00852"), "+852")
        self.assertEqual(normalize_code(" 852 "), "+852")
        self.assertEqual(normalize_code("+1"), "+1")
        self.assertEqual(normalize_code("0044"), "+44")

    def test_rejects_junk(self):
        for bad in ("", "   ", "abc", "+", "0000", "00000", "12345", "8.5", "-86"):
            self.assertIsNone(normalize_code(bad), bad)


class TestApplyCode(unittest.TestCase):
    def test_plus86_unchanged(self):
        text, n = apply_code("13800138000\n13900139000", "+86")
        self.assertEqual(text, "+8613800138000\n+8613900139000")
        self.assertEqual(n, 2)
        # 老接口仍然等价
        self.assertEqual(add_plus86("13800138000"), apply_code("13800138000", "+86"))

    def test_plus86_skips_already_prefixed(self):
        for raw in ("+8613800138000", "8613800138000", "86 13800138000", "+86 13800138000"):
            text, n = apply_code(raw, "+86")
            self.assertEqual(n, 0, raw)
            self.assertNotIn("+86+86", text, raw)

    def test_hongkong_code(self):
        text, n = apply_code("91234567\n+85291234567\n0085261234567", "+852")
        self.assertEqual(
            text,
            "+85291234567\n+85291234567\n0085261234567",
            "已经带 +852 / 00 冠码的不要重复加",
        )
        self.assertEqual(n, 1)

    def test_us_code_keeps_numbers_starting_with_one(self):
        """+1 的美国号本身就以 1 开头，不能被当成「已经带了区号」跳过。"""
        text, n = apply_code("4155551234\n14155551234", "+1")
        self.assertEqual(text, "+14155551234\n+114155551234")
        self.assertEqual(n, 2)

    def test_id_card_not_touched_for_other_codes(self):
        text, n = apply_code("110101199003071234", "+81")
        self.assertEqual(n, 0, "18 位身份证不该被加区号")
        self.assertEqual(text, "110101199003071234")

    def test_commas_and_extra_columns_kept(self):
        text, n = apply_code("91234567,张三,备注", "+852")
        self.assertEqual(text, "+85291234567,张三,备注")
        self.assertEqual(n, 1)

    def test_empty_lines_dropped(self):
        text, _ = apply_code("91234567\n\n\n91234568", "+852")
        self.assertEqual(text, "+85291234567\n+85291234568")


class TestCodeKeyboard(unittest.TestCase):
    def test_popular_codes_cover_common_countries(self):
        codes = {c[0] for c in POPULAR_CODES}
        for need in ("86", "852", "886", "65", "60", "1", "44", "81", "82", "84", "66", "971"):
            self.assertIn(need, codes)

    def test_first_page_has_manual_button(self):
        kb = codes_kb(1)
        datas = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertIn("addcode:manual", datas)
        self.assertIn("addcode:pick:86", datas)
        self.assertTrue(any(d.startswith("addcode:page:") for d in datas), "有翻页按钮")

    def test_paging_stays_in_range(self):
        kb = codes_kb(999)
        self.assertTrue(kb.inline_keyboard, "页码超范围也要出键盘")


if __name__ == "__main__":
    unittest.main(verbosity=2)
