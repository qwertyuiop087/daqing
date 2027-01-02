"""Flood-control errors are retried with Telegram's advertised delay."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import SendMessage

from utils.telegram_retry import retry_after_seconds


METHOD = SendMessage(chat_id=1, text="test")


class TelegramRetryTests(unittest.TestCase):
    def test_retry_after_exception(self):
        exc = TelegramRetryAfter(METHOD, "Too Many Requests", 8)
        self.assertEqual(retry_after_seconds(exc), 8)

    def test_bad_request_flood_message(self):
        exc = TelegramBadRequest(METHOD, "Bad Request: too Many Requests: retry after 8")
        self.assertEqual(retry_after_seconds(exc), 8)

    def test_non_flood_bad_request(self):
        exc = TelegramBadRequest(METHOD, "Bad Request: chat not found")
        self.assertIsNone(retry_after_seconds(exc))


if __name__ == "__main__":
    unittest.main()
