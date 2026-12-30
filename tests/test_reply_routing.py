"""空号检测回传仅接受授权小号及已登记的检测任务。"""
import asyncio
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
_TMP = tempfile.mkdtemp(prefix="phone_reply_")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/test.db"

from database import SessionLocal, get_config, init_db, set_config
from handlers.phone_check import PhoneCheckResultFilter, phone_check_reply


def test_routes_only_known_phone_check_results():
    init_db()
    with SessionLocal() as session:
        set_config(session, "alt_user_id", "100")
        set_config(session, "wash_code:OLD789a", "200:1234")
        set_config(session, "phone_check_code:ABC123d", "200:1234")

    async def run():
        check = PhoneCheckResultFilter()
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=300),
            document=SimpleNamespace(file_name="ABC123d_号码检测-活跃号.txt", file_id="result-id"),
            caption=None,
        )
        assert await check(message) is False
        message.from_user.id = 100
        result = await check(message)
        assert result == {"code": "ABC123d", "task": "200:1234"}
        bot = SimpleNamespace(send_document=AsyncMock())
        await phone_check_reply(message, bot, **result)
        assert bot.send_document.call_args.kwargs["chat_id"] == 200
        with SessionLocal() as session:
            assert get_config(session, "phone_check_code:ABC123d") == "200:1234:done"
        message.document.file_name = "OLD789a_号码检测-活跃号.txt"
        assert await check(message) is False

    asyncio.run(run())
