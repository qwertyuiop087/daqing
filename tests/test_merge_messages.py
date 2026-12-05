"""「用消息合并」回归：一条条发文字 → 合成一个 txt。

不需要真的跑 Telegram：直接调 _do_merge 的逻辑路径用 state 假对象验证。
"""
import asyncio
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "mg.db")
)

import handlers.merge as m  # noqa: E402
from database import init_db  # noqa: E402


class FakeState:
    def __init__(self, data=None):
        self.data = dict(data or {})
        self.state = None

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kw):
        self.data.update(kw)

    async def set_state(self, s):
        self.state = s

    async def clear(self):
        self.data.clear()


class FakeMessage:
    def __init__(self, text="", user_id=123):
        self.text = text
        self.answers = []
        self.docs = []
        self.from_user = type("U", (), {"id": user_id})()
        self.chat = type("C", (), {"id": user_id})()

    async def answer(self, text, **kw):
        self.answers.append(text)
        return self

    async def answer_document(self, doc, **kw):
        self.docs.append(getattr(doc, "filename", "?"))
        return self

    async def edit_text(self, text, **kw):
        self.answers.append(text)
        return self


class FakeBot:
    """只记录 edit_message_text，验证进度是就地更新而不是新发消息。"""

    def __init__(self):
        self.edits = []

    async def edit_message_text(self, chat_id, message_id, text, **kw):
        self.edits.append((message_id, text))
        return True


class FakeCq:
    def __init__(self, message, data=""):
        self.message = message
        self.data = data
        self.from_user = message.from_user
        self.answers = []

    async def answer(self, text=None, **kw):
        self.answers.append(text)


class TestMergeByMessages(unittest.TestCase):
    def setUp(self):
        init_db()
        self.workdir = tempfile.mkdtemp()

    def _state(self):
        return FakeState({"workdir": self.workdir, "messages": [], "msg_chars": 0, "files": []})

    def test_collect_accumulates(self):
        state = self._state()

        async def flow():
            bot = FakeBot()
            for t in ("第一行", "第二行", "第三行"):
                await m.merge_msgs_collect(FakeMessage(t), state, bot)
            return await state.get_data()

        data = asyncio.run(flow())
        self.assertEqual(data["messages"], ["第一行", "第二行", "第三行"])
        self.assertEqual(len(data["messages"]), 3)

    def test_collect_keeps_blank_lines(self):
        state = self._state()

        async def flow():
            bot = FakeBot()
            await m.merge_msgs_collect(FakeMessage("a"), state, bot)
            await m.merge_msgs_collect(FakeMessage(""), state, bot)
            await m.merge_msgs_collect(FakeMessage("b"), state, bot)
            return await state.get_data()

        data = asyncio.run(flow())
        self.assertEqual(data["messages"], ["a", "", "b"])

    def test_merge_writes_txt(self):
        state = self._state()
        state.data["messages"] = ["13800000001", "13800000002", "13800000003"]
        msg = FakeMessage()

        # cleanup_state 会顺手删掉工作目录，这里先屏蔽它，好在测试里读文件内容
        orig_cleanup = m.cleanup_state

        async def _noop(_state):
            return None

        m.cleanup_state = _noop
        try:
            asyncio.run(m._do_merge(msg, state, filename="消息合并.txt"))
        finally:
            m.cleanup_state = orig_cleanup

        path = os.path.join(self.workdir, "out", "消息合并.txt")
        self.assertTrue(os.path.exists(path), "必须真的生成 txt")
        with open(path, encoding="utf-8") as fh:
            content = fh.read()
        self.assertEqual(
            content, "13800000001\n13800000002\n13800000003"
        )
        self.assertEqual(msg.docs, ["消息合并.txt"])
        self.assertIn("3 条", "".join(msg.answers))

    def test_done_without_messages_is_rejected(self):
        state = self._state()
        cq = FakeCq(FakeMessage())

        asyncio.run(m.merge_msgs_done(cq, state))
        self.assertTrue(any("还没收到内容" in (a or "") for a in cq.answers))

    def test_reset_clears(self):
        state = self._state()
        state.data["messages"] = ["x"]
        cq = FakeCq(FakeMessage())
        asyncio.run(m.merge_msgs_reset(cq, state))
        self.assertEqual(state.data["messages"], [])

    def test_file_mode_still_needs_two(self):
        state = self._state()
        state.data["files"] = [("a.txt", "/tmp/a.txt")]
        msg = FakeMessage()

        async def flow():
            await m._ask_merge_filename(msg, state)

        asyncio.run(flow())
        self.assertTrue(any("至少需要 2 个文件" in a for a in msg.answers))

    def test_buttons_exist(self):
        data = [b.callback_data for row in m._merge_msg_kb().inline_keyboard for b in row]
        self.assertIn("merge:msgs:done", data)
        self.assertIn("merge:msgs:reset", data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
