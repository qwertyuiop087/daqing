"""把每个功能渲染成「高级感」竖屏视频（1080×1920 / 30fps / 带背景音乐）。

用法：
    python tools/make_videos.py            # 全部
    python tools/make_videos.py wash split # 指定

输出：docs/videos/<key>.mp4
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "docs", "videos")
CACHE = os.path.join(tempfile.gettempdir(), "dq_video_cache")

W, H = 1080, 1920
FPS = 30

FONT_B = r"C:\Windows\Fonts\msyhbd.ttc"
FONT_R = r"C:\Windows\Fonts\msyh.ttc"

# ---------- 配色（深色高级风） ----------
BG_TOP = (7, 11, 20)
BG_BOT = (13, 20, 35)
INK = (232, 238, 249)
INK_DIM = (147, 164, 191)
ACCENT_A = (124, 92, 255)      # 紫
ACCENT_B = (34, 211, 238)      # 青
GLASS = (255, 255, 255, 16)
GLASS_EDGE = (255, 255, 255, 38)


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONT_B if bold else FONT_R, size)


F_TITLE = font(96, True)
F_SUB = font(38)
F_NAME = font(40, True)
F_SMALL = font(28)
F_BODY = font(40)
F_TIME = font(24)
F_PILL = font(32, True)
F_OUT = font(56, True)


def _ease(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _clean(text: str) -> str:
    for e in "✅🎉🔍⏳📇📄🎁🎰💰👤📥📤🤖🧑⭐":
        text = text.replace(e, "")
    return text.strip()


# ---------- 背景（缓存） ----------
_BG_CACHE: dict[tuple[int, int], Image.Image] = {}


def _radial(size: tuple[int, int], center: tuple[float, float], radius: float, color, strength: float):
    w, h = size
    img = Image.new("L", size, 0)
    d = ImageDraw.Draw(img)
    cx, cy = center
    steps = 26
    for i in range(steps, 0, -1):
        t = i / steps
        r = radius * t
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=int(255 * (1 - t) ** 2))
    img = img.filter(ImageFilter.GaussianBlur(60))
    layer = Image.new("RGBA", size, color + (0,))
    layer.putalpha(img.point(lambda v: int(v * strength)))
    return layer


def background() -> Image.Image:
    key = (W, H)
    if key in _BG_CACHE:
        return _BG_CACHE[key].copy()

    img = Image.new("RGB", (W, H), BG_TOP)
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        d.line(
            [(0, y), (W, y)],
            fill=(
                int(_lerp(BG_TOP[0], BG_BOT[0], t)),
                int(_lerp(BG_TOP[1], BG_BOT[1], t)),
                int(_lerp(BG_TOP[2], BG_BOT[2], t)),
            ),
        )
    img = img.convert("RGBA")
    img = Image.alpha_composite(img, _radial((W, H), (140, 240), 780, ACCENT_A, 0.55))
    img = Image.alpha_composite(img, _radial((W, H), (W - 120, H - 260), 900, ACCENT_B, 0.38))

    # 细网格，增加质感
    grid = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grid)
    for x in range(0, W, 90):
        gd.line((x, 0, x, H), fill=(255, 255, 255, 6))
    for y in range(0, H, 90):
        gd.line((0, y, W, y), fill=(255, 255, 255, 6))
    img = Image.alpha_composite(img, grid)

    # 四周压暗，聚焦中间
    vig = Image.new("L", (W, H), 0)
    vd = ImageDraw.Draw(vig)
    vd.ellipse((-W * 0.25, -H * 0.12, W * 1.25, H * 1.12), fill=255)
    vig = vig.filter(ImageFilter.GaussianBlur(180))
    dark = Image.new("RGBA", (W, H), (0, 0, 0, 255))
    dark.putalpha(vig.point(lambda v: int((255 - v) * 0.55)))
    img = Image.alpha_composite(img, dark)

    _BG_CACHE[key] = img
    return img.copy()


# ---------- 气泡 ----------
_SHADOW_CACHE: dict[tuple[int, int], Image.Image] = {}


def _shadow(w: int, h: int, radius: int = 30) -> Image.Image:
    key = (w, h)
    if key in _SHADOW_CACHE:
        return _SHADOW_CACHE[key]
    pad = 40
    img = Image.new("L", (w + pad * 2, h + pad * 2), 0)
    ImageDraw.Draw(img).rounded_rectangle(
        (pad, pad, pad + w, pad + h), radius=radius, fill=170
    )
    img = img.filter(ImageFilter.GaussianBlur(22))
    shadow = Image.new("RGBA", img.size, (0, 0, 0, 255))
    shadow.putalpha(img)
    _SHADOW_CACHE[key] = shadow
    return shadow


def _wrap(draw, text: str, fnt, max_w: int) -> list[str]:
    lines: list[str] = []
    for para in _clean(str(text)).split("\n"):
        if not para:
            lines.append("")
            continue
        cur = ""
        for ch in para:
            if draw.textlength(cur + ch, font=fnt) <= max_w:
                cur += ch
            else:
                lines.append(cur)
                cur = ch
        lines.append(cur)
    return lines or [""]


def _grad(size: tuple[int, int], a=ACCENT_A, b=ACCENT_B) -> Image.Image:
    w, h = size
    img = Image.new("RGBA", size)
    d = ImageDraw.Draw(img)
    for x in range(w):
        t = x / max(1, w - 1)
        d.line([(x, 0), (x, h)], fill=(
            int(_lerp(a[0], b[0], t)), int(_lerp(a[1], b[1], t)), int(_lerp(a[2], b[2], t)), 255
        ))
    return img


def bubble_size(text: str, outgoing: bool) -> tuple[int, int, list[str]]:
    scratch = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    max_w = 760
    lines = _wrap(scratch, text, F_BODY, max_w - 76)
    tw = max((scratch.textlength(l, font=F_BODY) for l in lines), default=0)
    bw = int(min(max_w, max(240, tw + 76)))
    bh = int(len(lines) * (F_BODY.size + 16) + 54 + 34)
    return bw, bh, lines


def draw_bubble(img: Image.Image, x: int, y: int, text: str, outgoing: bool, alpha: float,
                scale: float, _clock: str = "12:30"):
    bw, bh, lines = bubble_size(text, outgoing)
    sw, sh = int(bw * scale), int(bh * scale)
    layer = Image.new("RGBA", (bw + 80, bh + 80), (0, 0, 0, 0))

    sh_img = _shadow(bw, bh)
    layer.alpha_composite(sh_img, (8, 14))

    body = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    bd = ImageDraw.Draw(body)
    if outgoing:
        body.alpha_composite(_grad((bw, bh)), (0, 0))
        mask = Image.new("L", (bw, bh), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, bw, bh), radius=30, fill=255)
        body.putalpha(mask)
        text_color = (12, 18, 32)
    else:
        bd.rounded_rectangle((0, 0, bw - 1, bh - 1), radius=30, fill=(255, 255, 255, 18), outline=GLASS_EDGE, width=2)
        text_color = INK

    d = ImageDraw.Draw(body)
    ty = 26
    for line in lines:
        d.text((38, ty), line, font=F_BODY, fill=text_color)
        ty += F_BODY.size + 16
    stamp = _clock or "12:30"
    stamp_x = bw - 38 - d.textlength(stamp, font=F_TIME)
    d.text((stamp_x, ty + 2), stamp, font=F_TIME,
           fill=(40, 55, 80) if outgoing else INK_DIM)
    if outgoing:
        # 已读双勾
        tx = stamp_x - 40
        ty2 = ty + 10
        for dx in (0, 12):
            d.line((tx + dx, ty2 + 6, tx + dx + 4, ty2 + 11), fill=(30, 60, 90), width=3)
            d.line((tx + dx + 4, ty2 + 11, tx + dx + 12, ty2 - 2), fill=(30, 60, 90), width=3)

    if scale != 1.0:
        body = body.resize((max(1, sw), max(1, sh)), Image.LANCZOS)

    if alpha < 1.0:
        a = body.getchannel("A").point(lambda v: int(v * alpha))
        body.putalpha(a)

    layer.alpha_composite(body, (40, 40))
    img.alpha_composite(layer, (int(x) - 40, int(y) - 40))


def draw_typing(img: Image.Image, x: int, y: int, phase: int, alpha: float):
    w, h = 150, 96
    layer = Image.new("RGBA", (w + 60, h + 60), (0, 0, 0, 0))
    layer.alpha_composite(_shadow(w, h, 26), (6, 12))
    d = ImageDraw.Draw(layer)
    d.rounded_rectangle((30, 30, 30 + w, 30 + h), radius=26,
                        fill=(255, 255, 255, 18), outline=GLASS_EDGE, width=2)
    for i in range(3):
        cx = 30 + 46 + i * 30
        cy = 30 + h // 2
        lit = (phase % 3) == i
        r = 10 if lit else 7
        color = (170, 200, 255, 255) if lit else (120, 140, 170, 220)
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=color)
    if alpha < 1:
        a = layer.getchannel("A").point(lambda v: int(v * alpha))
        layer.putalpha(a)
    img.alpha_composite(layer, (x - 30, y - 30))


def draw_pill(img: Image.Image, y: int, text: str, alpha: float = 1.0):
    d = ImageDraw.Draw(img)
    tw = d.textlength(text, font=F_PILL)
    w = int(tw + 80)
    x = (W - w) // 2
    layer = Image.new("RGBA", (W, 120), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    ld.rounded_rectangle((x, 20, x + w, 84), radius=32,
                         fill=(255, 255, 255, 12), outline=GLASS_EDGE, width=2)
    ld.text((x + 40, 34), text, font=F_PILL, fill=INK_DIM)
    if alpha < 1:
        a = layer.getchannel("A").point(lambda v: int(v * alpha))
        layer.putalpha(a)
    img.alpha_composite(layer, (0, y - 20))


# ---------- 固定 UI ----------
def draw_topsbar(img: Image.Image):
    d = ImageDraw.Draw(img)
    d.text((72, 44), "9:41", font=font(34, True), fill=INK)
    for i, h in enumerate((16, 24, 32)):
        d.rounded_rectangle((W - 210 + i * 26, 78 - h, W - 196 + i * 26, 78), radius=3, fill=INK)
    d.rounded_rectangle((W - 118, 46, W - 72, 80), radius=8, outline=INK_DIM, width=3)
    d.rounded_rectangle((W - 72, 56, W - 66, 70), radius=3, fill=INK_DIM)


def draw_header(img: Image.Image):
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    # 头像
    ax, ay, s = 96, 168, 96
    avatar = _grad((s, s))
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, s, s), radius=28, fill=255)
    avatar.putalpha(mask)
    img.alpha_composite(avatar, (ax, ay))
    d.text((ax + 30, ay + 20), "雨", font=font(48, True), fill=(255, 255, 255))
    d.text((ax + s + 28, ay + 2), "错落雨号码处理机器人", font=F_NAME, fill=INK)
    d.text((ax + s + 28, ay + 54), "机器人 · 在线", font=F_SMALL, fill=INK_DIM)
    # 右侧状态点
    d.ellipse((W - 108, ay + 40, W - 88, ay + 60), fill=(52, 211, 153))
    d.line((48, 300, W - 48, 300), fill=(255, 255, 255, 30), width=2)
    img.alpha_composite(overlay)


def draw_input(img: Image.Image):
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    top = H - 190
    d.rounded_rectangle((56, top, W - 56, H - 60), radius=48, fill=(255, 255, 255, 12),
                        outline=(255, 255, 255, 30), width=2)
    d.text((132, top + 40), "输入消息…", font=font(36), fill=(116, 132, 160))
    # 左边加号
    cx, cy = 96, top + 66
    d.rounded_rectangle((cx - 18, cy - 3, cx + 18, cy + 3), radius=3, fill=(140, 158, 190))
    d.rounded_rectangle((cx - 3, cy - 18, cx + 3, cy + 18), radius=3, fill=(140, 158, 190))
    # 右边麦克风
    mx = W - 108
    d.ellipse((mx - 16, cy - 22, mx + 16, cy + 10), outline=(140, 158, 190), width=4)
    d.line((mx, cy + 10, mx, cy + 24), fill=(140, 158, 190), width=4)
    d.line((mx - 12, cy + 24, mx + 12, cy + 24), fill=(140, 158, 190), width=4)
    img.alpha_composite(overlay)


def draw_progress(img: Image.Image, p: float):
    d = ImageDraw.Draw(img)
    bar = _grad((W, 6)).resize((max(1, int(W * p)), 6), Image.LANCZOS) if p > 0 else None
    if bar:
        img.alpha_composite(bar, (0, H - 6))
    d.line((0, H - 6, W, H - 6), fill=(255, 255, 255, 22), width=6)


def draw_watermark(img: Image.Image):
    d = ImageDraw.Draw(img)
    txt = "CUOLUOYU · 错落雨"
    tw = d.textlength(txt, font=font(24))
    d.text((W - 72 - tw, H - 260), txt, font=font(24), fill=(120, 138, 168))


# ---------- 场景 ----------
STEPS_DEFAULT = [
    ("bot", "请发送要切割的文件，并告诉我要切成几份。"),
    ("user", "上传 名单.txt（100,000 行）\\n然后发：10"),
    ("bot", "已收到：名单.txt（100,000 行）\\n每份约 10,000 行，确认切割吗？"),
    ("user", "确认"),
    ("bot", "切割完成！已生成 10 个文件，正在发送…"),
    ("tip", "切出来的文件自动加序号，原文件不变"),
]

FEATURES: list[dict] = json.load(open(os.path.join(ROOT, "tools", "video_scripts.json"), encoding="utf-8"))


def layout(text: str) -> tuple[int, list[int]]:
    """返回气泡高度。"""
    _bw, bh, _lines = bubble_size(text, False)
    return bh


def build_timeline(steps: list[tuple[str, str]]) -> list[dict]:
    """把脚本展开成时间轴槽位（每槽位：开始时间、类型、文本、动画时长）。"""
    t = 0.0
    slots = []
    clock = 12 * 60 + 30
    for who, text in steps:
        clock += 1
        stamp = f"{clock // 60:02d}:{clock % 60:02d}"
        if who == "tip":
            slots.append({"who": "tip", "text": text, "start": t, "clock": stamp, "typing": 0.0, "reveal": 0.45, "hold": 0.7})
            t += 0.45 + 0.7
        elif who == "bot":
            slots.append({"who": "bot", "text": text, "start": t, "clock": stamp, "typing": 1.0, "reveal": 0.4, "hold": 0.55})
            t += 1.0 + 0.4 + 0.55
        else:
            slots.append({"who": "user", "text": text, "start": t, "clock": stamp, "typing": 0.0, "reveal": 0.4, "hold": 0.45})
            t += 0.4 + 0.45
    return slots


def render_frames(feature: dict):
    steps = [(s[0], s[1]) for s in feature["steps"]]
    slots = build_timeline(steps)

    # 预排版：每件东西在内容坐标里的 y
    y = 0
    items = []
    for slot in slots:
        if slot["who"] == "tip":
            h = 120
        else:
            h = bubble_size(slot["text"], slot["who"] == "user")[1] + 34
        items.append({"slot": slot, "y": y, "h": h})
        y += h
    content_h = y

    view_top, view_bottom = 340, H - 210
    visible_h = view_bottom - view_top
    max_scroll = max(0, content_h - visible_h)

    intro_t = 1.6
    outro_t = 1.8
    body_t = slots[-1]["start"] + slots[-1]["typing"] + slots[-1]["reveal"] + slots[-1]["hold"] + 0.6
    total_t = intro_t + body_t + outro_t
    frames = int(total_t * FPS)

    scroll = 0.0
    for f in range(frames):
        t = f / FPS
        if t < intro_t:
            yield _intro_frame(t / intro_t, feature) if False else _frame_intro(feature, t / intro_t)
            continue
        if t > intro_t + body_t:
            yield _frame_outro(feature, (t - intro_t - body_t) / outro_t)
            continue

        bt = t - intro_t
        img = background()
        draw_topsbar(img)
        draw_header(img)

        # 计算这一时刻应该滚动到哪
        shown = [it for it in items if bt >= it["slot"]["start"]]
        target_scroll = 0.0
        if shown:
            bottom = shown[-1]["y"] + shown[-1]["h"]
            target_scroll = min(max_scroll, max(0, bottom - visible_h + 60))
        scroll += (target_scroll - scroll) * 0.22
        bottom_anchor = max(0, visible_h - content_h)

        for it in items:
            slot = it["slot"]
            local = bt - slot["start"]
            if local < 0:
                continue
            if slot["who"] == "tip":
                a = _ease(local / slot["reveal"])
                draw_pill(img, int(view_top + bottom_anchor + it["y"] - scroll), slot["text"], a)
                continue
            wait_s = slot["typing"]
            y = int(view_top + bottom_anchor + it["y"] - scroll)
            x = 72 if slot["who"] == "bot" else W - 72 - bubble_size(slot["text"], True)[0]
            if local < wait_s:
                # 正在输入
                if slot["who"] == "bot":
                    draw_typing(img, 60, y + 6, int(local * 6) % 3, 1.0)
                continue
            k = (local - wait_s) / slot["reveal"]
            e = _ease(k)
            alpha = min(1.0, 0.15 + e)
            scale = _lerp(0.965, 1.0, e)
            draw_bubble(img, x, y + int(_lerp(28, 0, e)), slot["text"], slot["who"] == "user", alpha,
                        scale, slot.get("clock", "12:30"))

        draw_input(img)
        draw_watermark(img)
        draw_progress(img, t / total_t)
        yield img.convert("RGB")


def _frame_intro(feature: dict, p: float) -> Image.Image:
    img = background()
    draw_topsbar(img)
    e = _ease(p)
    # 品牌块
    s = int(_lerp(120, 168, e))
    bx, by = (W - s) // 2, int(_lerp(760, 640, e))
    mark = _grad((s, s))
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, s, s), radius=int(s * 0.28), fill=255)
    mark.putalpha(mask)
    img.alpha_composite(mark, (bx, by))
    d = ImageDraw.Draw(img)
    d.text((bx + s * 0.3, by + s * 0.18), "雨", font=font(int(s * 0.55), True), fill=(255, 255, 255))

    # 标题
    a = _ease(max(0.0, (p - 0.25) / 0.75))
    title = feature["title"]
    tw = d.textlength(title, font=F_TITLE)
    layer = Image.new("RGBA", (W, 260), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    ld.text(((W - tw) / 2, 40), title, font=F_TITLE, fill=INK)
    if a < 1:
        layer.putalpha(layer.getchannel("A").point(lambda v: int(v * a)))
    img.alpha_composite(layer, (0, int(880 + (1 - a) * 40)))

    # 副标题
    a2 = _ease(max(0.0, (p - 0.45) / 0.55))
    sub = "错落雨 · 使用教程"
    sw = d.textlength(sub, font=F_SUB)
    layer2 = Image.new("RGBA", (W, 100), (0, 0, 0, 0))
    ImageDraw.Draw(layer2).text(((W - sw) / 2, 20), sub, font=F_SUB, fill=INK_DIM)
    if a2 < 1:
        layer2.putalpha(layer2.getchannel("A").point(lambda v: int(v * a2)))
    img.alpha_composite(layer2, (0, int(1040 + (1 - a2) * 30)))

    # 渐变横线扫过
    line_w = int(_lerp(0, 420, _ease(max(0, (p - 0.5) / 0.5))))
    if line_w > 0:
        bar = _grad((line_w, 6)).resize((line_w, 6))
        img.alpha_composite(bar, ((W - line_w) // 2, 1140))

    draw_watermark(img)
    draw_progress(img, p * 0.06)
    return img.convert("RGB")


def _frame_outro(feature: dict, p: float) -> Image.Image:
    img = background()
    draw_topsbar(img)
    e = _ease(p)
    d = ImageDraw.Draw(img)
    # 勾选圆环
    cx, cy, r = W // 2, 780, 96
    d.ellipse((cx - r, cy - r, cx + r, cy + r), outline=ACCENT_B, width=6)
    d.line((cx - 40, cy + 2, cx - 8, cy + 34), fill=ACCENT_B, width=12)
    d.line((cx - 8, cy + 34, cx + 46, cy - 30), fill=ACCENT_B, width=12)

    title = "上传即处理 · 结果秒回"
    tw = d.textlength(title, font=F_OUT)
    layer = Image.new("RGBA", (W, 140), (0, 0, 0, 0))
    ImageDraw.Draw(layer).text(((W - tw) / 2, 30), title, font=F_OUT, fill=INK)
    if e < 1:
        layer.putalpha(layer.getchannel("A").point(lambda v: int(v * e)))
    img.alpha_composite(layer, (0, int(930 + (1 - e) * 30)))

    handle = "t.me/sechou_bot · cuoluoyu.com"
    hw = d.textlength(handle, font=F_SUB)
    layer2 = Image.new("RGBA", (W, 90), (0, 0, 0, 0))
    ImageDraw.Draw(layer2).text(((W - hw) / 2, 20), handle, font=F_SUB, fill=INK_DIM)
    if e < 1:
        layer2.putalpha(layer2.getchannel("A").point(lambda v: int(v * e)))
    img.alpha_composite(layer2, (0, 1040))

    draw_watermark(img)
    draw_progress(img, 0.98 + 0.02 * e)
    return img.convert("RGB")


def ffmpeg_exe() -> str:
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        exe = shutil.which("ffmpeg")
        if not exe:
            raise SystemExit("找不到 ffmpeg：请 pip install imageio-ffmpeg")
        return exe


def music_for(seconds: float, seed: int) -> str:
    import music

    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"music_{int(seconds)}_{seed}.wav")
    if not os.path.exists(path):
        music.write_wav(path, max(6.0, seconds + 0.5), seed=seed)
    return path


def make_video(feature: dict, seed: int = 1) -> str:
    os.makedirs(OUT, exist_ok=True)
    out_path = os.path.join(OUT, f"{feature['key']}.mp4")

    steps = [(s[0], s[1]) for s in feature["steps"]]
    slots = build_timeline(steps)
    duration = 1.6 + slots[-1]["start"] + slots[-1]["typing"] + slots[-1]["reveal"] + slots[-1]["hold"] + 0.6 + 1.8
    wav = music_for(duration, seed)

    cmd = [
        ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "pipe:0",
        "-i", wav,
        "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-shortest",
        "-movflags", "+faststart",
        out_path,
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for frame in render_frames(feature):
            proc.stdin.write(frame.tobytes())
    finally:
        proc.stdin.close()
        proc.wait()
    if proc.returncode != 0:
        raise SystemExit(f"ffmpeg 失败：{feature['key']}")
    return out_path


def write_gallery() -> None:
    """给成品视频生成一个可点开就播的索引页。"""
    page = [
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        "<title>错落雨 · 视频教程</title><style>",
        "body{margin:0;background:#070b14;color:#e8eef9;font-family:-apple-system,'PingFang SC',sans-serif}",
        "h1{padding:26px 24px 4px;font-size:24px}",
        "p.sub{padding:0 24px 18px;color:#93a4bf;font-size:13px}",
        ".grid{display:grid;gap:18px;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));padding:0 24px 48px}",
        ".card{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.12);border-radius:20px;overflow:hidden}",
        "video{width:100%;display:block;background:#000}",
        "b{display:block;padding:12px 14px 14px;font-size:14px}",
        "</style></head><body><h1>错落雨 · 动画视频教程</h1>",
        "<p class='sub'>1080×1920 竖屏 · 带背景音乐 · 可直接发朋友圈 / 视频号</p><div class='grid'>",
    ]
    for feat in FEATURES:
        f = os.path.join(OUT, f"{feat['key']}.mp4")
        if os.path.exists(f):
            page.append(
                f"<div class='card'><video src='{feat['key']}.mp4' controls loop muted playsinline></video>"
                f"<b>{feat['title']}</b></div>"
            )
    page.append("</div></body></html>")
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "index.html"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(page))


def main(argv: list[str]) -> int:
    wanted = set(argv) if argv else None
    todo = [f for f in FEATURES if not wanted or f["key"] in wanted]
    for i, feat in enumerate(todo):
        path = make_video(feat, seed=i + 1)
        size = os.path.getsize(path) / 1024 / 1024
        print(f"✅ {feat['title']}  {size:.1f} MB  → {path}")
    write_gallery()
    print(f"\n共 {len(todo)} 个视频，输出目录：{OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
