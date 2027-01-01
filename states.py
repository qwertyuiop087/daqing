"""所有对话状态（FSM）。"""
from aiogram.fsm.state import State, StatesGroup


class SplitStates(StatesGroup):
    waiting_file = State()      # 等待上传 TXT
    waiting_lines = State()     # 等待每份行数
    waiting_size = State()      # 等待每份文件大小
    waiting_filename = State()  # 等待输入文件名前缀（可选）
    waiting_insert = State()    # 等待选择是否插入手机号
    waiting_phones_count = State()  # 等待输入每份文件插入手机号数量
    waiting_phones = State()    # 等待发送手机号


class ZipStates(StatesGroup):
    waiting_file = State()      # 等待上传 ZIP


class ImageZipSplitStates(StatesGroup):
    paywall = State()
    waiting_zip = State()
    receiving = State()
    choosing = State()
    choosing_extract = State()
    choosing_batch = State()
    sending = State()


class LetterStates(StatesGroup):
    """图片工具 → 律师函生成。"""
    waiting_file = State()          # 等待上传名单（csv/xlsx/txt）
    receiving = State()
    choosing_template = State()     # 选择模板
    previewing_template = State()
    waiting_creditor = State()      # 输入债权机构
    waiting_date = State()          # 日期：今天 / 自定义
    waiting_urls = State()          # 1~2 个网址，空格分隔
    choosing_order = State()        # 名单.txt 姓名/手机号顺序
    waiting_name = State()          # 输入压缩包和名单的自定义名称
    generating = State()            # 生成/发送中


class ImageZipMergeStates(StatesGroup):
    collecting = State()
    naming = State()
    running = State()


class CutByPhoneStates(StatesGroup):
    """号码拆包：按手机号在文件里的位置切成前段/后段。"""
    waiting_file = State()      # 等待上传名单
    waiting_phone = State()     # 等待手机号
    waiting_segment = State()   # 等待选前段/后段/两段
    waiting_name = State()      # 等待输入自定义文件名


class PhoneSubtractStates(StatesGroup):
    waiting_source = State()
    receiving_source = State()
    waiting_exclusions = State()
    processing = State()


class RenameStates(StatesGroup):
    waiting_files = State()     # 等待上传多个 TXT
    waiting_name = State()      # 等待新文件名前缀


class VcfStates(StatesGroup):
    waiting_file = State()      # 等待号码文本/TXT


class DoubleRowStates(StatesGroup):
    waiting_files = State()     # 等待上传一份或多份手机号文本名单


class DedupStates(StatesGroup):
    waiting_file = State()      # 等待上传多个 TXT / 文本


class MergeStates(StatesGroup):
    waiting_files = State()     # 等待上传多个 TXT
    waiting_filename = State()  # 等待输入导出文件名
    waiting_messages = State()  # 等待用户一条条发消息（合并成 txt）


class SortStates(StatesGroup):
    waiting_files = State()     # 等待上传多个 TXT
    waiting_order = State()     # 等待输入期望字段顺序


class PlateStates(StatesGroup):
    waiting_file = State()      # 等待上传文件（不限格式）
    waiting_order = State()     # 等待选择输出顺序（手机号/车牌）
    waiting_split = State()     # 等待选择/输入每份行数


class XlsxStates(StatesGroup):
    waiting_files = State()     # 等待上传多个 XLSX


class ClassifyStates(StatesGroup):
    waiting_file = State()      # 等待发送号码文本/TXT
    waiting_choice = State()    # 等待选择分组方式
    waiting_filename = State()  # 等待输入文件名前缀（可选）


class PhoneCheckStates(StatesGroup):
    waiting_file = State()      # 等待发送号码文本/TXT


class ExtractStates(StatesGroup):
    waiting_file = State()      # 等待上传文件（txt/xlsx/csv/zip）
    waiting_dedup = State()     # 等待选择是否去重


class RedeemStates(StatesGroup):
    waiting_code = State()      # 等待输入卡密


class AdminStates(StatesGroup):
    gen_cards = State()         # 等待输入生成数量与天数
    delete_card = State()       # 等待输入要删除的卡密
    adjust_add = State()        # 等待输入 用户 + 添加天数
    adjust_deduct = State()     # 等待输入 用户 + 扣除天数
    broadcast = State()         # 等待输入广播内容
    edit_welcome = State()      # 等待输入新的欢迎语
    edit_plans = State()        # 等待输入新的套餐配置
    vip_price = State()
    letter_price = State()      # 等待输入定制图单次收费
    image_credit_lookup = State()
    image_credit_amount = State()
    image_credit_confirm = State()
    image_membership_add = State()
    image_membership_confirm = State()
    member_search = State()
    btn_icon_pick = State()     # 选择要设置图标的按钮
    btn_icon_input = State()    # 等待发会员表情
    bind_wash_chat = State()    # 等待绑定洗数据群
    edit_wash_prices = State()  # 等待输入洗数据定价
    set_price_floor = State()   # 等待输入洗数据价格下限
    set_wash_quota = State()    # 等待输入累计洗数据配额
    add_admin = State()         # 等待输入要添加的管理员ID
    remove_admin = State()      # 等待输入要删除的管理员ID
    wash_balance_input = State()  # 等待输入洗数据加扣余额
    alt_login_step1 = State()   # 小号登录：输入手机号
    alt_login_step2 = State()   # 小号登录：输入验证码
    alt_login_step3 = State()   # 小号登录：输入两步验证密码
    imdb_restore = State()      # 撞库：恢复按类别导出的分段文件
    imdb_apple_delete_upload = State()
    imdb_apple_delete_download = State()
    imdb_apple_delete_confirm = State()
    imdb_apple_delete_running = State()
    full_import = State()       # 上传全量数据库备份分卷
    wash_backfill = State()     # 洗数据历史苹果/安卓结果补录
    bind_drop_chat = State()    # 等待绑定掉落通知群
    edit_drop_template = State()  # 等待输入掉落通知模板
    lottery_config = State()    # 等待输入抽奖奖品配置
    lottery_premium_config = State()  # 等待输入高级抽奖奖品配置
    lottery_redeem_config = State()   # 等待输入兑换价目表
    lottery_template = State()  # 等待输入抽奖通知模板


class WashStates(StatesGroup):
    waiting_file = State()      # 等待用户上传要洗的文件
    reviewing = State()         # 选择服务、核对费用或等待充值
    waiting_custom_amount = State()  # 等待自定义充值金额


class AddAreaCodeStates(StatesGroup):
    waiting_code = State()      # 选区号（常用国家 / 自己输入）
    waiting_file = State()      # 等待上传txt文件


class OkayPayStates(StatesGroup):
    waiting_amount = State()


class CashStates(StatesGroup):
    waiting_transfer_amount = State()   # 转入洗数据的金额
    waiting_withdraw_amount = State()   # 提现申请金额  # OKPay 充值：等待输入金额
