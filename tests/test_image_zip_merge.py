"""ZIP merge order, collision handling and Telegram billing."""
import asyncio
import atexit
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TEMP = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TEMP.name) / 'merge.db').as_posix()}"
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")

from aiogram import Bot, Dispatcher
from aiogram.methods import SendMessage
from aiogram.types import Update

from database import SessionLocal, User, engine, init_db
from handlers import image_zip_merge as handler, register_all_routers
from services import image_zip_billing as billing, zip_merge

atexit.register(engine.dispose)
USER = 51127


def archive_bytes(entries):
    result = io.BytesIO()
    with ZipFile(result, "w") as archive:
        for name, value in entries:
            archive.writestr(name, value)
    return result.getvalue()


FIRST = [("album/", b""), ("album/photo.jpg", b"first"), ("notes.txt", b"notes")]
SECOND = [("Album/Photo.jpg", b"second"), ("notes.txt/img.png", b"third"), ("empty/", b"")]
EXPECTED = ["album/", "album/photo.jpg", "notes.txt", "album/Photo_2.jpg", "notes.txt_2/img.png", "empty/"]


class TestZipMerge(unittest.TestCase):
    def test_names_content_and_bounded_output(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "combined.zip"
            with zip_merge.BoundedOutput(path, 10000) as dst, ZipFile(dst, "w", ZIP_DEFLATED) as out:
                merger = zip_merge.ZipMerger(out, 10000)
                merger.append(io.BytesIO(archive_bytes(FIRST)))
                merger.append(io.BytesIO(archive_bytes(SECOND)))
                self.assertEqual(merger.files, 4)
            with ZipFile(path) as archive:
                self.assertEqual(archive.namelist(), EXPECTED)
                self.assertEqual(archive.read("album/photo.jpg"), b"first")
                self.assertEqual(archive.read("album/Photo_2.jpg"), b"second")
                self.assertEqual(archive.read("notes.txt_2/img.png"), b"third")
                self.assertIsNone(archive.testzip())
            with self.assertRaisesRegex(ValueError, "发送上限"):
                with zip_merge.BoundedOutput(Path(folder) / "limit.zip", 100) as dst, ZipFile(dst, "w") as out:
                    zip_merge.ZipMerger(out, 10000).append(io.BytesIO(archive_bytes([("large", b"x" * 200)])))
        self.assertEqual(handler._output_name("工作图片.ZIP"), "工作图片.zip")
        with self.assertRaises(ValueError):
            handler._output_name("CON.zip")

    def test_upload_order_custom_name_charges_once_and_refunds_bad_input(self):
        init_db()
        billing.account(USER, "", "Test")
        with SessionLocal.begin() as session:
            session.get(User, USER).image_zip_credits = 2
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(handler.settings, "TELEGRAM_LOCAL_API_URL", ""),
        ):
            with patch.object(handler, "get_workdir", side_effect=lambda _: tempfile.mkdtemp(dir=folder)):
                asyncio.run(self._dispatch())

    async def _dispatch(self):
        class FakeBot(Bot):
            def __init__(self):
                super().__init__("123456:TEST-TOKEN")
                self.messages, self.results, self.downloaded = [], [], []

            async def __call__(self, method, request_timeout=None):
                if isinstance(method, SendMessage):
                    self.messages.append(method)
                return True

            async def download(self, file, destination, **kwargs):
                self.downloaded.append(file)
                content = {"first": archive_bytes(FIRST), "second": archive_bytes(SECOND), "bad": b"Invalid ZIP"}[file]
                Path(destination).write_bytes(content)

            async def send_document(self, chat_id, document, **kwargs):
                with ZipFile(document.path) as archive:
                    self.results.append((document.filename, archive.namelist(), archive.read("album/Photo_2.jpg")))

        dp, bot = Dispatcher(), FakeBot()
        register_all_routers(dp)
        state = dp.fsm.get_context(bot=bot, chat_id=USER, user_id=USER)
        user = {"id": USER, "is_bot": False, "first_name": "Test"}

        async def feed(n, *, callback=None, text=None, file=None):
            body = {"message_id": n, "date": 0, "chat": {"id": USER, "type": "private"}}
            if callback:
                payload = {"callback_query": {"id": str(n), "from": user, "chat_instance": "1",
                                              "data": callback, "message": {**body, "text": "menu"}}}
            else:
                content = {"text": text} if text else {"document": {
                    "file_id": file, "file_unique_id": file, "file_name": f"{file}.zip", "file_size": 1000,
                }}
                payload = {"message": {**body, "from": user, **content}}
            await dp.feed_update(bot, Update.model_validate({"update_id": n, **payload}))

        try:
            await feed(1, callback="imgzip:merge:new")
            await feed(3, file="second")
            await feed(2, file="first")
            workdir = Path((await state.get_data())["workdir"])
            self.assertEqual(bot.downloaded, [])
            start = bot.messages[-1].reply_markup.inline_keyboard[0][0].callback_data
            await feed(4, callback=start)
            await asyncio.gather(feed(5, text="自定义结果.zip"), feed(6, text="重复提交.zip"))
            self.assertEqual(bot.downloaded, ["first", "second"])
            self.assertEqual(bot.results, [("自定义结果.zip", EXPECTED, b"second")])
            self.assertEqual(billing.access(USER)[0], 1)
            self.assertFalse(workdir.exists())
            self.assertEqual(billing.credit_history(USER, "use")["records"][0]["detail"], "ZIP 合并")

            await feed(7, callback="imgzip:merge:new")
            await feed(8, file="first")
            await feed(9, file="bad")
            start = bot.messages[-1].reply_markup.inline_keyboard[0][0].callback_data
            await feed(10, callback=start)
            await feed(11, callback=bot.messages[-1].reply_markup.inline_keyboard[0][0].callback_data)
            self.assertEqual(billing.access(USER)[0], 1)
            self.assertTrue(any("第 2 份 ZIP" in method.text for method in bot.messages))
            self.assertEqual(len(bot.results), 1)

            await feed(12, callback="imgzip:merge:new")
            await feed(13, file="first")
            await feed(14, file="second")
            await feed(15, callback=bot.messages[-1].reply_markup.inline_keyboard[0][0].callback_data)
            await feed(16, callback=bot.messages[-1].reply_markup.inline_keyboard[0][0].callback_data)
            self.assertEqual(bot.results[-1], ("first-合并.zip", EXPECTED, b"second"))
            self.assertEqual(billing.access(USER)[0], 0)
        finally:
            await bot.session.close()


if __name__ == "__main__":
    unittest.main()
