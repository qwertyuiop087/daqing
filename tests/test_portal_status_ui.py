"""控制台小号状态 + 按钮样式回归。"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")


class TestPortalStatusUi(unittest.TestCase):
    def setUp(self):
        self.html = open(
            os.path.join(ROOT, "website", "portal.html"), encoding="utf-8"
        ).read()
        self.py = open(os.path.join(ROOT, "webapp.py"), encoding="utf-8").read()

    def test_button_is_full_width(self):
        """开始处理按钮曾被挤成小方块，必须明确 width:100% + nowrap。"""
        self.assertIn("display:block;width:100%;height:48px", self.html)
        self.assertIn("white-space:nowrap", self.html)

    def test_status_endpoint_registered(self):
        self.assertIn('app.router.add_get("/api/portal/status", portal_status)', self.py)

    def test_status_reports_group_ready(self):
        self.assertIn("group_ready", self.py)
        self.assertIn("await _tc.start_userbot(_bot)", self.py)

    def test_page_disables_imessage_when_down(self):
        self.assertIn("GROUP_READY", self.html)
        self.assertIn("小号未连接，暂不可用", self.html)
        self.assertIn("loadStatus", self.html)

    def test_group_wash_tries_reconnect_before_failing(self):
        src = self.py
        self.assertIn("拉起小号失败", src)
        self.assertIn("在机器人里发 /小号", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
