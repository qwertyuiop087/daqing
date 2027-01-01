"""共享键盘（内联按钮）。"""
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from utils.roles import is_admin

# 按钮图标内存缓存：启动时读一次，设置时更新，不再每次查数据库
_btn_icons_cache: dict[str, str] = {}
_btn_styles_cache: dict[str, str] = {}
_icons_loaded: bool = False

# 默认按钮颜色方案
DEFAULT_BTN_STYLES = {
    "menu:split": "primary",       # 文件切割 - 蓝（主要功能）
    "menu:zip": None,               # 解压Zip - 默认
    "menu:rename": None,           # 批量重命名 - 默认
    "menu:vcf": None,              # 号码转VCF - 默认
    "menu:double_row": "primary", # 单转双排 - 蓝
    "menu:dedup": "primary",       # 号码去重 - 蓝
    "menu:extract": "primary",    # 提取手机号 - 蓝
    "menu:classify": "primary",     # 号码分类 - 蓝
    "menu:phonecheck": None,       # 空号检测 - 默认
    "menu:merge": None,            # 合并文本 - 默认
    "menu:sort": None,             # 定制分包 - 默认
    "menu:xlsx": None,             # xlsx转txt - 默认
    "menu:wash": "success",       # 洗数据 - 绿
    "menu:membership": "success",  # 会员中心 - 绿
    "buy:plans": "success",        # 购买会员 - 绿（突出）
    "menu:admin": "danger",        # 管理面板 - 红
}


def load_btn_icons() -> None:
    """启动时从数据库加载一次按钮图标和颜色配置到内存。"""
    global _btn_icons_cache, _btn_styles_cache, _icons_loaded
    try:
        from database import SessionLocal, get_config
        with SessionLocal() as session:
            icons = {}
            styles = {}
            for key in [
                "menu:split", "menu:cut", "menu:zip", "menu:rename", "menu:vcf", "menu:double_row",
                "menu:dedup", "menu:extract", "menu:addcode", "menu:classify", "menu:phonecheck",
                "menu:merge", "menu:sort", "menu:plate", "menu:xlsx", "menu:wash", "menu:lottery",
                "menu:membership", "buy:plans", "menu:admin",
                "admin:bind_drop_chat", "admin:im_prewash", "admin:imdb_clear",
            ]:
                icon_val = get_config(session, f"btn_icon:{key}", "")
                if icon_val:
                    icons[key] = icon_val
                style_val = get_config(session, f"btn_style:{key}", "")
                if style_val:
                    styles[key] = style_val
                else:
                    # 用默认颜色
                    if key in DEFAULT_BTN_STYLES:
                        styles[key] = DEFAULT_BTN_STYLES[key]
            _btn_icons_cache = icons
            _btn_styles_cache = styles
            _icons_loaded = True
    except Exception:
        _icons_loaded = True


def update_btn_icon_cache(key: str, icon_id: str | None) -> None:
    """设置按钮图标后，同步更新内存缓存。"""
    if icon_id:
        _btn_icons_cache[key] = icon_id
    else:
        _btn_icons_cache.pop(key, None)


def update_btn_style_cache(key: str, style: str | None) -> None:
    """设置按钮颜色后，同步更新内存缓存。"""
    if style:
        _btn_styles_cache[key] = style
    else:
        _btn_styles_cache.pop(key, None)


def _push_btn(b: InlineKeyboardBuilder, text: str, callback_data: str) -> None:
    """按缓存给按钮加会员表情图标与颜色（无配置则普通按钮）。"""
    icon_id = _btn_icons_cache.get(callback_data)
    style = _btn_styles_cache.get(callback_data)
    try:
        b.button(text=text, callback_data=callback_data, icon_custom_emoji_id=icon_id, style=style)
    except TypeError:
        try:
            b.button(text=text, callback_data=callback_data, icon_custom_emoji_id=icon_id)
        except TypeError:
            b.button(text=text, callback_data=callback_data)


def main_menu_keyboard(is_admin: bool = False) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    buttons = [
        ("文件切割", "menu:split"),
        ("号码拆包与剔除", "menu:cut"),
        ("图片工具", "menu:image_zip_split"),
        ("解压Zip提取TXT", "menu:zip"),
        ("批量重命名", "menu:rename"),
        ("号码转VCF", "menu:vcf"),
        ("单转双排", "menu:double_row"),
        ("号码去重", "menu:dedup"),
        ("提取手机号", "menu:extract"),
        ("加区号", "menu:addcode"),
        ("号码分类", "menu:classify"),
        ("空号检测", "menu:phonecheck"),
        ("合并文本", "menu:merge"),
        ("催收分包", "menu:sort"),
        ("车牌分包", "menu:plate"),
        ("Excel转txt", "menu:xlsx"),
        ("洗数据", "menu:wash"),
        ("抽奖中心", "menu:lottery"),
        ("会员中心", "menu:membership"),
        ("购买会员", "buy:plans"),
    ]
    if is_admin:
        buttons.append(("管理面板", "menu:admin"))

    for text, callback_data in buttons:
        _push_btn(b, text, callback_data)
    b.adjust(2)
    return b.as_markup()


