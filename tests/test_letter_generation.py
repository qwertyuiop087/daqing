"""Regression coverage for the Telegram letter generator."""
import asyncio
import atexit
import io
import json
import os
import sys
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TEMP = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TEMP.name) / 'letter.db').as_posix()}"
os.environ.pop("LETTER_SIGNING_CONFIG", None)

from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, SendMessage, SendPhoto
from aiogram.types import Update
from openpyxl import Workbook
from PIL import Image, ImageDraw

import letter_service as letters
from database import PaymentOrder, SessionLocal, User, engine, init_db
from handlers import register_all_routers
from handlers import image_letter
from services import image_zip_billing as billing, letter_payment
from utils.file_sessions import FileSessionCleanup

atexit.register(engine.dispose)
USER = 10187
CARD = "0123456789012345678"
ID = "12345619900101123X"
PHONE = "13800000001"
HEADER = ["银行卡", "姓名", "身份证", "金额", "手机号"]
DATE = "2026 年 12 月 29 日"
ROW = {"银行卡号": CARD, "姓名": "合成测试", "身份证号": ID, "借款本金": "3150.70", "手机号": PHONE}


class TestLetterData(unittest.TestCase):
    def test_100000_row_upload_and_20_mb_guard(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "list.txt"
            row = f"{CARD} 合成测试 {ID} 3150.70 {PHONE}\n"
            with path.open("w", encoding="utf-8") as out:
                out.write(" ".join(HEADER) + "\n")
                for _ in range(100_000):
                    out.write(row)
            rows = letters.load_upload_rows(path)
            self.assertEqual((len(rows), rows[-1]), (100_000, ROW))
            with path.open("a", encoding="utf-8") as out:
                out.write(row)
            with self.assertRaisesRegex(ValueError, "100,000|100000"):
                letters.load_upload_rows(path)
            with path.open("ab") as out:
                out.truncate(20 * 1024**2 + 1)
            with self.assertRaisesRegex(ValueError, "20 MB"):
                letters.load_upload_rows(path)

    def test_parts_match_global_order_and_size(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            tpl = letters.scan_templates()[0]
            second = {**ROW, "姓名": "第二行", "手机号": "13800000002"}
            first_zip, _ = letters.generate_zip([ROW], tpl, folder, "测试机构", DATE, [], dpi=110)
            limit = first_zip.stat().st_size + 4000
            first_zip.unlink()
            parts = letters.iter_letter_parts(iter((ROW, second)), 2, tpl, folder, "测试机构", DATE, [],
                                               dpi=110, max_output=limit, order="phone_first")
            for number, row in enumerate((ROW, second), 1):
                part = next(parts)
                self.assertEqual((part.first, part.last), (number, number))
                self.assertLessEqual(part.path.stat().st_size, limit)
                self.assertEqual(list(folder.glob("*.zip")), [part.path])
                with ZipFile(part.path) as archive:
                    self.assertEqual(len(archive.namelist()), 1)
                    self.assertTrue(archive.namelist()[0].startswith(f"{number}_"))
                self.assertEqual(part.roster, f"{row['手机号']}\t{row['姓名']}\n".encode())
                part.path.unlink()
            self.assertIsNone(next(parts, None))

    def test_text_identifiers_and_xlsx_numeric_rejection(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            path = folder / "list.xlsx"
            book = Workbook()
            book.active.append(HEADER)
            book.active.append([CARD, ROW["姓名"], ID, 3150.70, int(PHONE)])
            book.save(path)
            row, = letters.load_upload_rows(path)
            self.assertEqual((row["银行卡号"], row["身份证号"]), (CARD, ID))
            book.active["A2"] = int(CARD)
            book.save(path)
            with self.assertRaisesRegex(ValueError, "第 2 行.*文本") as error:
                letters.load_upload_rows(path)
            self.assertNotIn(CARD, str(error.exception))

            txt = folder / "list.txt"
            txt.write_text(f"{CARD} 合成测试 {ID} 3,150.70 {PHONE}", encoding="utf-16")
            self.assertEqual(letters.load_upload_rows(txt), [ROW])
            invalid = "1234561990010112345"
            txt.write_text("\t".join(HEADER) + f"\n{CARD}\t合成测试\t{invalid}\t3150.70\t{PHONE}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "身份证号格式不对") as error:
                letters.load_upload_rows(txt)
            self.assertNotIn(invalid, str(error.exception))
            txt.write_text(f"123456199001011234 合成测试 123456198001011234 3150.70 {PHONE}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "无法唯一识别"):
                letters.load_upload_rows(txt)

    def test_styles_roster_and_size_cap(self):
        templates = letters.scan_templates()
        self.assertEqual(len(templates), 4)
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            for template in templates:
                result, _ = letters.generate_zip([ROW, ROW], template, folder, "测试机构" * 24, DATE, [],
                                                 order="phone_first")
                self.assertIn("律师函", result.name)
                with ZipFile(result) as archive:
                    self.assertTrue(archive.namelist()[0].startswith("1_"))
                    self.assertTrue(archive.namelist()[1].startswith("2_"))
                    self.assertFalse(any(name.endswith(".txt") for name in archive.namelist()))
                    with Image.open(io.BytesIO(archive.read(archive.namelist()[0]))) as png:
                        png.verify()
                result.unlink()
            with self.assertRaisesRegex(ValueError, "超出发送大小"):
                letters.generate_zip([ROW], templates[0], folder, "测试机构", DATE, [], dpi=110, max_output=1000)
            self.assertFalse(list(folder.glob("*.zip")))

    def test_signing_stays_scoped_with_user_entered_contact_urls(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            config = folder / "signing.json"
            stamp = Image.new("RGBA", (160, 160))
            ImageDraw.Draw(stamp).rectangle((20, 20, 140, 140), outline=(225, 0, 180, 255), width=12)
            stamp.save(folder / "local.png")
            config.write_text(json.dumps({
                "issuer": "合成出具单位", "creditor": "合成委托人", "allowed_user_ids": [USER],
                "seal_png": "local.png",
            }, ensure_ascii=False), encoding="utf-8")
            with patch.dict(os.environ, LETTER_SIGNING_CONFIG=str(config)):
                tpl = letters.scan_templates()[0]
                signed, summary = letters.generate_zip([ROW], tpl, folder, "合成委托人", DATE,
                                                       ["example.org/contact"], user_id=USER, dpi=110)
                self.assertIn("律师函", summary)
                with ZipFile(signed) as archive:
                    png = Image.open(io.BytesIO(archive.read(archive.namelist()[0])))
                    colors = {color for _, color in png.getcolors(maxcolors=png.width * png.height)}
                    self.assertIn((225, 0, 180), colors)
                draft, summary = letters.generate_zip([ROW], tpl, folder, "合成委托人", DATE, [],
                                                      user_id=USER + 1, dpi=110)
                self.assertIn("律师函", draft.name)
                self.assertEqual(letters.validate_contact_urls(["example.org/contact", "https://example.net"]),
                                 ["https://example.org/contact", "https://example.net"])
                other, _ = letters.generate_zip([ROW], tpl, folder, "其它机构", DATE, ["example.org/contact"],
                                                user_id=USER, dpi=110)
                self.assertIn("律师函", other.name)
                for fallback in (draft, other):
                    with ZipFile(fallback) as archive:
                        png = Image.open(io.BytesIO(archive.read(archive.namelist()[0])))
                        colors = {color for _, color in png.getcolors(maxcolors=png.width * png.height)}
                        self.assertNotIn((225, 0, 180), colors)
                self.assertEqual(letters.validate_contact_urls(["not-a-url"]), ["not-a-url"])
                self.assertEqual(letters.validate_contact_urls(["测试.com"]), ["测试.com"])


class FakeBot(Bot):
    def __init__(self):
        super().__init__("123456:TEST-TOKEN")
        self.messages, self.documents, self.rosters, self.photos = [], [], [], []
        self.downloads = 0
        self.fail = False

    async def __call__(self, method, request_timeout=None):
        if isinstance(method, SendMessage):
            self.messages.append(method)
        elif isinstance(method, SendPhoto):
            self.photos.append(method)
        elif isinstance(method, AnswerCallbackQuery):
            await asyncio.sleep(.01)
        return True

    async def download(self, document, destination=None, **kwargs):
        self.downloads += 1
        row = f"{CARD},合成测试,{ID},3150.70,{PHONE}\n"
        Path(destination).write_text(",".join(HEADER) + "\n" + row * 2, encoding="utf-8")

    async def send_document(self, chat_id, document, **kwargs):
        if self.fail:
            raise TimeoutError("test timeout")
        path = Path(document.path)
        if path.suffix.lower() == ".zip":
            with ZipFile(path) as archive:
                self.documents.append((chat_id, archive.namelist()))
        elif path.suffix.lower() == ".txt":
            self.rosters.append((chat_id, path.read_text(encoding="utf-8")))


class TestLetterDispatcher(unittest.TestCase):
    def test_long_running_credit_is_not_reclaimed_while_active(self):
        init_db()
        user_id = USER + 10
        billing.account(user_id, "", "Test")
        with SessionLocal.begin() as session:
            session.get(User, user_id).image_zip_credits = 1
        key = billing.reserve_processing(user_id, "letter")
        billing.track_active_use(key)
        try:
            with patch.object(billing.time, "time", return_value=time.time() + 3 * 3600):
                self.assertEqual(billing.refund_abandoned_uses(), 0)
            self.assertEqual(billing.access(user_id)[0], 0)
            self.assertTrue(billing.settle_use(key, True))
            self.assertEqual(billing.credit_history(user_id, "use")["records"][0]["detail"], "定制图")
        finally:
            billing.release_active_use(key)

    def test_letter_price_and_paid_ticket(self):
        init_db()
        user_id = USER + 20
        self.assertEqual(letter_payment.save_price("25"), Decimal("25.00"))
        self.assertEqual(letter_payment.get_price(), Decimal("25.00"))
        self.assertFalse(letter_payment.has_ticket(user_id))
        with SessionLocal.begin() as session:
            session.add(PaymentOrder(order_id="letterpay_" + "a" * 24, user_id=user_id, days=0,
                                     amount="25.00", coin="usdt", status="paid"))
        self.assertTrue(letter_payment.has_ticket(user_id))
        ticket = letter_payment.reserve_ticket(user_id)
        self.assertEqual(ticket, "letterpay_" + "a" * 24)
        self.assertFalse(letter_payment.has_ticket(user_id))
        self.assertTrue(letter_payment.settle_ticket(ticket, False))
        self.assertTrue(letter_payment.has_ticket(user_id))
        self.assertEqual(letter_payment.save_price("0"), Decimal("0.00"))
        self.assertEqual(letter_payment.get_price(), Decimal("0.00"))
        with self.assertRaises(ValueError):
            letter_payment.parse_price("-1")
        with self.assertRaises(ValueError):
            letter_payment.parse_price("25.001")

    def test_duplicate_clicks_and_send_timeout(self):
        init_db()
        letter_payment.save_price("0")
        billing.account(USER, "", "Test")
        with tempfile.TemporaryDirectory() as folder:
            sample, _ = letters.generate_zip([ROW], letters.scan_templates()[0], folder,
                                             "测试 & 合成 <机构>", DATE, ["cuoluoyu.com"], dpi=110)
            limit = sample.stat().st_size + 4000
            with (patch.object(image_letter, "get_workdir", side_effect=lambda _: tempfile.mkdtemp(dir=folder)),
                  patch.object(image_letter, "LETTER_DPI", 110),
                  patch.object(letters, "MAX_ZIP_OUTPUT", limit),
                  patch.object(image_letter.settings, "TELEGRAM_LOCAL_API_URL", "")):
                asyncio.run(self._dispatch())

    async def _dispatch(self):
        bot, dp = FakeBot(), Dispatcher()
        dp.update.outer_middleware(FileSessionCleanup(dp.fsm.storage, 7200, bot=bot))
        register_all_routers(dp)
        state = dp.fsm.get_context(bot=bot, chat_id=USER, user_id=USER)
        user = {"id": USER, "is_bot": False, "first_name": "Test"}

        async def feed(n, *, data=None, text=None, group=False, size=20 * 1024**2):
            body = {"message_id": n, "date": 0,
                    "chat": {"id": -10001 if group else USER, "type": "group" if group else "private"}}
            if data is not None:
                payload = {"callback_query": {"id": str(n), "from": user, "chat_instance": "1", "data": data,
                                              "message": {**body, "text": "menu"}}}
            else:
                content = ({"text": text} if text is not None else
                           {"document": {"file_id": "csv", "file_unique_id": "csv", "file_name": "data.csv",
                                         "file_size": size}})
                payload = {"message": {**body, "from": user, **content}}
            await dp.feed_update(bot, Update.model_validate({"update_id": n, **payload}))

        async def prepare(n):
            await feed(n, data="imgzip:letter:new")
            self.assertIn("定制图", bot.messages[-1].text)
            self.assertIn("100,000 条", bot.messages[-1].text)
            previous_downloads = bot.downloads
            await feed(n + 500, size=20 * 1024**2 + 1)
            self.assertEqual(bot.downloads, previous_downloads)
            await feed(n + 1)
            workdir = Path((await state.get_data())["workdir"])
            self.assertFalse((workdir / "upload.csv").exists())
            self.assertEqual(Path(bot.photos[-1].photo.path).name, "overview.jpg")
            template = bot.photos[-1].reply_markup.inline_keyboard[0][0].callback_data
            await feed(n + 2, data=template)
            preview = bot.photos[-1]
            self.assertEqual(Path(preview.photo.path).name, "classic.jpg")
            _use, back, _cancel = [row[0].callback_data for row in preview.reply_markup.inline_keyboard]
            await feed(n + 200, data=back)
            self.assertEqual(Path(bot.photos[-1].photo.path).name, "overview.jpg")
            before = len(bot.photos)
            await feed(n + 201, data=template)
            self.assertEqual(len(bot.photos), before)
            await feed(n + 202, data=bot.photos[-1].reply_markup.inline_keyboard[0][0].callback_data)
            await feed(n + 203, data=bot.photos[-1].reply_markup.inline_keyboard[0][0].callback_data)
            await feed(n + 3, text="测试 & 合成 <机构>")
            self.assertIsNone(bot.messages[-1].parse_mode)
            await feed(n + 4, text="2026-12-29")
            await feed(n + 5, text="cuoluoyu.com")
            self.assertEqual((await state.get_data())["urls"], ["https://cuoluoyu.com"])
            return workdir, bot.messages[-1].reply_markup.inline_keyboard[0][0].callback_data

        try:
            await feed(1, data="imgzip:letter:new", group=True)
            await feed(100, group=True)
            self.assertEqual(bot.downloads, 0)
            workdir, choice = await prepare(2)
            await asyncio.gather(feed(8, data=choice), feed(9, data=choice))
            await feed(10, text="测试批次")
            self.assertEqual(len(bot.documents), 2)
            self.assertTrue(all(len(names) == 1 and names[0].endswith(".png") for _, names in bot.documents))
            self.assertEqual(bot.rosters, [(USER, f"合成测试\t{PHONE}\n")] * 2)
            self.assertFalse(workdir.exists())
            workdir, choice = await prepare(11)
            bot.fail = True
            await feed(16, data=choice)
            await feed(17, text="默认")
            self.assertFalse(workdir.exists())
            self.assertTrue(any("发送结果未确认" in method.text for method in bot.messages))
        finally:
            await bot.session.close()


if __name__ == "__main__":
    unittest.main()
