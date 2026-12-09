"""超时退款回归：同一任务只能退一次，且退款/删记录在同一事务。

运行：python tests/test_wash_refund.py
"""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

_TMP = tempfile.mkdtemp(prefix="refund_")
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_TMP, 't.db')}"
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")

from sqlalchemy import select  # noqa: E402

from database import (  # noqa: E402
    AppConfig,
    SessionLocal,
    WashOrder,
    WASH_PENDING_TTL_SECONDS,
    get_config,
    get_or_create_user,
    get_wash_balance,
    get_washed_breakdown,
    init_db,
    set_config,
)


class TestRefundIdempotent(unittest.TestCase):
    def setUp(self):
        init_db()
        self.uid = 770001
        self.code = "Rfd0001"
        self.cost = 10.0
        # 余额先扣掉（模拟提交时预扣）
        with SessionLocal() as s:
            # 每个用例都从干净状态开始：清掉这个用户的历史流水与退款请求
            s.query(WashOrder).filter(WashOrder.user_id == self.uid).delete()
            for row in list(
                s.scalars(
                    select(AppConfig).where(
                        AppConfig.key.like("wash_refund_req:%")
                    )
                )
            ):
                s.delete(row)
            s.commit()
            user = get_or_create_user(s, self.uid)
            # 模拟「提交时已经预扣光」：余额归零，之后退款才是 +cost
            user.wash_balance = 0.0
            s.commit()
            old_ts = int(time.time()) - WASH_PENDING_TTL_SECONDS - 60
            set_config(
                s,
                f"wash_pending:{self.code}",
                f"{self.uid}:1000:{self.cost}:{old_ts}:"
                + json.dumps({"files": [1000], "charged": 0.0}, ensure_ascii=False),
            )

    def _refunds(self):
        with SessionLocal() as s:
            return list(
                s.scalars(
                    select(WashOrder).where(
                        WashOrder.user_id == self.uid, WashOrder.type == "refund"
                    )
                )
            )

    def test_timeout_requests_approval_instead_of_refunding(self):
        """超时只登记待审批请求，钱先不退（2026-12-09.3 起的规则）。"""
        from database import list_refund_requests

        with SessionLocal() as s:
            get_washed_breakdown(s)
        # 没退款流水
        self.assertEqual(self._refunds(), [])
        with SessionLocal() as s:
            self.assertAlmostEqual(get_wash_balance(s, self.uid), 0.0, places=4)
            reqs = [r for r in list_refund_requests(s) if r.get("code") == self.code]
            self.assertEqual(len(reqs), 1)
            self.assertAlmostEqual(float(reqs[0]["amount"]), self.cost, places=4)
            self.assertEqual(get_config(s, f"wash_pending:{self.code}", ""), "")

    def test_approve_refunds_exactly_once(self):
        """管理员点一次「允许退款」→ 只退一次；重复点不再退。"""
        from database import approve_refund, list_refund_requests

        with SessionLocal() as s:
            get_washed_breakdown(s)
        first = approve_refund(self.code)
        self.assertTrue(first["ok"])
        self.assertAlmostEqual(-sum(o.cost for o in self._refunds()), self.cost, places=4)
        with SessionLocal() as s:
            self.assertAlmostEqual(get_wash_balance(s, self.uid), self.cost, places=4)

        second = approve_refund(self.code)
        self.assertFalse(second["ok"], "重复审批必须失败")
        self.assertAlmostEqual(-sum(o.cost for o in self._refunds()), self.cost, places=4)
        with SessionLocal() as s:
            self.assertEqual([r for r in list_refund_requests(s) if r.get("code") == self.code], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
