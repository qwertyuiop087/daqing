"""把每个功能渲染成 Telegram 聊天样式的动画 GIF（视频教程）。

用法：python tools/make_tutorials.py [功能key ...]
输出：docs/tutorials/<key>.gif + docs/tutorials/index.html（预览页）

没有 ffmpeg 也能用：Telegram 发 GIF 会自动转成无声 mp4 播放。
"""
from __future__ import annotations

import os
import sys

from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "docs", "tutorials")

W, H = 620, 880          # 手机竖屏比例
HEADER_H = 96
PAD = 18                 # 气泡左右留白
BUBBLE_MAX = 400         # 气泡最大宽度
LINE_GAP = 8
FPS_DELAY = 70           # 每帧毫秒

FONT_BOLD = r"C:\Windows\Fonts\msyhbd.ttc"
FONT_REG = r"C:\Windows\Fonts\msyh.ttc"

# Telegram 聊天配色（浅色主题）
BG_TOP = (200, 222, 240)
BG_BOTTOM = (232, 241, 250)
HEADER_BG = (255, 255, 255)
HEADER_LINE = (222, 232, 242)
INK = (16, 30, 48)
INK_SOFT = (110, 130, 155)
BOT_BUBBLE = (255, 255, 255)
USER_BUBBLE = (222, 250, 205)
TIME_GREY = (130, 150, 170)
ACCENT = (59, 130, 246)


def _font(size: int, bold: bool = False):
    return ImageFont.truetype(FONT_BOLD if bold else FONT_REG, size)


F_NAME = _font(30, True)
F_SUB = _font(20)
F_BODY = _font(25)
F_TIME = _font(18)
F_TAG = _font(21, True)

# 微软雅黑没有彩色 emoji，画出来是豆腐块 —— 统一去掉，用文字表达
_EMOJI = {
    "✅": "", "🎉": "", "🔍": "", "⏳": "", "📇": "", "📄": "", "🎁": "",
    "🎰": "", "💰": "", "👤": "", "📥": "", "📤": "", "🤖": "", "🧑": "",
}
_NO_LINE_START = "）)。，、！？：；」』%,.!?:;)"      # 这些不能出现在行首


def _clean(text: str) -> str:
    for k, v in _EMOJI.items():
        text = text.replace(k, v)
    return text.strip()


def _wrap(draw, text: str, font, max_w: int) -> list[str]:
    """按像素宽度折行（中文按字切），并做简单禁则处理。"""
    lines: list[str] = []
    for para in _clean(str(text)).split("\n"):
        if not para:
            lines.append("")
            continue
        cur = ""
        for ch in para:
            if draw.textlength(cur + ch, font=font) <= max_w:
                cur += ch
            else:
                if cur:
                    # 别把标点甩到下一行行首
                    if ch in _NO_LINE_START and len(cur) > 1:
                        cur += ch
                        lines.append(cur)
                        cur = ""
                        continue
                    lines.append(cur)
                cur = ch
        if cur:
            lines.append(cur)
    return lines or [""]


def _background() -> Image.Image:
    """浅蓝渐变 + 淡淡的涂鸦图案（模仿 Telegram 聊天背景）。"""
    img = Image.new("RGB", (W, H), BG_TOP)
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        d.line(
            [(0, y), (W, y)],
            fill=(
                int(BG_TOP[0] + (BG_BOTTOM[0] - BG_TOP[0]) * t),
                int(BG_TOP[1] + (BG_BOTTOM[1] - BG_TOP[1]) * t),
                int(BG_TOP[2] + (BG_BOTTOM[2] - BG_TOP[2]) * t),
            ),
        )
    # 涂鸦：小圆、小方块、星星，低透明度撒一层
    import random

    rnd = random.Random(20261207)
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    for _ in range(70):
        x, y = rnd.randint(0, W), rnd.randint(HEADER_H, H)
        r = rnd.randint(4, 11)
        kind = rnd.randint(0, 3)
        color = (255, 255, 255, rnd.randint(28, 60))
        if kind == 0:
            ld.ellipse((x, y, x + r * 2, y + r * 2), outline=color, width=2)
        elif kind == 1:
            ld.rounded_rectangle((x, y, x + r * 2, y + r * 2), radius=4, outline=color, width=2)
        elif kind == 2:
            ld.line((x, y, x + r * 2, y + r), fill=color, width=2)
        else:
            ld.polygon(
                [(x, y), (x + r, y + r * 2), (x + r * 2, y)], outline=color
            )
    img = Image.alpha_composite(img.convert("RGBA"), layer).convert("RGB")
    return img


