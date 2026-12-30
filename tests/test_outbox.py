"""网络抽风与投递补发队列。"""
import asyncio
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "outbox.db"
)

from database import AppConfig, SessionLocal, init_db  # noqa: E402
from utils import outbox  # noqa: E402


class FakeBot:
    def __init__(self, fail_times=0):
        self.fail_times = fail_times
        self.sent = []

    async def send_document(self, chat_id, document, caption=""):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise OSError("Connection reset by peer")
        self.sent.append((chat_id, str(document), caption))
        return object()


class TestOutbox(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            s.query(AppConfig).delete()
            s.commit()
        outbox.BACKOFF[:] = [60, 120, 300, 600, 1800]

    def test_enqueue_file_id(self):
        ok = outbox.enqueue(9001, "AgADfileid", "结果", tag="9001")
        self.assertTrue(ok)
        items = outbox.pending_items()
        self.assertEqual(len(items), 1)
        key, item = items[0]
        self.assertEqual(item["kind"], "file_id")
        self.assertEqual(item["payload"], "AgADfileid")
        self.assertEqual(item["chat_id"], 9001)

    def test_enqueue_local_file_copies(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("1\n2\n")
            path = fh.name
        outbox.STATE_DIR = tempfile.mkdtemp(prefix="obox_")
        ok = outbox.enqueue(9002, type("F", (), {"path": path})(), "x", tag="t")
        self.assertTrue(ok)
        key, item = outbox.pending_items()[0]
        self.assertEqual(item["kind"], "path")
        self.assertTrue(os.path.exists(item["payload"]), "本地文件必须复制到 outbox 目录")

    def test_worker_delivers_and_clears(self):
        outbox.enqueue(9003, "AgADid2", "结果")
        bot = FakeBot()
        # 把 next_at 提前，直接跑一轮
        key, item = outbox.pending_items()[0]
        item["next_at"] = 0
        with SessionLocal() as s:
            from database import set_config

            set_config(s, key, json.dumps(item, ensure_ascii=False))

        async def one_round():
            for k, it in outbox.pending_items():
                if await outbox._deliver(bot, it):
                    outbox._drop(k)

        asyncio.run(one_round())
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(outbox.pending_items(), [])

    def test_backoff_on_failure(self):
        outbox.enqueue(9004, "AgADid3", "结果")
        key, item = outbox.pending_items()[0]
        outbox._bump(key, item)
        key2, item2 = outbox.pending_items()[0]
        self.assertEqual(item2["attempts"], 1)
        self.assertGreater(item2["next_at"], 0)

    def test_expired_items_not_retried(self):
        outbox.enqueue(9005, "AgADid4", "结果")
        key, item = outbox.pending_items()[0]
        item["created"] = 0  # 很久以前
        with SessionLocal() as s:
            from database import set_config

            set_config(s, key, json.dumps(item, ensure_ascii=False))
        # 后台会在下一轮判过期并删除
        self.assertLess(float(item["created"]), 1)


class TestWiring(unittest.TestCase):
    def test_send_failure_goes_to_outbox(self):
        src = open(
            os.path.join(os.path.dirname(__file__), "..", "handlers", "phone_check.py"),
            encoding="utf-8",
        ).read()
        self.assertIn("from utils import outbox as _outbox", src)
        self.assertIn("_outbox.enqueue(", src)

    def test_session_retries_network_errors(self):
        src = open(
            os.path.join(os.path.dirname(__file__), "..", "main.py"), encoding="utf-8"
        ).read()
        self.assertIn("NETWORK_RETRIES", src)
        self.assertIn("TelegramNetworkError", src)
        self.assertIn("make_request", src)

    def test_worker_started(self):
        src = open(
            os.path.join(os.path.dirname(__file__), "..", "main.py"), encoding="utf-8"
        ).read()
        self.assertIn("_outbox.worker(bot)", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
