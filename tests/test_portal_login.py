"""网页版登录 + 控制台的回归。"""
import asyncio
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
_DB = os.path.join(tempfile.mkdtemp(), "portal.db")
os.environ["DATABASE_URL"] = "sqlite:///" + _DB

import webapp  # noqa: E402
from database import SessionLocal, User, init_db  # noqa: E402
from utils import web_login  # noqa: E402

UID = 8253614014


class TestWebLogin(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            s.query(User).delete()
            s.commit()
            s.add(User(id=UID, username="chaopiaol588", first_name="斯文人", wash_balance=100.0))
            s.commit()

    def test_code_roundtrip(self):
        with SessionLocal() as s:
            code, ttl = web_login.issue_code(s, UID)
            self.assertEqual(len(code), 6)
            self.assertTrue(ttl > 0)
            self.assertEqual(web_login.redeem_code(s, code), UID)

    def test_code_single_use(self):
        with SessionLocal() as s:
            code, _ = web_login.issue_code(s, UID)
            self.assertEqual(web_login.redeem_code(s, code), UID)
            self.assertIsNone(web_login.redeem_code(s, code))

    def test_code_reuse_within_window(self):
        """10 分钟内重复 /登录 复用同一个码，不刷屏。"""
        with SessionLocal() as s:
            c1, _ = web_login.issue_code(s, UID)
            c2, _ = web_login.issue_code(s, UID)
        self.assertEqual(c1, c2)

    def test_bad_code(self):
        with SessionLocal() as s:
            self.assertIsNone(web_login.redeem_code(s, "abc"))
            self.assertIsNone(web_login.redeem_code(s, "000000"))

    def test_session_signature(self):
        secret = b"s" * 32
        tok = web_login.make_session(secret, UID)
        self.assertEqual(web_login.check_session(secret, tok), UID)
        self.assertIsNone(web_login.check_session(secret, tok[:-1] + "x"))
        self.assertIsNone(web_login.check_session(b"o" * 32, tok))
        self.assertIsNone(web_login.check_session(secret, None))

    def test_expired_session_rejected(self):
        secret = b"s" * 32
        tok = web_login.make_session(secret, UID, ttl=-5)
        self.assertIsNone(web_login.check_session(secret, tok))


class _Req:
    """够用的假 request：只要 cookies 和 json()。"""

    def __init__(self, cookies=None, payload=None):
        self.cookies = cookies or {}
        self._payload = payload or {}
        self.headers = {}

    async def json(self):
        return self._payload


class TestPortalApi(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            s.query(User).delete()
            s.commit()
            s.add(User(id=UID, username="chaopiaol588", first_name="斯文人", wash_balance=50.0))
            s.commit()

    def test_me_requires_login(self):
        from aiohttp import web

        with self.assertRaises(web.HTTPUnauthorized):
            asyncio.run(webapp.portal_me(_Req()))

    def test_me_returns_balance(self):
        token = web_login.make_session(webapp._secret(), UID)
        resp = asyncio.run(webapp.portal_me(_Req({webapp.PORTAL_COOKIE: token})))
        data = json.loads(resp.text)
        self.assertTrue(data["ok"])
        self.assertEqual(data["user"]["id"], UID)
        self.assertAlmostEqual(data["user"]["balance"], 50.0)

    def test_login_sets_cookie(self):
        with SessionLocal() as s:
            code, _ = web_login.issue_code(s, UID)
        resp = asyncio.run(webapp.portal_login(_Req(payload={"code": code})))
        self.assertEqual(json.loads(resp.text)["ok"], True)
        cookie = resp.cookies[webapp.PORTAL_COOKIE]
        self.assertEqual(
            web_login.check_session(webapp._secret(), cookie.value), UID
        )

    def test_login_rejects_wrong_code(self):
        resp = asyncio.run(webapp.portal_login(_Req(payload={"code": "999999"})))
        self.assertEqual(resp.status, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
