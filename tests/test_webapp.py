"""内置网站/后台（webapp）冒烟测试：登录 → 配置读写 → 概览 → 页面。"""
import asyncio
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

_TMP = tempfile.mkdtemp(prefix="webapp_")
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_TMP, 'test.db')}"
os.environ["ADMIN_PASSWORD"] = "test123"
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")

import webapp  # noqa: E402
from database import SessionLocal, User, init_db  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402


class TestWebapp(unittest.TestCase):
    def setUp(self):
        init_db()

    def test_full_flow(self):
        async def run():
            app = webapp.build_app()
            async with TestClient(TestServer(app)) as client:
                # 未登录 → 401
                resp = await client.get("/api/config")
                self.assertEqual(resp.status, 401)
                # 错误密码 → 401
                resp = await client.post("/api/login", json={"username": "admin", "password": "wrong"})
                self.assertEqual(resp.status, 401)
                # 错误用户名 → 401
                resp = await client.post("/api/login", json={"username": "nobody", "password": "test123"})
                self.assertEqual(resp.status, 401)
                # 正确登录
                resp = await client.post("/api/login", json={"username": "admin", "password": "test123"})
                self.assertEqual(resp.status, 200)

                cfg = await (await client.get("/api/config")).json()
                self.assertIn("welcome_text", cfg)
                for removed in ("plans", "wash_prices", "lottery_prizes"):
                    self.assertNotIn(removed, cfg)
                    self.assertEqual((await client.post(f"/api/config/{removed}", json={"value": "1"})).status, 400)
                    self.assertEqual((await client.post(f"/api/reset/{removed}")).status, 400)
                for route in ("/api/wash/orders", "/api/public/plans", "/api/public/feed"):
                    self.assertEqual((await client.get(route)).status, 404)
                self.assertEqual((await client.post("/api/config/welcome_text", json={"value": "你好，{昵称}！"})).status, 200)
                audit = await (await client.get("/api/audit")).json()
                self.assertTrue(any(a["action"] == "config_save" for a in audit["items"]))

                # 概览
                st = await (await client.get("/api/stats")).json()
                self.assertIn("total_users", st)

                # 成员管理：搜索 + 调整天数/余额
                with SessionLocal() as s:
                    if s.get(User, 555) is None:
                        s.add(User(id=555, username="u555", first_name="王五"))
                        s.commit()
                resp = await client.get("/api/members?q=555")
                self.assertEqual(resp.status, 200)
                items = (await resp.json())["items"]
                self.assertGreaterEqual(len(items), 1)
                # 管理员添加 7 天会员
                resp = await client.post(
                    "/api/members/adjust",
                    json={"user_id": 555, "days_delta": 7},
                )
                self.assertEqual(resp.status, 200, await resp.text())
                u = (await (await client.get("/api/members?q=555")).json())["items"][0]
                self.assertIn("天", u["member_text"])
                self.assertNotIn("wash_balance", u)
                self.assertNotIn("lottery_tickets", u)
                # 旧版余额调整不可用
                resp = await client.post(
                    "/api/members/adjust",
                    json={"user_id": 555, "days_delta": 0, "balance_delta": -10},
                )
                self.assertEqual(resp.status, 400)

                # 网站设置：读取 + 保存 + 公开接口
                site_resp = await (await client.get("/api/site")).json()
                self.assertIn("site", site_resp)
                self.assertIn("brand", site_resp["site"])
                resp = await client.post("/api/site", json={"brand": "测试品牌", "accent": "#123456"})
                self.assertEqual(resp.status, 200, await resp.text())
                pub = await (await client.get("/api/public/site")).json()
                self.assertEqual(pub["site"]["brand"], "测试品牌")

                # 页面
                self.assertEqual((await client.get("/")).status, 200)
                self.assertEqual((await client.get("/admin")).status, 200)
                self.assertEqual((await client.get("/health")).status, 200)

                # 退出后 → 401
                await client.post("/api/logout")
                self.assertEqual((await client.get("/api/config")).status, 401)
            print("WEBAPP_OK")

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