def menu_kb(tg_id: int) -> InlineKeyboardMarkup:
    return main_menu_keyboard(is_admin=is_admin(tg_id))


def cancel_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="❌ 取消", callback_data="cancel")
    return b.as_markup()


def classify_mode_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="📡 按运营商导出", callback_data="classify:mode:carrier")
    b.button(text="🗺️ 按省份导出", callback_data="classify:mode:province")
    b.button(text="🏙️ 按城市导出", callback_data="classify:mode:city")
    b.button(text="❌ 取消", callback_data="cancel")
    b.adjust(1)
    return b.as_markup()


def classify_skip_filename_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="⏭️ 跳过，用默认文件名", callback_data="classify:filename:skip")
    b.button(text="❌ 取消", callback_data="cancel")
    b.adjust(1)
    return b.as_markup()


def split_lines_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for n in (500, 1000, 2000):
        b.button(text=f"{n} 行", callback_data=f"split:lines:{n}")
    b.button(text="✍️ 自定义行数", callback_data="split:lines:custom")
    b.button(text="📦 按大小分包", callback_data="split:lines:size")
    b.button(text="❌ 取消", callback_data="cancel")
    b.adjust(2)
    return b.as_markup()


SPLIT_SIZE_PRESETS_MB = (1, 5, 10, 15)


def split_size_kb(max_bytes: int, *, custom_input: bool = False) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    if custom_input:
        b.row(InlineKeyboardButton(text="🔙 返回大小选项", callback_data="split:size:menu"))
    else:
        presets = [
            InlineKeyboardButton(text=f"{size} MB", callback_data=f"split:size:{size}")
            for size in SPLIT_SIZE_PRESETS_MB
            if size * 1024 * 1024 <= max_bytes
        ]
        for idx in range(0, len(presets), 2):
            b.row(*presets[idx:idx + 2])
        b.row(InlineKeyboardButton(text="✍️ 自定义大小", callback_data="split:size:custom"))
    b.row(
        InlineKeyboardButton(text="🔄 切回按行数分包", callback_data="split:options"),
        InlineKeyboardButton(text="❌ 取消", callback_data="cancel"),
    )
    return b.as_markup()


def split_insert_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✅ 需要插入", callback_data="split:insert:yes")
    b.button(text="❌ 不需要", callback_data="split:insert:no")
    b.adjust(2)
    return b.as_markup()


def cut_seg_kb(before: int = 0, after: int = 0) -> InlineKeyboardMarkup:
    """号码拆包：选前段 / 后段 / 两段都要（没内容的那段置灰提示）。"""
    b = InlineKeyboardBuilder()
    b.button(
        text=f"⬆️ 前段（1~号码那行，{before} 条）",
        callback_data="cut:seg:before",
    )
    b.button(
        text=f"⬇️ 后段（号码之后，{after} 条）",
        callback_data="cut:seg:after",
    )
    b.button(text="📚 两段都要", callback_data="cut:seg:both")
    b.button(text="❌ 取消", callback_data="cancel")
    b.adjust(1, 1, 1, 1)
    return b.as_markup()


def cut_name_kb() -> InlineKeyboardMarkup:
    """号码拆包：文件名用原包名还是自定义。"""
    b = InlineKeyboardBuilder()
    b.button(text="📄 用原包名", callback_data="cut:name:orig")
    b.button(text="✍️ 自定义名字", callback_data="cut:name:custom")
    b.button(text="❌ 取消", callback_data="cancel")
    b.adjust(2, 1)
    return b.as_markup()


def finish_upload_kb(action: str, extra: list | None = None) -> InlineKeyboardMarkup:
    """「完成上传 / 取消」，extra 可以在中间插几个 (文本, callback_data) 按钮。"""
    b = InlineKeyboardBuilder()
    b.button(text="✅ 完成上传", callback_data=f"{action}:done")
    for text, data in extra or []:
        b.button(text=text, callback_data=data)
    b.button(text="❌ 取消", callback_data="cancel")
    b.adjust(2)
    return b.as_markup()


def merge_skip_filename_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="⏭️ 跳过，用默认文件名", callback_data="merge:name:skip")
    b.button(text="❌ 取消", callback_data="cancel")
    b.adjust(1)
    return b.as_markup()


