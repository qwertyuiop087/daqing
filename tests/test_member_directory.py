"""Shared member-directory pagination, lookup and Telegram export."""
import asyncio
import atexit
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TEMP = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TEMP.name) / 'member-directory.db').as_posix()}"
os.environ["ADMIN_PASSWORD"] = "test-password"
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")

from aiogram import Bot, Dispatcher
from aiogram.methods import EditMessageText, SendDocument, SendMessage
from aiogram.types import Update
from aiohttp.test_utils import TestClient, TestServer

import webapp
from database import AppConfig, SessionLocal, User, engine, init_db, utcnow
from handlers import membership, register_all_routers
from utils import config_api

atexit.register(engine.dispose)
UID = 9007199254740993


class TestMemberDirectory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        now = utcnow()
        with SessionLocal.begin() as session:
            session.add_all([User(id=number, first_name=f"成员{number}", registered_at=now - timedelta(days=1))
                             for number in range(1, 23)])
            session.add(User(id=UID, first_name="测试 <成员>", username="tester", note="来自渠道%A",
                             registered_at=now, membership_expires_at=now - timedelta(hours=1),
                             image_zip_credits=7, inviter_id=1, cash_balance=3.5, wash_balance=2.1, lottery_tickets=6))
            session.add(AppConfig(key=f"image_member_until:{UID}", value=(now + timedelta(days=5)).isoformat()))
            for user_id, delta in ((2, 5), (3, -5), (6, 5), (7, 5), (8, -5)):
                session.get(User, user_id).membership_expires_at = now + timedelta(days=delta)
            for user_id, delta in ((4, 5), (5, -5), (6, 5), (7, -5), (8, -5)):
                session.add(AppConfig(key=f"image_member_until:{user_id}", value=(now + timedelta(days=delta)).isoformat()))

    def test_pages_and_fields(self):
        with SessionLocal() as session:
            first = config_api.member_page(session, size=5)
            second = config_api.member_page(session, page=2, size=5)
            self.assertEqual(first["total"], 23)
            self.assertEqual(len(second["items"]), 5)
            self.assertFalse({u["id"] for u in first["items"]} & {u["id"] for u in second["items"]})
            for term in (str(UID), "@tester", "测试", "%A"):
                member, = config_api.search_members(session, term)
                self.assertEqual(member["id_text"], str(UID))
                self.assertEqual(member["member_text"], "已过期")
                self.assertTrue(member["expires"])
                self.assertTrue(member["image_membership_active"])
                self.assertEqual(member["image_zip_credits"], 7)
                self.assertEqual(member["inviter_id"], "1")
            self.assertEqual(len(list(config_api.iter_members(session))), 23)

    def test_membership_filters_exclude_never_activated_users_and_keep_search(self):
        expected = {"ordinary": {2, 6, 7}, "image": {4, 6, UID}, "expired": {3, 5, 8}}
        with SessionLocal() as session:
            for kind, ids in expected.items():
                result = config_api.member_page(session, size=1, page=2, membership=kind)
                self.assertEqual((result["total"], result["pages"], result["page"]), (3, 3, 2))
                self.assertEqual({user["id"] for user in config_api.iter_members(session, membership=kind)}, ids)
                self.assertEqual(len(config_api.member_page(session, q="@tester", membership=kind)["items"]),
                                 int(kind == "image"))
            with self.assertRaises(ValueError):
                config_api.member_page(session, membership="unknown")

    def test_both_website_admin_endpoints(self):
        from fastapi.testclient import TestClient as StandaloneClient
        from webadmin import main as standalone

        async def embedded():
            async with TestClient(TestServer(webapp.build_app())) as client:
                path = "/api/members?page=2"
                async with client.get(path) as res:
                    self.assertEqual(res.status, 401)
                async with client.get(path, cookies={webapp.COOKIE_NAME: webapp._make_token()}) as res:
                    page = await res.json()
                    self.assertEqual(page["page"], 2)
                    self.assertEqual(len(page["items"]), 3)
                async with client.get("/api/members?membership=expired",
                                      cookies={webapp.COOKIE_NAME: webapp._make_token()}) as res:
                    self.assertEqual({item["id"] for item in (await res.json())["items"]}, {3, 5, 8})

        asyncio.run(embedded())
        with StandaloneClient(standalone.app) as client:
            client.cookies.set(standalone.COOKIE_NAME, standalone._make_token())
            response = client.get("/api/members", params={"q": "@tester", "membership": "image"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["items"][0]["id_text"], str(UID))
            self.assertEqual(client.get("/api/members", params={"membership": "invalid"}).status_code, 400)

    def test_telegram_details_search_export(self):
        class FakeBot(Bot):
            def __init__(self):
                super().__init__("123456:TEST-TOKEN")
                self.messages = []
                self.export = ""

            async def __call__(self, method, request_timeout=None):
                if isinstance(method, (EditMessageText, SendMessage)):
                    self.messages.append(method)
                if isinstance(method, SendDocument):
                    self.export = Path(method.document.path).read_text(encoding="utf-8-sig")
                return True

        async def run():
            bot, dp = FakeBot(), Dispatcher()
            register_all_routers(dp)
            user = {"id": 777, "is_bot": False, "first_name": "Admin"}
            body = {"message_id": 1, "date": 0, "chat": {"type": "private", "id": 777}}

            async def feed(n, callback="", text=""):
                if callback:
                    payload = {"callback_query": {"id": str(n), "from": user, "chat_instance": "1", "data": callback,
                                                  "message": {**body, "text": "menu"}}}
                else:
                    payload = {"message": {**body, "from": user, "text": text}}
                await dp.feed_update(bot, Update.model_validate({"update_id": n, **payload}))

            try:
                await feed(1, callback="admin:members")
                self.assertIn("共 23 人", bot.messages[-1].text)
                await feed(2, callback="admin:members:page:2")
                self.assertIn("2/5 页", bot.messages[-1].text)
                await feed(3, callback="admin:members:search")
                await feed(4, text="@tester")
                self.assertIn("测试 &lt;成员&gt;", bot.messages[-1].text)
                await feed(5, callback=f"admin:members:user:{UID}")
                self.assertIn("邀请人 ID：1", bot.messages[-1].text)
                self.assertIn("来自渠道%A", bot.messages[-1].text)
                await feed(6, callback="admin:members:export")
                self.assertIn(str(UID), bot.export)
                self.assertNotIn("成员22", bot.export)
                await feed(7, callback="admin:members:filter:expired")
                self.assertIn("共 0 人", bot.messages[-1].text)
                await feed(8, callback="admin:members:filter:image")
                self.assertIn("共 1 人", bot.messages[-1].text)
                await feed(9, callback="admin:members:search")
                await feed(10, text="@tester")
                self.assertIn("筛选：图片会员有效", bot.messages[-1].text)
                await feed(11, callback="admin:members:export")
                self.assertIn("筛选：图片会员有效", bot.export)
            finally:
                await bot.session.close()

        with patch.object(membership, "is_admin", return_value=True), \
             patch.object(membership, "_refresh_usernames", AsyncMock()):
            asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