def _header(img: Image.Image) -> None:
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, W, HEADER_H), fill=HEADER_BG)
    d.line((0, HEADER_H, W, HEADER_H), fill=HEADER_LINE, width=2)
    # 返回箭头
    d.line((28, HEADER_H // 2 - 12, 18, HEADER_H // 2), fill=ACCENT, width=4)
    d.line((18, HEADER_H // 2, 28, HEADER_H // 2 + 12), fill=ACCENT, width=4)
    # 头像
    cx, cy, r = 76, HEADER_H // 2, 26
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=ACCENT)
    d.text((cx - 9, cy - 15), "雨", font=_font(24, True), fill=(255, 255, 255))
    d.text((116, 22), "错落雨号码处理机器人", font=F_NAME, fill=INK)
    d.text((116, 58), "机器人 · 在线", font=F_SUB, fill=INK_SOFT)


def _bubble(
    img: Image.Image,
    y: int,
    text: str,
    outgoing: bool,
    clock: str = "",
) -> int:
    """画一个气泡，返回新的 y。"""
    d = ImageDraw.Draw(img)
    lines = _wrap(d, text, F_BODY, BUBBLE_MAX - 36)
    tw = max((d.textlength(l, font=F_BODY) for l in lines), default=0)
    bw = int(min(BUBBLE_MAX, max(140, tw + 36)))
    bh = len(lines) * (F_BODY.size + LINE_GAP) + 26 + (18 if clock else 0)

    x = W - PAD - bw if outgoing else PAD
    fill = USER_BUBBLE if outgoing else BOT_BUBBLE
    # 阴影
    shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (x + 2, y + 3, x + bw + 2, y + bh + 3), radius=18, fill=(20, 50, 90, 26)
    )
    img.alpha_composite(shadow) if img.mode == "RGBA" else None
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((x, y, x + bw, y + bh), radius=18, fill=fill)

    ty = y + 13
    for line in lines:
        d.text((x + 18, ty), line, font=F_BODY, fill=INK)
        ty += F_BODY.size + LINE_GAP
    if clock:
        d.text((x + bw - 18 - d.textlength(clock, font=F_TIME), ty + 2), clock, font=F_TIME, fill=TIME_GREY)
    return y + bh + 10


def _typing_bubble(img: Image.Image, y: int, phase: int) -> None:
    """机器人「正在输入」的三个点。"""
    d = ImageDraw.Draw(img)
    bw, bh = 92, 54
    x = PAD
    d.rounded_rectangle((x, y, x + bw, y + bh), radius=18, fill=BOT_BUBBLE)
    for i in range(3):
        cx = x + 24 + i * 22
        cy = y + bh // 2
        lit = (phase % 3) == i
        r = 6 if lit else 4
        color = (120, 145, 175) if lit else (168, 186, 205)
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=color)


def _tag(img: Image.Image, y: int, text: str) -> int:
    """居中系统提示（浅底胶囊）。"""
    d = ImageDraw.Draw(img)
    tw = d.textlength(text, font=F_TAG)
    w = int(tw + 40)
    x = (W - w) // 2
    d.rounded_rectangle((x, y, x + w, y + 40), radius=14, fill=(255, 255, 255, 235))
    d.text((x + 20, y + 9), text, font=F_TAG, fill=INK_SOFT)
    return y + 52


def render(feature: dict) -> Image.Image:
    """把一个功能渲染成一帧（所有气泡都出现）。"""
    img = _background().convert("RGBA")
    _header(img)
    y = HEADER_H + 22
    for step in feature["steps"]:
        who, text = step[0], step[1]
        if who == "tip":
            y = _tag(img, y, text)
        else:
            y = _bubble(img, y, text, outgoing=(who == "user"), clock=feature.get("clock", ""))
    return img.convert("RGB")


INPUT_H = 86          # 底部输入栏高度


def _input_bar(img: Image.Image) -> None:
    """底部输入栏：让它看起来就是 Telegram 聊天界面。"""
    d = ImageDraw.Draw(img)
    top = H - INPUT_H
    d.rectangle((0, top, W, H), fill=(248, 251, 255))
    d.line((0, top, W, top), fill=HEADER_LINE, width=2)
    # 输入框
    d.rounded_rectangle((84, top + 16, W - 96, top + 62), radius=24, fill=(255, 255, 255))
    d.text((104, top + 28), "输入消息…", font=_font(22), fill=(158, 176, 196))
    # 左侧「菜单」三条横线（画出来，别用字符，避免字体缺字变豆腐块）
    mx, my = 44, top + 42
    for k in (-7, 0, 7):
        d.line((mx - 13, my + k, mx + 13, my + k), fill=(120, 145, 175), width=3)
    # 右侧麦克风：圆 + 竖条
    cx, cy = W - 58, top + 42
    d.ellipse((cx - 11, cy - 14, cx + 11, cy + 6), outline=(120, 145, 175), width=3)
    d.line((cx, cy + 6, cx, cy + 14), fill=(120, 145, 175), width=3)
    d.line((cx - 8, cy + 14, cx + 8, cy + 14), fill=(120, 145, 175), width=3)


def _measure(draw, items: list[tuple[str, str]]) -> int:
    """算出一整段对话的总高度。"""
    total = 0
    for who, text in items:
        if who == "tip":
            total += 52
        else:
            lines = _wrap(draw, text, F_BODY, BUBBLE_MAX - 36)
            total += len(lines) * (F_BODY.size + LINE_GAP) + 26 + 18 + 10
    return total


def _paint(img: Image.Image, items: list[tuple[str, str]], y_start: int, phase: int | None) -> None:
    d = ImageDraw.Draw(img)
    y = y_start
    for who, text in items:
        if who == "tip":
            y = _tag(img, y, text)
        else:
            y = _bubble(img, y, text, outgoing=(who == "user"), clock="", )
    if phase is not None:
        _typing_bubble(img, y, phase)


def render_frames(feature: dict, soft_frames: int = 5) -> list[tuple[Image.Image, int]]:
    """逐条生长的动画帧：机器人消息前先显示「正在输入」，整屏像在滚动的聊天窗。"""
    steps = [(s[0], s[1]) for s in feature["steps"]]
    clock = feature.get("clock", "")
    scratch = ImageDraw.Draw(Image.new("RGB", (10, 10)))

    # 用「全部内容」算总高，决定这一屏从哪开始画（内容多就整体上滚）
    total_h = _measure(scratch, steps)
    top = HEADER_H + 22
    y_start = min(top, H - INPUT_H - 24 - total_h)

    def snapshot(items: list[tuple[str, str]], phase: int | None = None) -> Image.Image:
        img = _background().convert("RGBA")
        _header(img)
        d = ImageDraw.Draw(img)
        y = y_start
        for who, text in items:
            if who == "tip":
                y = _tag(img, y, text)
            else:
                y = _bubble(img, y, text, outgoing=(who == "user"), clock=clock)
        if phase is not None:
            _typing_bubble(img, y, phase)
        _input_bar(img)
        # 顶部标题栏盖住滚上去的内容，再补一条柔和渐隐，避免文字被齐刷刷切断
        fade = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        fd = ImageDraw.Draw(fade)
        for i in range(16):
            fd.line(
                [(0, HEADER_H + i), (W, HEADER_H + i)],
                fill=(BG_TOP[0], BG_TOP[1], BG_TOP[2], int(150 * (1 - i / 16))),
            )
        img = Image.alpha_composite(img, fade)
        _header(img)
        return img.convert("RGB")

    frames: list[tuple[Image.Image, int]] = []
    shown: list[tuple[str, str]] = []
    frames.append((snapshot(shown), 900))
    for who, text in steps:
        if who == "bot":
            for p in range(soft_frames):
                frames.append((snapshot(shown, p), FPS_DELAY))
        shown.append((who, text))
        frames.append((snapshot(shown), 520 if who != "tip" else 700))
    frames.append((snapshot(shown), 1600))
    return frames


def save_gif(feature: dict, path: str) -> None:
    frames = render_frames(feature)
    images = [f[0] for f in frames]
    durations = [f[1] for f in frames]
    # GIF 调色板：统一用第一帧的调色板，避免每帧抖动
    pal = images[0].convert("P", palette=Image.ADAPTIVE, colors=64)
    imgs = [im.convert("P", palette=Image.ADAPTIVE, colors=64) for im in images]
    imgs[0].save(
        path,
        save_all=True,
        append_images=imgs[1:],
        duration=durations,
        loop=0,
        optimize=True,
        disposal=2,
    )


# ---------------- 教程脚本（和产品真实行为一致） ----------------
FEATURES: list[dict] = [
    {
        "key": "split", "title": "文件切割", "clock": "09:12",
        "steps": [
            ("bot", "请发送要切割的文件，并告诉我要切成几份。"),
            ("user", "上传 名单.txt（100,000 行）\n然后发：10"),
            ("bot", "✅ 已收到：名单.txt（100,000 行）\n每份约 10,000 行，确认切割吗？"),
            ("user", "确认"),
            ("bot", "🎉 切割完成！已生成 10 个文件，正在发送…"),
            ("tip", "切出来的文件自动加序号，原文件不变"),
        ],
    },
    {
        "key": "cut", "title": "号码拆包", "clock": "09:20",
        "steps": [
            ("bot", "请发送文件，然后告诉我一包要多少个号。"),
            ("user", "上传 全国名单.txt\n然后发：5000"),
            ("bot", "✅ 共 47,300 个号码\n按每包 5,000 拆 → 10 包（最后一包 2,300）"),
            ("user", "确认"),
            ("bot", "🎉 打包完成，正在发送 10 个文件…"),
            ("tip", "最后一包会少于设定值，属正常"),
        ],
    },
    {
        "key": "zip", "title": "解压Zip提取TXT", "clock": "09:31",
        "steps": [
            ("bot", "请发送 zip 压缩包，我会把里面的 txt 都提取出来。"),
            ("user", "上传 资料.zip"),
            ("bot", "✅ 压缩包里有 6 个 txt，共 82,410 行"),
            ("bot", "要分开给你，还是合并成一个文件？"),
            ("user", "合并成一个"),
            ("bot", "🎉 已合并：资料_合并.txt（82,410 行）"),
        ],
    },
    {
        "key": "vcf", "title": "号码转VCF", "clock": "09:44",
        "steps": [
            ("bot", "请发送号码文件（一行一个）。"),
            ("user", "上传 名单.txt（3,000 个号）"),
            ("bot", "✅ 已识别 3,000 个号码，正在生成通讯录…"),
            ("bot", "📇 名单.vcf（3,000 个联系人）"),
            ("tip", "安卓/苹果都能直接导入 .vcf"),
        ],
    },
    {
        "key": "dedup", "title": "号码去重", "clock": "09:52",
        "steps": [
            ("bot", "请发送要处理的文件（支持多个）。"),
            ("user", "上传 名单A.txt + 名单B.txt"),
            ("bot", "🔍 正在去重…"),
            ("bot", "✅ 原来 100,000 个\n去重后 87,300 个\n删掉重复 12,700 个"),
            ("bot", "📄 去重结果.txt"),
        ],
    },
    {
        "key": "extract", "title": "提取手机号", "clock": "10:03",
        "steps": [
            ("bot", "请发送文本或文件，我把里面的手机号挑出来。"),
            ("user", "上传 聊天记录.txt（混着文字）"),
            ("bot", "🔍 正在提取…"),
            ("bot", "✅ 提取到 1,284 个手机号（已去重）\n📄 手机号.txt"),
            ("tip", "支持 11 位手机号、+86、带空格横杠"),
        ],
    },
    {
        "key": "addcode", "title": "加区号", "clock": "10:11",
        "steps": [
            ("bot", "请发送号码文件，然后选或输入区号。"),
            ("user", "上传 名单.txt"),
            ("bot", "选择区号：+86 / +1 / +44 / 更多 / 自己输入"),
            ("user", "+86"),
            ("bot", "✅ 已给 47,300 个号码加上 +86\n📄 名单_+86.txt"),
        ],
    },
    {
        "key": "classify", "title": "号码分类", "clock": "10:22",
        "steps": [
            ("bot", "请发送号码文件。"),
            ("user", "上传 全国名单.txt（200,000 个）"),
            ("bot", "要按什么分？运营商 / 省份 / 城市"),
            ("user", "运营商"),
            ("bot", "🎉 分类完成：\n· 移动 82,310\n· 联通 61,240\n· 电信 54,050\n· 其他 2,400"),
            ("bot", "已按分类发送文件…"),
        ],
    },
    {
        "key": "phonecheck", "title": "空号检测", "clock": "10:35",
        "steps": [
            ("bot", "请发送要检测的号码文件。"),
            ("user", "上传 名单.txt（11,437 个）"),
            ("bot", "⏳ 正在检测，进度会在这条消息更新…"),
            ("bot", "进度：2,000 / 11,437（17%）"),
            ("bot", "✅ 检测完成！\n· 活跃号 1,316\n· 空号 8,902\n· 沉默号 1,219\n📄 结果文件已发送"),
        ],
    },
    {
        "key": "merge", "title": "合并文本", "clock": "10:47",
        "steps": [
            ("bot", "发 txt 文件，或点「用消息合并」直接发文字。"),
            ("user", "第一条消息\n第二条消息"),
            ("bot", "📥 已收 2 条（共 2 行），继续发或点合并成 txt"),
            ("user", "合并成 txt"),
            ("bot", "请发送导出文件名，或点跳过。"),
            ("user", "客户名单"),
            ("bot", "✅ 完成！📄 客户名单.txt（2 行）"),
        ],
    },
    {
        "key": "sort", "title": "催收分包", "clock": "11:02",
        "steps": [
            ("bot", "请发送名单文件（带表头）。"),
            ("user", "上传 催收名单.txt"),
            ("bot", "要按哪个字段分包？地区 / 金额 / 逾期天数"),
            ("user", "地区"),
            ("bot", "🎉 分好了：北京 2,301 / 上海 1,880 / 广州 1,204 … 共 18 个文件"),
        ],
    },
    {
        "key": "plate", "title": "车牌分包", "clock": "11:14",
        "steps": [
            ("bot", "请发送车牌文件（一行一个）。"),
            ("user", "上传 车牌.txt（8,200 个）"),
            ("bot", "🎉 分好了：\n· 京 1,204\n· 沪 980\n· 粤 1,530\n· 其他 4,486"),
        ],
    },
    {
        "key": "xlsx", "title": "Excel转txt", "clock": "11:25",
        "steps": [
            ("bot", "请发送 .xlsx 文件。"),
            ("user", "上传 客户表.xlsx"),
            ("bot", "✅ 读到 12,400 行，其中有一列像手机号"),
            ("bot", "要提取哪一列？A / B / C"),
            ("user", "A 列"),
            ("bot", "✅ 已导出：客户表_txt.txt（12,400 个号码）"),
        ],
    },
    {
        "key": "wash", "title": "洗数据", "clock": "11:38",
        "steps": [
            ("bot", "选择类型：苹果 iMessage / 苹果iM撞库"),
            ("user", "苹果 iMessage"),
            ("bot", "请发送要洗的文件（可多选）。"),
            ("user", "上传 2.4.txt（24,103 行）"),
            ("bot", "⏳ 正在处理，进度会在这条消息上更新…"),
            ("bot", "进度：0/1 请耐心等待。"),
            ("bot", "✅ 洗好了！📄 2.4_安卓_13614.txt\n（苹果那份会单独发过来）"),
            ("tip", "撞库更快：只查本地库，几秒出结果"),
        ],
    },
    {
        "key": "lottery", "title": "抽奖中心", "clock": "11:50",
        "steps": [
            ("bot", "🎁 你有 3 次抽奖机会"),
            ("user", "立即抽奖"),
            ("bot", "🎰 转盘转动中…"),
            ("bot", "🎉 恭喜抽中：洗数据余额 ¥5.0000！\n已到账，可在会员中心查看"),
        ],
    },
    {
        "key": "membership", "title": "会员中心", "clock": "12:02",
        "steps": [
            ("bot", "👤 会员信息"),
            ("user", "会员中心"),
            ("bot", "· 会员：51 天\n· 洗数据余额：¥30,703.8155\n· 用户余额：¥0.0000"),
        ],
    },
    {
        "key": "buy", "title": "购买会员", "clock": "12:15",
        "steps": [
            ("bot", "选择套餐：月卡 / 季卡 / 年卡"),
            ("user", "月卡"),
            ("bot", "💰 应付 ¥xx，点「去支付」"),
            ("user", "付款完成"),
            ("bot", "✅ 支付成功！会员已开通\n到期时间：2027-01-07 12:00"),
        ],
    },
    {
        "key": "tutorial", "title": "全功能总览", "clock": "12:30",
        "steps": [
            ("bot", "支持：文件切割 / 号码拆包 / 解压 / 重命名\n转VCF / 去重 / 提取手机号 / 加区号"),
            ("bot", "号码分类 / 空号检测 / 合并文本 / 催收分包\n车牌分包 / Excel转txt / 洗数据"),
            ("bot", "抽奖中心 / 会员中心 / 购买会员"),
            ("tip", "上传即处理，结果秒回"),
        ],
    },
]


def main(argv: list[str]) -> int:
    os.makedirs(OUT, exist_ok=True)
    wanted = set(argv) if argv else None
    made = []
    for feat in FEATURES:
        if wanted and feat["key"] not in wanted:
            continue
        path = os.path.join(OUT, f"{feat['key']}.gif")
        save_gif(feat, path)
        size = os.path.getsize(path) // 1024
        made.append((feat["key"], feat["title"], size))
        print(f"✅ {feat['title']}  {size} KB  → {path}")

    # 预览页
    page = [
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<title>使用教程</title><style>",
        "body{margin:0;background:#eef4fb;font-family:-apple-system,'PingFang SC',sans-serif;color:#12233a}",
        "h1{font-size:22px;padding:22px 22px 6px}p.sub{padding:0 22px 14px;color:#5b6c87;font-size:13px}",
        ".grid{display:grid;gap:18px;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));padding:0 22px 40px}",
        ".card{background:#fff;border-radius:18px;padding:14px;box-shadow:0 10px 30px -18px rgba(20,50,90,.5)}",
        ".card img{width:100%;border-radius:12px;display:block}",
        ".card b{display:block;margin-top:10px;font-size:14px}",
        "</style></head><body><h1>错落雨 · 动画使用教程</h1>",
        "<p class='sub'>每个功能一段 GIF，直接在 Telegram 里长按可转发。</p><div class='grid'>",
    ]
    for key, title, _size in made:
        page.append(
            f"<div class='card'><img src='{key}.gif' alt='{title}'><b>{title}</b></div>"
        )
    page.append("</div></body></html>")
    with open(os.path.join(OUT, "index.html"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(page))
    print(f"\n共 {len(made)} 个 GIF，预览页：{os.path.join(OUT, 'index.html')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
