# -*- coding: utf-8 -*-
"""新增功能（总管理员与管理员角色）的回归测试。

使用独立临时 SQLite，不污染正式库。
"""
import os
import sys
import tempfile

import pytest

tmpdir = tempfile.mkdtemp(prefix="feature_")
os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(tmpdir, 'feature.db')}"
os.environ["BOT_TOKEN"] = "123456:TEST-TOKEN"
os.environ["ADMIN_IDS"] = "111,222"
os.environ["SUPER_ADMIN_IDS"] = "999"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from config import settings  # noqa: E402
from database import (  # noqa: E402
    SessionLocal,
    add_admin_id,
    get_admin_ids,
    init_db,
    remove_admin_id,
)
from utils.roles import is_admin, is_super_admin  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _db():
    init_db()


def test_role_checks(monkeypatch):
    # 不依赖环境变量加载顺序，直接改写 settings 属性（monkeypatch 自动还原）
    monkeypatch.setattr(settings, "ADMIN_IDS", [111, 222])
    monkeypatch.setattr(settings, "SUPER_ADMIN_IDS", [999])
    assert is_super_admin(999) is True
    assert is_super_admin(111) is False
    assert is_admin(111) is True      # 环境变量管理员
    assert is_admin(999) is True      # 总管理员也是管理员
    assert is_admin(12345) is False   # 普通用户


def test_dynamic_admin_add_remove():
    with SessionLocal() as s:
        assert add_admin_id(s, 555) is True
        assert add_admin_id(s, 555) is False          # 重复添加
        assert 555 in get_admin_ids(s)
        assert is_admin(555) is True                  # 数据库管理员生效
        assert remove_admin_id(s, 555) is True
        assert 555 not in get_admin_ids(s)
        assert is_admin(555) is False


def test_admin_keyboards():
    # 注意：路由挂载由 smoke_test.py 验证（router 为模块级单例，只能挂载一次）
    from utils.keyboards import admin_kb

    base_data = [b.callback_data for r in admin_kb().inline_keyboard for b in r]
    super_data = [b.callback_data for r in admin_kb(is_super=True).inline_keyboard for b in r]
    assert "admin:set_price_floor" not in base_data
    assert "admin:manage_admins" not in base_data       # 普通管理员键盘无管理员管理
    assert "admin:set_price_floor" not in super_data
    assert "admin:manage_admins" in super_data          # 总管理员键盘有
def test_membership_buttons_and_removed_entries():
    from utils.keyboards import admin_kb, main_menu_keyboard, membership_kb

    def callbacks(keyboard):
        return {button.callback_data for row in keyboard.inline_keyboard for button in row}

    assert "menu:membership" in callbacks(main_menu_keyboard())
    assert "membership:redeem" in callbacks(membership_kb())
    assert {"admin:gen", "admin:add"} <= callbacks(admin_kb())
    for keyboard in (main_menu_keyboard(), membership_kb(), admin_kb(is_super=True)):
        for callback in callbacks(keyboard):
            assert not any(key in callback for key in ("wash", "lottery", "buy:plans", "edit_plans"))
