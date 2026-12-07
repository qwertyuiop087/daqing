"""撞库查库性能与进度回调的回归。

线上问题：15 万号撞库，进度条卡在「0% / 已处理 0 / 已用 28 秒」。
根因：lookup 每 500 个号码打一条 SQL，50,000 个=100 次往返；
跨区/繁忙的 Postgres 每次往返几百毫秒，第一批就能耗掉半分钟，
而进度只在「5 万一批」结束时更新，所以看起来完全没动。
"""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "perf.db"
)

from database import (  # noqa: E402
    SessionLocal,
    bulk_add_phone_profiles,
    init_db,
    lookup_phone_profiles,
)

import handlers.wash as wash  # noqa: E402


class TestLookupProgress(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            data = [(f"136{i:08d}", "苹果" if i % 3 else "安卓") for i in range(10_000)]
            bulk_add_phone_profiles(s, data)
        self.phones = [f"136{i:08d}" for i in range(10_000)] + ["13000000000"]

    def test_callback_fires_repeatedly(self):
        seen: list[int] = []
        with SessionLocal() as s:
            res = lookup_phone_profiles(s, self.phones, on_progress=lambda d, t: seen.append(d))
        self.assertGreaterEqual(len(seen), 5, "必须多次回报进度，否则进度条会卡住")
        self.assertEqual(seen[-1], len(self.phones))
        self.assertLessEqual(seen, sorted(seen), "进度必须单调递增")
        self.assertEqual(len(res), 10_000)

    def test_chunk_is_large_enough(self):
        """每批不能太小：10,000 号最多 14 次查询（旧实现 500 一批要 20 次）。"""
        calls = {"n": 0}
        with SessionLocal() as s:
            real_execute = s.execute

            def counting(*a, **kw):
                calls["n"] += 1
                return real_execute(*a, **kw)

            s.execute = counting  # type: ignore[method-assign]
            lookup_phone_profiles(s, self.phones)
        self.assertLessEqual(calls["n"], 14, f"查询次数过多：{calls['n']}")

    def test_collision_lookup_reports_stage(self):
        prog: dict = {}
        wash._collision_lookup(["13600000000"], prog)
        self.assertEqual(prog["stage"], "查询本地号码库")
        self.assertEqual(prog["total"], 1)
        self.assertEqual(prog["done"], 1)


class TestProgressText(unittest.TestCase):
    def test_shows_decimal_percent_when_below_one(self):
        text = wash._collision_progress_text(
            {"start": time.time() - 5, "stage": "查询本地号码库", "done": 300, "total": 153940}
        )
        self.assertIn("0.2%", text)

    def test_shows_speed_and_eta(self):
        text = wash._collision_progress_text(
            {"start": time.time() - 10, "stage": "查询本地号码库", "done": 50_000, "total": 153_940}
        )
        self.assertIn("速度", text)
        self.assertIn("预计还需", text)

    def test_zero_progress_still_has_hint(self):
        text = wash._collision_progress_text(
            {"start": time.time() - 28, "stage": "查询本地号码库", "done": 0, "total": 153_940}
        )
        self.assertIn("请不要重复点击", text)
        self.assertIn("0.0%", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
