"""回传结果归属判别：空号检测结果拿去洗数据后，洗出来的文件不能再被当成空号检测。

复现的线上问题：
客户刚洗完空号检测，把 `bSJzzkR_号码检测-活跃号-11437.txt` 提交洗数据；
群里回来的 `zDsUkTm_号码检测-活跃号-11437-苹果-1316.txt` 名字里带「号码检测」，
旧代码先匹配空号检测分支 → 查 phone_check_code 查不到 → 报「无法匹配用户」丢文件。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "rt.db")
)

import re  # noqa: E402


class TestRoutingRule(unittest.TestCase):
    """把判别规则单独拎出来验证（和 wash.py 里的实现一致）。"""

    def _route(self, filename: str, wash_codes: set, phone_codes: set) -> str:
        search_text = filename
        m_code = re.search(r"([a-zA-Z0-9]{5,10})_", search_text)
        code = m_code.group(1) if m_code else ""
        if not code:
            return "skip"
        wash = code in wash_codes
        phone = code in phone_codes
        looks_washed = any(tok in filename for tok in ("苹果", "安卓"))
        if wash and (looks_washed or not phone):
            return "wash"
        if phone:
            return "phone"
        return "unmatched"

    def test_washed_phonecheck_file_goes_to_wash(self):
        name = "zDsUkTm_号码检测-活跃号-11437-苹果-1316.txt"
        self.assertEqual(self._route(name, {"zDsUkTm"}, set()), "wash")

    def test_real_phonecheck_result(self):
        name = "bSJzzkR_号码检测-活跃号-11437.txt"
        self.assertEqual(self._route(name, set(), {"bSJzzkR"}), "phone")

    def test_plain_wash_result(self):
        name = "ab12CD3_2.4-苹果-10489.txt"
        self.assertEqual(self._route(name, {"ab12CD3"}, set()), "wash")

    def test_android_result_goes_to_wash(self):
        name = "ab12CD3_2.4-安卓-205.txt"
        self.assertEqual(self._route(name, {"ab12CD3"}, set()), "wash")

    def test_unknown_code_alerts(self):
        self.assertEqual(self._route("zzz9999_x-苹果-1.txt", set(), set()), "unmatched")

    def test_no_code_skipped(self):
        self.assertEqual(self._route("没有随机码.txt", set(), set()), "skip")

    def test_washed_marker_wins_when_both_exist(self):
        # 理论上不会同时存在；万一撞上了，按「带苹果/安卓标记」判成洗数据更安全
        name = "zDsUkTm_号码检测-活跃号-苹果-1.txt"
        self.assertEqual(self._route(name, {"zDsUkTm"}, {"zDsUkTm"}), "wash")


class TestWashSourceImplementsRule(unittest.TestCase):
    def setUp(self):
        self.src = open(
            os.path.join(
                os.path.dirname(__file__), "..", "handlers", "wash.py"
            ),
            encoding="utf-8",
        ).read()

    def test_checks_mapping_before_name(self):
        # 必须先查两个映射，再决定走哪条
        self.assertIn("wash_uid = get_config(session, f\"wash_code:{code}\", \"\")", self.src)
        self.assertIn(
            "phone_uid = get_config(session, f\"phone_check_code:{code}\", \"\")", self.src
        )
        self.assertIn("looks_washed = any(tok in filename", self.src)

    def test_old_name_first_branch_gone(self):
        self.assertNotIn('m_phone = re.search(r"([a-zA-Z0-9]{7})_号码检测"', self.src)

    def test_unmatched_alert_mentions_both(self):
        self.assertIn("在洗数据和空号检测里都没找到对应任务", self.src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