def membership_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="💰 用户余额", callback_data="membership:cash")
    b.button(text="🎫 兑换卡密", callback_data="membership:redeem")
    b.button(text="🎁 邀请返佣", callback_data="membership:referral")
    b.button(text="💎 购买会员 / 升级 VIP", callback_data="buy:plans")
    b.button(text="🔙 返回主菜单", callback_data="menu:home")
    b.adjust(2, 2, 1)
    return b.as_markup()


def cash_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🔄 转入洗数据", callback_data="cash:to_wash")
    b.button(text="💸 申请提现", callback_data="cash:withdraw")
    b.button(text="📜 余额明细", callback_data="cash:history")
    b.button(text="🔙 返回", callback_data="menu:membership")
    b.adjust(2, 1, 1)
    return b.as_markup()


def buy_prompt_kb() -> InlineKeyboardMarkup:
    """非会员使用功能时的门槛提示按钮：优先引导购买会员。"""
    b = InlineKeyboardBuilder()
    b.button(text="💎 购买会员", callback_data="buy:plans")
    b.button(text="🎫 兑换卡密", callback_data="membership:redeem")
    b.button(text="🔙 返回主菜单", callback_data="menu:home")
    b.adjust(1)
    return b.as_markup()


def im_prewash_state() -> bool:
    """「苹果 iM 预撞库」当前是开还是关（管理面板按钮上要显示）。"""
    try:
        from database import SessionLocal
        from services import im_prewash

        with SessionLocal() as session:
            return im_prewash.enabled(session)
    except Exception:
        return True


def admin_kb(is_super: bool = False) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    switch_text = (
        "🟢 预撞库：开" if im_prewash_state() else "🔴 预撞库：关"
    )
    items = [
        ("生成卡密", "admin:gen"),
        ("删除卡密", "admin:delcard"),
        ("未使用卡密", "admin:unused"),
        ("卡密统计", "admin:stats"),
        ("成员列表", "admin:members"),
        ("添加天数", "admin:add"),
        ("扣除天数", "admin:deduct"),
        ("全站广播", "admin:broadcast"),
        ("编辑欢迎语", "admin:edit_welcome"),
        ("套餐设置", "admin:edit_plans"),
        ("按钮图标设置", "admin:btn_icons"),
        ("绑定洗数据群", "admin:bind_wash"),
        ("洗数据定价", "admin:edit_wash_prices"),
        ("VIP 月卡定价", "admin:vip_price"),
        ("定制图单次收费", "admin:letter_price"),
        ("用户图片次数", "admin:image_credits"),
        ("增加图片会员时间", "admin:image_member_add"),
        ("洗数据用量统计", "admin:wash_usage"),
        (switch_text, "admin:im_prewash"),
        ("🗑 清空撞库库", "admin:imdb_clear"),
        ("📤 导出撞库数据", "admin:imdb_export"),
        ("📥 恢复撞库数据", "admin:imdb_restore"),
        ("🗑 删除苹果号码", "admin:imdb_apple_delete"),
        ("💾 导出全部数据", "admin:full_export"),
        ("📥 导入全部数据", "admin:full_import"),
        ("洗数据账单", "admin:wash_orders"),
        ("洗数据加/扣余额", "admin:wash_balance"),
        ("小号登录", "admin:alt_login"),
        ("🎰 抽奖总览", "admin:lottery_pool"),
        ("抽奖奖品设置", "admin:lottery_config"),
        ("高级抽奖奖品", "admin:lottery_premium_config"),
        ("兑换价目表", "admin:lottery_redeem_config"),
        ("抽奖记录", "admin:lottery_records"),
        ("绑定抽奖通知群", "admin:bind_drop_chat"),
        ("抽奖通知模板", "admin:lottery_template"),
    ]
    if is_super:
        items.append(("洗数据价格下限", "admin:set_price_floor"))
        items.append(("累计洗数据配额", "admin:set_wash_quota"))
        items.append(("👥 管理员管理", "admin:manage_admins"))
    items.append(("返回主菜单", "menu:home"))
    for text, callback_data in items:
        _push_btn(b, text, callback_data)
    b.adjust(2)
    return b.as_markup()


def userbot_kb() -> InlineKeyboardMarkup:
    """小号状态页：强制接管 / 重新登录。"""
    b = InlineKeyboardBuilder()
    b.button(text="🔑 强制接管并重连", callback_data="userbot:takeover")
    b.button(text="👤 重新登录", callback_data="admin:alt_login")
    b.adjust(2)
    return b.as_markup()


def alt_login_resend_kb() -> InlineKeyboardMarkup:
    """小号登录等验证码时的键盘：重发验证码 / 取消。"""
    b = InlineKeyboardBuilder()
    b.button(text="📨 重新发送验证码", callback_data="admin:alt_resend")
    b.button(text="❌ 取消", callback_data="cancel")
    b.adjust(2)
    return b.as_markup()
