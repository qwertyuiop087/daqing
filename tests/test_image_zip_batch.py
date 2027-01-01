"""Picture ZIP partitioning, Telegram routing and usage settlement."""
import asyncio
import atexit
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TEMP = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TEMP.name) / 'test.db').as_posix()}"

from aiogram import Bot, Dispatcher
from aiogram.methods import SendMessage
from aiogram.types import Update

from database import SessionLocal, User, engine, init_db
from handlers import register_all_routers
from handlers import image_zip_split as handler
from services import image_zip_billing as billing, image_zip_split as split

atexit.register(engine.dispose)
NAMES = ("003_第三.png", "001_第一.png", "002_第二.png")


def make_source(path):
    with ZipFile(path, "w") as archive:
        for name in NAMES:
            archive.writestr(name, b"a" * 600)
        archive.writestr("说明.txt", b"skip this")


class FakeBot(Bot):
    def __init__(self, source):
        super().__init__("123456:TEST-TOKEN")
        self.source = source
        self.messages = []
        self.sent = []
        self.fail_part = None
        self.gets = 0

    async def __call__(self, method, request_timeout=None):
        if isinstance(method, SendMessage):
            self.messages.append(method)
        return True

    async def get_file(self, file_id, request_timeout=None):
        self.gets += 1
        return SimpleNamespace(file_path=str(self.source))

    async def send_document(self, chat_id, document, **kwargs):
        if self.fail_part == len(self.sent) + 1:
            raise TimeoutError("simulated")
        with ZipFile(io.BytesIO(Path(document.path).read_bytes())) as archive:
            self.sent.append((document.filename, archive.namelist()))


class ImageBatchTests(unittest.TestCase):
    def test_limits_and_exact_stored_zip_size(self):
        with tempfile.TemporaryDirectory() as folder:
            source, output = Path(folder) / "source.zip", Path(folder) / "out.zip"
            make_source(source)
            with ZipFile(source) as archive:
                images, ranges = split.plan_batches(archive, 3000, 3000, count=2)
                self.assertEqual(ranges, [(0, 2), (2, 3)])
                self.assertEqual([name for name, _ in images], list(NAMES))
                _, ranges = split.plan_batches(archive, 3000, 3000, size=1024)
                self.assertEqual(ranges, [(0, 1), (1, 2), (2, 3)])
                split.write_image_archive(archive, images[:1], output, 1024, stored=True)
                exact = output.stat().st_size
                _, ranges = split.plan_batches(archive, 3000, exact, count=100)
                self.assertEqual(ranges, [(0, 1), (1, 2), (2, 3)])
                with self.assertRaisesRegex(ValueError, "第 1 张"):
                    split.plan_batches(archive, 3000, exact - 1, count=1)
            with ZipFile(output) as archive:
                self.assertEqual(archive.namelist(), [NAMES[0]])
                self.assertEqual(archive.read(NAMES[0]), b"a" * 600)

    def test_telegram_batch_menu_large_limit_charge_and_refund(self):
        init_db()
        user_id = 44101
        billing.account(user_id, "", "Image user")
        with SessionLocal.begin() as session:
            session.get(User, user_id).image_zip_credits = 2
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "original.zip"
            make_source(source)
            with (
                patch.object(handler.settings, "TELEGRAM_LOCAL_API_URL", "http://local"),
                patch.object(handler, "get_workdir", side_effect=lambda uid: tempfile.mkdtemp(dir=folder)),
            ):
                asyncio.run(self._dispatch(source, user_id))

    async def _dispatch(self, source, user_id):
        dp, bot = Dispatcher(), FakeBot(source)
        register_all_routers(dp)
        state = dp.fsm.get_context(bot=bot, chat_id=user_id, user_id=user_id)
        chat = {"id": user_id, "type": "private"}
        user = {"id": user_id, "is_bot": False, "first_name": "User"}

        async def feed(n, *, text=None, callback=None, size=None):
            body = {"message_id": n, "date": 0, "chat": chat}
            if callback:
                payload = {"callback_query": {"id": str(n), "from": user, "chat_instance": "1",
                                              "data": callback, "message": {**body, "text": "menu"}}}
            else:
                body["from"] = user
                if text:
                    body["text"] = text
                else:
                    body["document"] = {"file_id": "zip", "file_unique_id": "zip", "file_name": "example.zip",
                                        "file_size": size}
                payload = {"message": body}
            await dp.feed_update(bot, Update.model_validate({"update_id": n, **payload}))

        def find_button(label):
            rows = bot.messages[-1].reply_markup.inline_keyboard
            return next(btn.callback_data for row in rows for btn in row if btn.text == label)

        try:
            await feed(1, callback="imgzip:mode:batch")
            await feed(2, size=2**31 + 1)
            self.assertEqual(bot.gets, 0)
            await feed(3, size=2**31)
            self.assertEqual(bot.gets, 1)
            workdir = Path((await state.get_data())["workdir"])
            await feed(4, callback=find_button("按大小分包"))
            await feed(5, callback=find_button("切回按张数分包"))
            await feed(6, callback=find_button("按大小分包"))
            await feed(7, callback=find_button("自定义大小"))
            bot.fail_part = 2
            await feed(8, text="1 KB")
            self.assertEqual(billing.account(user_id)[0], 2)
            self.assertEqual(len(bot.sent), 1)
            self.assertTrue(workdir.exists())
            self.assertFalse((workdir / "image-part.zip").exists())
            bot.fail_part = None
            bot.sent.clear()
            await feed(9, text="1 KB")
            self.assertEqual(billing.account(user_id)[0], 1)
            self.assertEqual([names for _, names in bot.sent], [[name] for name in NAMES])
            self.assertTrue(all(filename.endswith("-1张.zip") for filename, _ in bot.sent))
            self.assertFalse(workdir.exists())
            record, = billing.credit_history(user_id, "use")["records"]
            self.assertEqual(record["detail"], "图片 ZIP 分包")
        finally:
            await bot.session.close()


if __name__ == "__main__":
    unittest.main()
