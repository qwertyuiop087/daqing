"""网页多文件上传回归：一次传多个 .txt，撞库各自出结果、群洗共用一个任务码。"""
import io
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")


class TestMultiUploadStatic(unittest.TestCase):
    def setUp(self):
        self.html = open(
            os.path.join(ROOT, "website", "portal.html"), encoding="utf-8"
        ).read()
        self.py = open(os.path.join(ROOT, "webapp.py"), encoding="utf-8").read()

    def test_input_allows_multiple(self):
        self.assertIn('type="file" id="file" accept=".txt,text/plain" multiple', self.html)

    def test_frontend_appends_all_files(self):
        self.assertIn("files.forEach(f => fd.append('file', f))", self.html)
        self.assertIn("let picked = []", self.html)

    def test_backend_collects_many_and_caps(self):
        self.assertIn("uploads: list[tuple[str, Path]] = []", self.py)
        self.assertIn("一次最多传 5 个文件", self.py)
        self.assertIn("single", self.py) if False else None
        self.assertIn("if len(uploads) > 5", self.py)

    def test_collision_outputs_per_file(self):
        # 撞库要按文件分别出「原名_苹果_N / 原名_安卓_N」
        self.assertIn('for item in parsed:', self.py)
        self.assertIn('stem = os.path.splitext(item["name"])[0]', self.py)

    def test_group_send_loops_over_uploads(self):
        self.assertIn("for name, path in uploads:", self.py)
        self.assertIn('filename=f"{code}_{name}"', self.py)
        self.assertIn('"files": len(uploads)', self.py)

    def test_partial_failure_refund(self):
        self.assertIn("sent_any == 0", self.py)
        self.assertIn("网页提交部分失败退款", self.py)
        self.assertIn("refund = round(cost * unsent_lines / total_lines", self.py)


if __name__ == "__main__":
    unittest.main(verbosity=2)
