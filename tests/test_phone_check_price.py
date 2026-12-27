"""空号检测计费：默认免费；后台把 pc_billing 设成 1 才按单价收费。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(
    tempfile.mkdtemp(), "pc.db"
)

from database import (  # noqa: E402
    SessionLocal,
    User,
    calc_wash_service_cost,
    get_wash_balance,
    get_wash_svc_prices,
    init_db,
    set_config,
)

UID = 8253614014


class TestPhoneCheckPricing(unittest.TestCase):
    def setUp(self):
        init_db()
        with SessionLocal() as s:
            s.query(User).delete()
            s.commit()
            s.add(User(id=UID, wash_balance=100.0))
            s.commit()

    def test_free_by_default(self):
        """2026-12-14 起默认免费：PC 单价 0，计费也是 0。"""
        from database import get_phone_check_price

        with SessionLocal() as s:
            self.assertEqual(get_wash_svc_prices(s)["PC"], 0.0)
            self.assertEqual(get_phone_check_price(s), 0.0)
            self.assertEqual(calc_wash_service_cost(s, "PC", 10_000), 0.0)
            self.assertEqual(calc_wash_service_cost(s, "PC", 10_000_000), 0.0)

    def test_billing_is_opt_in(self):
        """只有把 pc_billing 设成 1 才收费。"""
        from database import get_phone_check_price

        with SessionLocal() as s:
            set_config(s, "pc_billing", "1")
            set_config(s, "wash_svc_prices", "PC:12")
            self.assertEqual(get_phone_check_price(s), 12.0)
            self.assertAlmostEqual(calc_wash_service_cost(s, "PC", 10_000), 12.0)
            set_config(s, "pc_billing", "0")
            self.assertEqual(get_phone_check_price(s), 0.0)
            set_config(s, "wash_svc_prices", "PC:0")

    def test_admin_can_override_price(self):
        with SessionLocal() as s:
            set_config(s, "pc_billing", "1")
            set_config(s, "wash_svc_prices", "PC:8")
            self.assertEqual(calc_wash_service_cost(s, "PC", 10_000), 8.0)
            set_config(s, "pc_billing", "0")
            set_config(s, "wash_svc_prices", "PC:0")

    def test_balance_deduct_and_refund(self):
        """扣费/退款都用真实余额接口，确保金额对得上。"""
        from database import WashOrder, add_wash_balance, deduct_wash_balance

        with SessionLocal() as s:
            set_config(s, "pc_billing", "1")
            set_config(s, "wash_svc_prices", "PC:12")
            cost = calc_wash_service_cost(s, "PC", 20_000)   # 24 元
            self.assertAlmostEqual(cost, 24.0)
            self.assertTrue(deduct_wash_balance(s, UID, cost))
            s.add(WashOrder(user_id=UID, filename="空号检测 20000个号码",
                            row_count=20_000, cost=cost, type="deduct"))
            s.commit()
        with SessionLocal() as s:
            self.assertAlmostEqual(get_wash_balance(s, UID), 76.0)
        with SessionLocal() as s:
            add_wash_balance(s, UID, cost)
            s.commit()
        with SessionLocal() as s:
            self.assertAlmostEqual(get_wash_balance(s, UID), 100.0)
            set_config(s, "pc_billing", "0")
            set_config(s, "wash_svc_prices", "PC:0")


class TestHandlerWiring(unittest.TestCase):
    def setUp(self):
        self.src = open(
            os.path.join(os.path.dirname(__file__), "..", "handlers", "phone_check.py"),
            encoding="utf-8",
        ).read()

    def test_charges_before_submit(self):
        self.assertIn("get_phone_check_price(session)", self.src)
        self.assertIn("deduct_wash_balance", self.src)
        self.assertIn("余额不足", self.src)

    def test_refunds_on_failure(self):
        self.assertIn("空号检测提交失败退款", self.src)
        self.assertIn("add_wash_balance", self.src)
        self.assertIn("费用已原路退回", self.src)

    def test_submit_message_shows_cost(self):
        self.assertIn("费用 ¥{cost:.4f}", self.src)

    def test_submit_message_shows_balance_after(self):
        """扣完余额要回显，否则用户会怀疑「到底扣没扣」。"""
        self.assertIn("扣后余额", self.src)
        self.assertIn("after_balance", self.src)
        self.assertIn("[phonecheck]", self.src)

    def test_menu_shows_price_before_upload(self):
        """进页面就要说清价格和余额，别等提交才知道扣钱。"""
        self.assertIn("元 / 1 万个号", self.src)
        self.assertIn("当前余额", self.src)
        self.assertIn("最多可检测约", self.src)



    def test_admin_task_command_exists(self):
        self.assertIn('Command("空号任务", "pc_tasks")', self.src)
        self.assertIn("已清空", self.src)

    def test_no_system_wording_in_submit(self):
        self.assertNotIn("空号检测系统", self.src)


    def test_guard_runs_before_mapping_write(self):
        """线上 bug：守卫写在「写自己的映射」之后，导致每次提交都被自己挡住。"""
        g = self.src.index("pending_phone_checks(session, message.from_user.id)")
        m = self.src.index('f"phone_check_code:{random_code}"')
        self.assertLess(g, m, "守卫必须在写映射之前判断")


    def test_mapping_written_after_charge_only(self):
        """发失败不能留下映射，否则用户被白挡一小时。"""
        charge = self.src.index("paid = True")
        write = self.src.index('f"phone_check_code:{random_code}"')
        send = self.src.index("await bot.send_document(")
        self.assertLess(charge, write, "先扣费再写映射")
        self.assertLess(write, send, "写映射要在发送之前")
        self.assertIn("_drop_task()", self.src)

    def test_failure_drops_task_mapping(self):
        fail = self.src.index("空号检测提交失败退款")
        drop = self.src.index("_drop_task()   # 关键", fail - 500)
        self.assertLess(fail, drop)


    def test_delivery_marks_done_not_delete(self):
        src = open(
            os.path.join(os.path.dirname(__file__), "..", "handlers", "wash.py"),
            encoding="utf-8",
        ).read()
        self.assertIn(":done", src)
        self.assertIn("标记任务完成失败", src)


class TestPendingGuard(unittest.TestCase):
    """上游还在跑上一批时不许再提交（避免重复扣费）。"""

    def setUp(self):
        import time as _time

        from database import AppConfig, SessionLocal, init_db, set_config

        init_db()
        with SessionLocal() as s:
            s.query(AppConfig).delete()
            s.commit()
            set_config(s, "phone_check_code:aaa1111", f"{UID}:{int(_time.time())}")

    def test_pending_detected(self):
        from database import SessionLocal, pending_phone_checks

        with SessionLocal() as s:
            self.assertEqual(pending_phone_checks(s, UID), ["aaa1111"])
            self.assertEqual(pending_phone_checks(s, 999), [])

    def test_window_is_one_hour(self):
        from database import PHONE_CHECK_PENDING_MINUTES

        self.assertEqual(PHONE_CHECK_PENDING_MINUTES, 60)

    def test_stale_tasks_are_ignored_and_removed(self):
        """超过 1 小时没回结果的不该再拦人（旧版本会永久挡着）。"""
        import time as _time

        from database import AppConfig, SessionLocal, get_config, pending_phone_checks, set_config

        with SessionLocal() as s:
            set_config(s, "phone_check_code:oldfmt1", str(UID))                 # 老格式
            set_config(s, "phone_check_code:stale01", f"{UID}:{int(_time.time()) - 7200}")
            left = pending_phone_checks(s, UID)
            self.assertNotIn("oldfmt1", left)
            self.assertNotIn("stale01", left)
            self.assertIn("aaa1111", left)      # 刚提交的仍然要拦
        with SessionLocal() as s:
            self.assertEqual(get_config(s, "phone_check_code:oldfmt1", ""), "")
            self.assertEqual(get_config(s, "phone_check_code:stale01", ""), "")

    def test_mapping_cleared_after_delivery(self):
        from database import SessionLocal, delete_config, pending_phone_checks

        with SessionLocal() as s:
            delete_config(s, "phone_check_code:aaa1111")
            self.assertEqual(pending_phone_checks(s, UID), [])

    def test_handler_blocks_when_pending(self):
        src = open(
            os.path.join(os.path.dirname(__file__), "..", "handlers", "phone_check.py"),
            encoding="utf-8",
        ).read()
        self.assertIn("pending_phone_checks", src)
        self.assertIn("上一批还在处理中", src)

    def test_result_delivery_marks_done(self):
        """一次检测回多个文件，投递后只能标记，不能删映射。"""
        src = open(
            os.path.join(os.path.dirname(__file__), "..", "handlers", "wash.py"),
            encoding="utf-8",
        ).read()
        self.assertIn("标记任务完成失败", src)
        self.assertIn(":done", src)


    def test_done_flag_keeps_routing_but_not_blocking(self):
        """一次检测回 4 个文件：投递后映射要留着路由，但不能继续挡人。"""
        import time as _time

        from database import (
            AppConfig,
            SessionLocal,
            pending_phone_checks,
            set_config,
        )

        with SessionLocal() as s:
            s.query(AppConfig).delete()
            s.commit()
            now = int(_time.time())
            set_config(s, "phone_check_code:done001", f"{UID}:{now}:done")
            self.assertEqual(pending_phone_checks(s, UID), [])
        with SessionLocal() as s:
            from database import get_config

            self.assertTrue(get_config(s, "phone_check_code:done001", ""), "映射必须保留")


if __name__ == "__main__":
    unittest.main(verbosity=2)
