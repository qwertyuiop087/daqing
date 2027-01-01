"""Administrative picture-membership extension from Telegram and both web deployments."""
import asyncio
import atexit
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TEMP = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TEMP.name) / 'admin-image.db').as_posix()}"
os.environ["ADMIN_PASSWORD"] = "test-password"
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")

from aiogram import Bot, Dispatcher
from aiogram.methods import SendMessage
from aiogram.types import Update
from aiohttp.test_utils import TestClient, TestServer

import webapp
from database import AppConfig, SessionLocal, User, engine, init_db, utcnow
from handlers import image_credit_admin, register_all_routers
from services import image_zip_billing as billing, vip_membership as vip

atexit.register(engine.dispose)


class FakeBot(Bot):
    def __init__(self):
        super().__init__("123456:TEST-TOKEN")
        self.messages = []

    async def __call__(self, method, request_timeout=None):
        if isinstance(method, SendMessage):
            self.messages.append(method)
        return True


class AdminImageMembershipTests(unittest.TestCase):
    next_user = 8201

    def setUp(self):
        init_db()
        self.user = AdminImageMembershipTests.next_user
        AdminImageMembershipTests.next_user += 1
        billing.account(self.user, "test", "测试用户")
        self.normal = utcnow() + timedelta(days=9)
        with SessionLocal.begin() as session:
            user = session.get(User, self.user)
            user.membership_expires_at = self.normal
            user.image_zip_credits = 4

    def test_expired_membership_and_concurrent_replay(self):
        with SessionLocal.begin() as session:
            session.add(AppConfig(key=f"image_member_until:{self.user}",
                                  value=(utcnow() - timedelta(days=2)).isoformat()))
        token = f"{self.user:024x}"
        now = utcnow()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: vip.add_image_membership_days(self.user, 30, "test", token), range(2)))
        self.assertEqual(results[0], results[1])
        with SessionLocal() as session:
            expiry = vip.image_expiry(session, self.user)
            self.assertTrue(timedelta(days=30) <= expiry - now < timedelta(days=30, seconds=5))
            self.assertEqual(session.get(User, self.user).membership_expires_at, self.normal)
            self.assertEqual(session.get(User, self.user).image_zip_credits, 4)
        vip.add_image_membership_days(self.user, 7, "test", f"{self.user + 10000:024x}")
        with SessionLocal() as session:
            self.assertEqual(vip.image_expiry(session, self.user), expiry + timedelta(days=7))
        with self.assertRaises(ValueError):
            vip.add_image_membership_days(self.user, -1, "test", "f" * 24)

    def test_aiohttp_authorization_and_lookup(self):
        async def run():
            async with TestClient(TestServer(webapp.build_app())) as client:
                path = "/api/image/membership/add"
                payload = {"user_id": str(self.user), "days": 8, "request_id": f"{self.user:024x}"}
                async with client.post(path, json=payload) as response:
                    self.assertEqual(response.status, 401)
                cookie = {webapp.COOKIE_NAME: webapp._make_token()}
                async with client.post(path, json=payload, cookies=cookie,
                                       headers={"Sec-Fetch-Site": "cross-site"}) as response:
                    self.assertEqual(response.status, 403)
                async with client.post(path, json=payload, cookies=cookie) as response:
                    self.assertEqual(response.status, 200)
                    expiry = (await response.json())["image_membership_expires_at"]
                async with client.get(f"/api/image/credits?user_id={self.user}", cookies=cookie) as response:
                    self.assertEqual((await response.json())["image_membership_expires_at"], expiry)
        asyncio.run(run())

    def test_standalone_web_admin(self):
        from fastapi.testclient import TestClient as FastClient
        from webadmin import main as standalone

        path = "/api/image/membership/add"
        data = {"user_id": str(self.user), "days": 12, "request_id": f"{self.user:024x}"}
        with FastClient(standalone.app) as client:
            self.assertEqual(client.post(path, json=data).status_code, 401)
            client.cookies.set(standalone.COOKIE_NAME, standalone._make_token())
            self.assertEqual(client.post(path, json=data, headers={"Sec-Fetch-Site": "same-site"}).status_code, 403)
            self.assertEqual(client.post(path, json={**data, "days": "1.5"}).status_code, 400)
            response = client.post(path, json=data)
            self.assertEqual(response.status_code, 200)
            lookup = client.get(f"/api/image/credits?user_id={self.user}").json()
            self.assertEqual(lookup["image_membership_expires_at"], response.json()["image_membership_expires_at"])

    def test_telegram_admin_flow(self):
        async def run():
            dp, bot = Dispatcher(), FakeBot()
            register_all_routers(dp)
            admin = {"id": 101, "is_bot": False, "first_name": "Admin"}
            msg = {"message_id": 1, "date": 0, "chat": {"id": 101, "type": "private"}}

            async def feed(n, *, callback=None, text=None):
                if callback:
                    payload = {"callback_query": {"id": str(n), "data": callback, "from": admin,
                                                  "chat_instance": "test", "message": {**msg, "text": "menu"}}}
                else:
                    payload = {"message": {**msg, "from": admin, "text": text}}
                await dp.feed_update(bot, Update.model_validate({"update_id": n, **payload}))

            try:
                with patch.object(image_credit_admin, "is_admin", return_value=True):
                    await feed(1, callback="admin:image_member_add")
                    await feed(2, text=f"{self.user} 15")
                    confirm = bot.messages[-1].reply_markup.inline_keyboard[0][0].callback_data
                    await asyncio.gather(feed(3, callback=confirm), feed(4, callback=confirm))
                    output = [msg.text for msg in bot.messages if "增加 15 天图片会员。" in msg.text]
                    self.assertEqual(len(output), 1)
                    self.assertIn(billing.credit_history(self.user)["image_membership_expires_at"], output[0])
            finally:
                await bot.session.close()
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
