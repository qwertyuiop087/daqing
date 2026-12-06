"""🎬 使用教程：覆盖所有功能 + 动画播放顺序。"""
import asyncio
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "tut.db")
)

import handlers.tutorial as tut  # noqa: E402
from utils import tutorials  # noqa: E402
from utils.keyboards import main_menu_keyboard  # noqa: E402

MENU_FEATURES = [
    "split", "cut", "zip", "rename", "vcf", "dedup", "extract", "addcode",
    "classify", "phonecheck", "merge", "sort", "plate", "xlsx", "wash",
    "lottery", "membership", "buy",
]


class TestTutorialCatalog(unittest.TestCase):
    def test_every_menu_feature_has_tutorial(self):
        missing = [k for k in MENU_FEATURES if k not in tutorials.FEATURES]
        self.assertEqual(missing, [], f"这些功能还没有教程：{missing}")

    def test_each_tutorial_has_steps_and_intro(self):
        for key, feat in tutorials.FEATURES.items():
            self.assertTrue(feat.get("intro"), f"{key} 缺简介")
            steps = tutorials.steps(key)     # 已归一成三元组
            self.assertGreaterEqual(len(steps), 2, f"{key} 的演示太少")
            for who, text, delay in steps:
                self.assertIn(who, ("user", "bot", "tip"), key)
                self.assertTrue(str(text).strip(), key)
                self.assertGreaterEqual(float(delay), 0, key)

    def test_tutorial_entries_point_at_real_menu_callbacks(self):
        kb = main_menu_keyboard(is_admin=True)
        real = {b.callback_data for row in kb.inline_keyboard for b in row}
        for key, feat in tutorials.FEATURES.items():
            self.assertIn(feat["menu"], real, f"{key} 指向的菜单回调不存在")

    def test_menu_has_tutorial_button(self):
        kb = main_menu_keyboard(is_admin=False)
        datas = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertIn("menu:tutorial", datas)


class FakeBot:
    def __init__(self):
        self.messages = []
        self.actions = []

    async def send_message(self, chat_id, text, **kw):
        self.messages.append(text)
        return type("M", (), {"message_id": len(self.messages)})()

    async def send_chat_action(self, chat_id, action):
        self.actions.append(action)


class TestPlayback(unittest.TestCase):
    def setUp(self):
        tut.SPEED = 0.0     # 测试里不等

    def tearDown(self):
        tut.SPEED = 1.0

    def test_play_emits_bubbles_in_order(self):
        bot = FakeBot()
        asyncio.run(tut._play(bot, 1, "wash"))
        self.assertGreater(len(bot.messages), 3)
        self.assertIn("演示开始", bot.messages[0])
        self.assertIn("苹果 iMessage", "".join(bot.messages))
        self.assertTrue(any("你：" in m for m in bot.messages))
        self.assertTrue(any("机器人：" in m for m in bot.messages))
        self.assertIn("演示结束", bot.messages[-1])
        self.assertGreater(len(bot.actions), 0, "应该有打字动画")

    def test_tips_are_italic_not_bubbles(self):
        bot = FakeBot()
        asyncio.run(tut._play(bot, 1, "split"))
        tips = [m for m in bot.messages if m.startswith("💡")]
        self.assertTrue(tips, "split 教程应带一条提示")
        self.assertTrue(all("你：" not in t for t in tips))

    def test_unknown_key(self):
        bot = FakeBot()
        asyncio.run(tut._play(bot, 1, "nothing"))
        self.assertIn("找不到这个教程", bot.messages[0])

    def test_list_text_covers_all(self):
        text = tut._list_text()
        for feat in tutorials.FEATURES.values():
            self.assertIn(feat["title"], text)

    def test_play_kb_has_actions(self):
        data = [b.callback_data for row in tut._play_kb("wash").inline_keyboard for b in row]
        self.assertIn("tut:play:wash", data)
        self.assertIn("menu:wash", data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
