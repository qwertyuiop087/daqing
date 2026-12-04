"""控制台实时刷新相关回归。"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "live.db"
)

import webapp  # noqa: E402
from database import AppConfig, SessionLocal, User, init_db, set_config  # noqa: E402
from utils import web_login  # noqa: E402

UID = 8253614014


class _Req:
    def __init__(self):
        self.cookies = {
            webapp.PORTAL_COOKIE: web_login.make_session(webapp._secret(), UID)
        }
        self.headers = {}


class TestRealtimeTasks(unittest.TestCase):
    def setUp(self):
        init_db()
        webapp._PORTAL_TASK_CACHE.clear()
        with SessionLocal() as s:
            s.query(AppConfig).delete()   # 每个用例干净的配置表，避免互相污染
            s.query(User).delete()
            s.commit()
            s.add(User(id=UID, first_name="斯文人", wash_balance=30703.8155))
            s.commit()
            set_config(s, "wash_code:Live001", f"{UID}:{int(time.time())}")
            set_config(
                s,
                "wash_meta:Live001",
                json.dumps(
                    {
                        "files": 2,
                        "lines": 1000,
                        "phones": 1000,
                        "cost": 1.5,
                        "service": "苹果 iMessage",
                        "ts": time.time(),
                    },
                    ensure_ascii=False,
                ),
            )
            set_config(s, "wash_pending:Live001", f"{UID}:1000:1.5:0:{{}}")
            set_config(s, "wash_prog_total:Live001", "2")
            set_config(s, "wash_prog:Live001:aaa", "1")
            set_config(s, "wash_sent:Live001:bbb", "1")

    def test_progress_and_state(self):
        resp = asyncio.run(webapp.portal_tasks(_Req()))
        data = json.loads(resp.text)
        self.assertTrue(data["ok"])
        self.assertIn("ts", data)
        item = data["items"][0]
        self.assertEqual(item["code"], "Live001")
        self.assertEqual(item["got"], 1)
        self.assertEqual(item["total"], 2)
        self.assertEqual(item["state"], "wait")
        self.assertIn("1/2", item["state_text"])

    def test_cache_returns_same_snapshot_within_ttl(self):
        r1 = json.loads(asyncio.run(webapp.portal_tasks(_Req())).text)
        # 直接把库里的进度推一格，缓存期内应当还是旧快照
        with SessionLocal() as s:
            set_config(s, "wash_prog:Live001:ccc", "1")
        r2 = json.loads(asyncio.run(webapp.portal_tasks(_Req())).text)
        self.assertEqual(r1["items"][0]["got"], r2["items"][0]["got"])

        # 过期后能看到新进度
        webapp._PORTAL_TASK_CACHE[UID] = (0.0, r1["items"])
        r3 = json.loads(asyncio.run(webapp.portal_tasks(_Req())).text)
        self.assertEqual(r3["items"][0]["got"], 2)

    def test_only_my_tasks(self):
        with SessionLocal() as s:
            set_config(s, "wash_code:Other01", "999:1796000000")
            set_config(s, "wash_meta:Other01", "{}")
        data = json.loads(asyncio.run(webapp.portal_tasks(_Req())).text)
        codes = [i["code"] for i in data["items"]]
        self.assertIn("Live001", codes)
        self.assertNotIn("Other01", codes)

    def test_page_has_polling(self):
        html = open(
            os.path.join(os.path.dirname(__file__), "..", "website", "portal.html"),
            encoding="utf-8",
        ).read()
        self.assertIn("setInterval(tick, 5000)", html)
        self.assertIn("visibilitychange", html)
        self.assertIn("实时", html)

    def test_only_txt_accepted(self):
        """上传区只允许 .txt：前端 accept 和后端校验都要卡住。"""
        html = open(
            os.path.join(os.path.dirname(__file__), "..", "website", "portal.html"),
            encoding="utf-8",
        ).read()
        self.assertIn('accept=".txt,text/plain"', html)
        self.assertNotIn(".csv", html)

        src = open(
            os.path.join(os.path.dirname(__file__), "..", "webapp.py"), encoding="utf-8"
        ).read()
        self.assertIn('endswith(".txt")', src)
        self.assertIn("只支持 .txt 文件", src)
        self.assertNotIn('endswith((".txt", ".csv"', src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
