#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
律师函 · 整页高清重建批量生成（Pillow）

思路：不再在低分辨率原图上擦字重写，而是按原版式把整页文字重新排一遍，
      印章从原图提取后等比放大，输出 A4 300dpi 的清晰 PNG / PDF。

用法：
    python batch_letter_hq.py --template template.png --csv data_sample.csv --out output_hq
    python batch_letter_hq.py --template template.png --csv data_sample.csv --out output_hq --pdf --merge

数据表（csv/xlsx/txt，可只写需要改的列；空值=用模板默认值）：
    姓名,称谓,债权机构,借款本金,身份证号,银行卡号,年份,编号,日期,公司名称,信用代码,联系地址,官方网址,备用网址,输出文件名

txt 支持三种写法：
  1) 表格：首行表头，逗号/Tab/分号/竖线分隔（推荐，可只写需要的列）
  2) 纯姓名：一行一个姓名（其余字段用默认值）
  3) 字段=值：每行“字段=值”或“字段：值”（一行内可用 Tab 分隔多个字段），
     多条记录之间用空行分隔
"""

from __future__ import annotations

import argparse
import csv
import io
import re
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

# ---------------------------------------------------------------------------
# 页面与坐标（基准：485x739 的样张，等比放大到 A4 高度）
# ---------------------------------------------------------------------------
PAGE_W_MM, PAGE_H_MM = 210.0, 297.0
REF_W, REF_H = 485, 739
PT_PER_MM = 72.0 / 25.4
S = (PAGE_H_MM * PT_PER_MM) / REF_H            # pt / 基准像素
X0_PT = (PAGE_W_MM * PT_PER_MM - REF_W * S) / 2  # 水平居中偏移

# 颜色
BLACK = (0, 0, 0)
RED = (205, 0, 18)
TITLE_RED = (230, 0, 18)
BLUE = (40, 105, 170)
WHITE = (255, 255, 255)

# 模板风格（在模板同名 JSON 里用 "style" 指定）
# top_title/main_title: (文字, 字体key, 字号pt, 颜色, 顶部y)
# rules: [(y, 线宽基准px, 颜色), ...]；dy: 抬头以下内容整体下移量
STYLE_PRESETS = {
    "classic": {
        "top_title": ("律师事务所", "title", 24, TITLE_RED, 13),
        "rules": [(44, 1.7, TITLE_RED)],
        "main_title": None,
        "docno_top": 53,
        "dy": 0,
    },
    "redhead": {
        "top_title": ("律师事务所文件", "title", 22, TITLE_RED, 10),
        "rules": [(36, 2.2, TITLE_RED)],
        "main_title": ("律师函", "title", 30, BLACK, 43),
        "docno_top": 74,
        "dy": 21,
    },
    "double": {
        "top_title": ("律师事务所", "title", 22, TITLE_RED, 10),
        "rules": [(37, 1.8, TITLE_RED), (41, 0.8, TITLE_RED)],
        "main_title": ("律师函", "title", 26, TITLE_RED, 46),
        "docno_top": 75,
        "dy": 22,
    },
    "minimal": {
        "top_title": ("律师事务所", "title", 22, BLACK, 10),
        "rules": [(36, 1.0, TITLE_RED)],
        "main_title": ("律师函", "title", 28, TITLE_RED, 43),
        "docno_top": 74,
        "dy": 21,
    },
}

# 字体：优先项目内置 assets/fonts（保证 Railway / Windows 渲染一致），再退回系统字体
BASE_DIR = Path(__file__).resolve().parent
LOCAL_FONTS = BASE_DIR / "assets" / "fonts"
FONT_CANDIDATES = {
    # 黑体（一级标题）
    "heil": [str(LOCAL_FONTS / "simhei.ttf"), r"C:\Windows\Fonts\simhei.ttf",
             "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
             "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
             r"C:\Windows\Fonts\msyhbd.ttc"],
    # 宋体
    "song": [str(LOCAL_FONTS / "simsun.ttc"), r"C:\Windows\Fonts\simsun.ttc",
             "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
             "/usr/share/fonts/truetype/arphic/uming.ttc"],
    # 仿宋：优先用仿宋_GB2312（若系统装了），否则内置 simfang
    "fang": [r"C:\Windows\Fonts\FangSong_GB2312.ttf", str(LOCAL_FONTS / "simfang.ttf"),
             r"C:\Windows\Fonts\simfang.ttf", str(LOCAL_FONTS / "simsun.ttc"),
             "/usr/share/fonts/truetype/arphic/uming.ttc"],
    # 标题：优先小标宋/中宋（若系统装了），否则用宋体 + 描边模拟粗宋
    "title": [r"C:\Windows\Fonts\FZXBSJW.TTF", r"C:\Windows\Fonts\FZXiaoBiaoSong-B05S.ttf",
              r"C:\Windows\Fonts\方正小标宋简体.ttf", r"C:\Windows\Fonts\STZHONGS.TTF",
              str(LOCAL_FONTS / "simsun.ttc"),
              "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
              "/usr/share/fonts/truetype/arphic/uming.ttc"],
    # 西文与数字（网址等）
    "times": [str(LOCAL_FONTS / "times.ttf"), r"C:\Windows\Fonts\times.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
              "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
              r"C:\Windows\Fonts\arial.ttf"],
}

ALIASES = {
    "name":     ["姓名", "名字", "name", "债务人", "借款人"],
    "salute":   ["称谓", "称呼", "salutation", "mr_ms"],
    "creditor": ["债权机构", "借款平台", "平台", "机构", "creditor"],
    "amount":   ["借款本金", "借款金额", "贷款金额", "欠款金额", "本金", "金额", "amount"],
    "idno":     ["身份证号", "身份证", "证件号", "id", "idno"],
    "cardno":   ["银行卡号", "银行卡", "卡号", "bankcard", "card"],
    "phone":    ["手机号", "手机号码", "手机", "电话", "联系电话", "phone", "mobile", "tel"],
    "year":     ["年份", "年度", "year"],
    "no":       ["编号", "函号", "number", "no"],
    "date":     ["日期", "发函日期", "date"],
    "company":  ["公司名称", "落款公司", "公司", "company"],
    "credit":   ["信用代码", "统一社会信用代码", "credit", "uscc"],
    "address":  ["联系地址", "地址", "address"],
    "url1":     ["官方网址", "官方联系网址", "网址", "url1", "url"],
    "url2":     ["备用网址", "备用官方网址", "备用", "url2"],
    "outname":  ["输出文件名", "文件名", "outname", "filename"],
}

DEFAULTS = {
    "name": "张辉",
    "salute": "先生/女士",
    "creditor": "中智信",
    "amount": "3000",
    "idno": "142332198910205221",
    "cardno": "6215580158001368481",
    "year": "2026",
    "no": "073",
    "date": "2026 年 12 月 31 日",
    "company": "深圳市中智信融资担保有限公司",
    "credit": "31440000591850460Y",
    "address": "广东省深圳市福田区鹏程一路广电金融中心大厦 23、30、31、32 层",
    "url1": "",
    "url2": "",
}

NO_START = set("，。、；：！？）》】”’…—,.;:!?)")


def first_existing(paths):
    for p in paths:
        if Path(p).exists():
            return p
    raise FileNotFoundError("找不到可用字体，请用 --hei-font / --song-font / --digit-font 指定。")


def cell_str(c) -> str:
    if c is None:
        return ""
    if isinstance(c, float) and c.is_integer():
        return str(int(c))
    return str(c).strip()


def pick(row: dict, key: str) -> str:
    items = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
    for alias in ALIASES[key]:
        v = items.get(alias.lower())
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


KNOWN_KEYS = {a.lower() for aliases in ALIASES.values() for a in aliases}
# 无表头 txt 的默认列顺序
DEFAULT_TXT_HEADERS = ["姓名", "称谓", "债权机构", "借款本金", "身份证号", "银行卡号",
                       "年份", "编号", "官方网址", "备用网址", "输出文件名"]


def read_text_auto(path: Path) -> str:
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
        try:
            return path.read_text(encoding=enc)
        except UnicodeDecodeError:
            continue
    raise UnicodeDecodeError("txt", b"", 0, 1, f"无法识别 {path} 的编码")


def _looks_kv(line: str) -> bool:
    s = line.lstrip()
    low = s.lower()
    for k in KNOWN_KEYS:
        if low.startswith(k):
            rest = s[len(k):].lstrip()
            if rest[:1] in ("=", ":", "："):
                return True
    return False


def _split_kv_line(line: str):
    parts = line.split("\t") if "\t" in line else [line]
    pairs = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        m = re.match(r"^([^=：:]+?)\s*[:：=]\s*(.*)$", part)
        if m:
            pairs.append((m.group(1).strip(), m.group(2).strip()))
    return pairs


def load_txt_rows(text: str) -> list[dict]:
    """txt 支持：表头表格（逗号/Tab/分号/竖线）、纯姓名列表、字段=值三种写法。"""
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith("#")]
    if not lines:
        return []

    # —— 形式一：字段=值 / 字段：值（记录之间空行分隔；一行内可用 Tab 分隔多个字段）
    if _looks_kv(lines[0]):
        blocks, cur = [], []
        for ln in text.splitlines():
            s = ln.strip()
            if not s:
                if cur:
                    blocks.append(cur)
                    cur = []
            elif not s.startswith("#"):
                cur.append(s)
        if cur:
            blocks.append(cur)
        if not blocks:
            return []
        if len(blocks) == 1:
            parsed = [_split_kv_line(ln) for ln in blocks[0]]
            if all(len(p) >= 2 for p in parsed):
                records = parsed                      # 一行一条记录
            else:
                records = [[p for lst in parsed for p in lst]]  # 整块一条记录
        else:
            records = [[p for ln in b for p in _split_kv_line(ln)] for b in blocks]
        return [dict(pairs) for pairs in records if pairs]

    # —— 形式二：表格 / 姓名列表
    sample = lines[:5]
    delimiter = None
    for cand in ("\t", ",", ";", "|"):
        if any(cand in ln for ln in sample):
            delimiter = cand
            break
    if delimiter is not None:
        rows = list(csv.reader(lines, delimiter=delimiter))
    elif any(re.search(r"\s{2,}", ln) for ln in sample):
        rows = [re.split(r"\s{2,}", ln) for ln in lines]
    else:
        rows = [[ln] for ln in lines]  # 一行一个姓名
    rows = [[c.strip() for c in r] for r in rows if any(c.strip() for c in r)]
    if not rows:
        return []

    first = rows[0]
    if any(c.lower() in KNOWN_KEYS for c in first if c):
        headers = first
        data = rows[1:]
    else:
        ncol = max(len(r) for r in rows)
        if ncol == 1:
            headers = ["姓名"]
        elif ncol <= len(DEFAULT_TXT_HEADERS):
            headers = DEFAULT_TXT_HEADERS[:ncol]
        else:
            headers = DEFAULT_TXT_HEADERS + [""] * (ncol - len(DEFAULT_TXT_HEADERS))
        data = rows

    out = []
    for r in data:
        rec = {}
        for i, c in enumerate(r):
            if i < len(headers) and headers[i]:
                rec[headers[i]] = c
        if rec:
            out.append(rec)
    return out


def load_rows(path: Path) -> list[dict]:
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook

        wb = load_workbook(path, read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return []
        headers = [cell_str(h) for h in rows[0]]
        out = []
        for r in rows[1:]:
            if all(cell_str(c) == "" for c in r):
                continue
            out.append({headers[i]: cell_str(c) for i, c in enumerate(r) if i < len(headers)})
        return out

    text = read_text_auto(path)
    if suffix == ".txt":
        return load_txt_rows(text)

    rows = []
    for row in csv.DictReader(io.StringIO(text)):
        row = {str(k).strip(): ("" if v is None else v) for k, v in row.items() if k is not None}
        if any(str(v).strip() for v in row.values()):
            rows.append(row)
    return rows


def format_date(v: str) -> str:
    m = re.match(r"^\s*(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?\s*$", v)
    if m:
        return f"{m.group(1)} 年 {int(m.group(2)):02d} 月 {int(m.group(3)):02d} 日"
    return v


def extract_seal(template_path: Path, dpi: int) -> tuple[Image.Image | None, tuple[float, float, float, float] | None]:
    """从原模板图提取红色印章，返回 (RGBA 图, 基准坐标 bbox)。纯 Pillow 实现。"""
    try:
        img = Image.open(template_path).convert("RGB")
    except Exception:
        return None, None
    if img.size != (REF_W, REF_H):
        img = img.resize((REF_W, REF_H), Image.LANCZOS)
    x1, y1, x2, y2 = 285, 545, 475, 715
    crop = img.crop((x1, y1, x2, y2))
    cw, ch = crop.size
    pixels = crop.load()
    alpha = Image.new("L", (cw, ch), 0)
    ap = alpha.load()
    for yy in range(ch):
        for xx in range(cw):
            r, g, b = pixels[xx, yy]
            value = (r - max(g, b) - 22) * 7
            if value > 0:
                ap[xx, yy] = 255 if value > 255 else value
    bbox = alpha.point(lambda v: 255 if v > 40 else 0).getbbox()
    if not bbox:
        return None, None
    bx1, by1, bx2, by2 = bbox
    mask = alpha.crop(bbox)
    # 放大到目标分辨率（每个基准像素 dpi/72*S 像素）
    k = dpi / 72.0 * S
    tw, th = max(1, round(mask.width * k)), max(1, round(mask.height * k))
    mask = mask.resize((tw, th), Image.LANCZOS)
    mask = mask.point(lambda v: int(v * 0.86))  # 轻微透明，像正常盖章
    seal = Image.new("RGBA", (tw, th), (216, 0, 18, 0))
    seal.putalpha(mask)
    bbox_ref = (x1 + bx1, y1 + by1, x1 + bx2, y1 + by2)
    return seal, bbox_ref


SEAL_BBOX = (303, 574, 421, 688)


class HqRenderer:
    def __init__(self, dpi: int = 300, template: Path | None = None,
                 hei_font: str | None = None, song_font: str | None = None,
                 digit_font: str | None = None, fang_font: str | None = None,
                 title_font: str | None = None, style: str = "classic",
                 firm: str | None = None, seal_path: Path | None = None):
        self.firm = (firm or "律师事务所").strip()
        self.style = (style or "classic").strip().lower()
        if self.style not in STYLE_PRESETS:
            self.style = "classic"
        self.dpi = dpi
        self.k = dpi / 72.0
        self.R = S * self.k                      # px / 基准像素
        self.W = round(PAGE_W_MM / 25.4 * dpi)
        self.H = round(PAGE_H_MM / 25.4 * dpi)
        self.fonts = {}
        self.font_paths = {
            "heil": hei_font or first_existing(FONT_CANDIDATES["heil"]),
            "song": song_font or first_existing(FONT_CANDIDATES["song"]),
            "fang": fang_font or first_existing(FONT_CANDIDATES["fang"]),
            "title": title_font or first_existing(FONT_CANDIDATES["title"]),
            "times": digit_font or first_existing(FONT_CANDIDATES["times"]),
        }
        # 如果标题没找到小标宋/中宋（退回到普通宋体），用描边模拟粗宋
        title_name = Path(self.font_paths["title"]).name.lower()
        native_title = ("fzx" in title_name) or ("stzhong" in title_name) or ("小标" in self.font_paths["title"])
        self.title_faux = 0.0 if native_title else 0.022
        # 样式 -> (基础字体, 描边比例)
        self.styles = {
            "title": ("title", self.title_faux),
            "heil": ("heil", 0.0),
            "song": ("song", 0.0),
            "songb": ("song", 0.03),
            "fang": ("fang", 0.04),
            "fangb": ("fang", 0.05),
            "times": ("times", 0.0),
        }
        self.seal, self.seal_bbox = (None, None)
        if seal_path is not None:
            with Image.open(seal_path) as source:
                if source.format != "PNG" or max(source.size) > 2048:
                    raise ValueError("印章须为最长边不超过 2048 像素的透明 PNG。")
                seal = source.convert("RGBA")
                alpha = seal.getchannel("A")
                amin, amax = alpha.getextrema()
                if amin != 0 or amax == 0 or min(source.size) < 64:
                    raise ValueError("印章须为有效透明 PNG，最短边至少 64 像素。")
                self.seal = seal
                self.seal_bbox = SEAL_BBOX
        elif template and Path(template).exists():
            self.seal, self.seal_bbox = extract_seal(Path(template), dpi)

    # 坐标换算（基准像素 -> 画布像素）
    def X(self, x: float) -> float:
        return (X0_PT + x * S) * self.k

    def Y(self, y: float) -> float:
        return y * self.R

    def font(self, key: str, pt: float):
        base = self.styles[key][0]
        px = max(1, round(pt * self.k))
        path = self.font_paths[base]
        k = (path, px)
        if k not in self.fonts:
            self.fonts[k] = ImageFont.truetype(path, px)
        return self.fonts[k]

    def stroke(self, key: str, pt: float) -> int:
        ratio = self.styles[key][1]
        return max(0, round(ratio * pt * self.k))

    # 画一段带颜色的文字，segments = [(text, font_key, pt, color)]
    def draw_line(self, d: ImageDraw.ImageDraw, segs, x_ref: float, y_top_ref: float, align="left"):
        fonts = [self.font(fk, pt) for _, fk, pt, _ in segs]
        widths = [f.getlength(t) for (t, _, _, _), f in zip(segs, fonts)]
        total = sum(widths)
        if align == "center":
            x = self.X(x_ref) - total / 2
        elif align == "right":
            x = self.X(x_ref) - total
        else:
            x = self.X(x_ref)
        all_text = "".join(t for t, _, _, _ in segs)
        bbox = fonts[0].getbbox(all_text, anchor="ls")
        baseline = self.Y(y_top_ref) - bbox[1]
        for (text, fk, pt, color), f, w in zip(segs, fonts, widths):
            sw = self.stroke(fk, pt)
            d.text((x, baseline), text, font=f, fill=color, anchor="ls",
                   stroke_width=sw, stroke_fill=color)
            x += w

    def wrap(self, text: str, font, max_width_px: float, first_indent_px: float):
        lines, cur, avail = [], "", max_width_px - first_indent_px
        for ch in text:
            trial = cur + ch
            if not cur or font.getlength(trial) <= avail:
                cur = trial
            else:
                if ch in NO_START and len(cur) > 1:
                    lines.append(cur[:-1])
                    cur = cur[-1] + ch
                else:
                    lines.append(cur)
                    cur = ch
                avail = max_width_px
        if cur:
            lines.append(cur)
        return lines

    def draw_paragraph(self, d, text: str, y_top: float, body_width_ref: float = 400.0,
                       first_indent_ref: float = 16.0, color_word: str | None = None,
                       bold: bool = False):
        fk = "fangb" if bold else "fang"
        font = self.font(fk, 10.3)
        lines = self.wrap(text, font, body_width_ref * self.R, first_indent_ref * self.R)
        y = y_top
        last = y
        for i, line in enumerate(lines):
            x = 40 + (first_indent_ref if i == 0 else 0)
            segs = [(line, fk, 10.3, BLACK)]
            if color_word and color_word in line:
                before, after = line.split(color_word, 1)
                segs = []
                if before:
                    segs.append((before, fk, 10.3, BLACK))
                segs.append((color_word, fk, 10.3, BLUE))
                if after:
                    segs.append((after, fk, 10.3, BLACK))
            self.draw_line(d, segs, x, y)
            last = y
            y += 17.5
        return last

    def draw_url_line(self, d, label: str, url: str, y: float):
        """网址/联系信息过长时自动缩小字号；含中文时改用中文字体。"""
        label_font = self.font("fangb", 10)
        avail = (437 - 56) * self.R - label_font.getlength(label)
        value_font = "fangb" if any(ord(ch) > 127 for ch in url) else "times"
        pt = 10.0
        while pt > 7.0 and self.font(value_font, pt).getlength(url) > avail:
            pt -= 0.5
        self.draw_line(d, [(label, "fangb", 10, BLACK), (url, value_font, pt, BLUE)], 56, y)

    def render(self, row: dict) -> Image.Image:
        data = {k: (pick(row, k) or v) for k, v in DEFAULTS.items()}
        data["date"] = format_date(data["date"])

        img = Image.new("RGB", (self.W, self.H), WHITE)
        d = ImageDraw.Draw(img)

        # 抬头（不同模板风格）
        preset = STYLE_PRESETS.get(self.style, STYLE_PRESETS["classic"])
        dy = preset["dy"]
        top_title = preset["top_title"]
        top_text = top_title[0].replace("律师事务所", self.firm)
        self.draw_line(d, [(top_text, top_title[1], top_title[2], top_title[3])],
                       240.5, top_title[4], "center")
        for rule_y, rule_w, rule_color in preset["rules"]:
            d.line([(self.X(39), self.Y(rule_y)), (self.X(437), self.Y(rule_y))],
                   fill=rule_color, width=max(1, round(rule_w * self.R)))
        main_title = preset.get("main_title")
        if main_title:
            self.draw_line(d, [(main_title[0], main_title[1], main_title[2], main_title[3])],
                           240.5, main_title[4], "center")
        self.draw_line(d, [(f"律师函【{data['year']}】第 {data['no']} 号", "fangb", 10, BLACK)],
                       238.5, preset["docno_top"], "center")

        # 致：姓名 先生/女士（名字变长时，后面的称谓顺延）
        self.draw_line(d, [
            ("致：", "fangb", 9.5, BLACK),
            (data["name"], "fangb", 9.5, RED),
            (data["salute"], "fangb", 9.5, BLACK),
        ], 40, 79 + dy)

        # 四个字段：标签仿宋、值仿宋加粗（红）
        blank = {x.strip() for x in str(row.get("_blank_fields", "")).split(",") if x.strip()}
        fields = [
            ("creditor", "借款平台/债权机构：", data["creditor"], 104 + dy),
            ("amount", "借款本金：", data["amount"], 125 + dy),
            ("idno", "借款人身份证：", data["idno"], 146 + dy),
            ("cardno", "借款人银行卡：", data["cardno"], 167 + dy),
        ]
        lf = self.font("fangb", 9.5)
        vf = self.font("fangb", 10)
        lsw, vsw = self.stroke("fangb", 9.5), self.stroke("fangb", 10)
        shift = 0
        for key, label, value, y in fields:
            if key in blank:
                shift += 21
                continue
            y = y - shift
            bbox = lf.getbbox(label, anchor="ls")
            baseline = self.Y(y) - bbox[1]
            d.text((self.X(57), baseline), label, font=lf, fill=BLACK, anchor="ls",
                   stroke_width=lsw, stroke_fill=BLACK)
            x = self.X(57) + lf.getlength(label) + 1.2 * self.R
            d.text((x, baseline), value, font=vf, fill=RED, anchor="ls",
                   stroke_width=vsw, stroke_fill=RED)

        # 正文流式排版（保持原版的行距/段距；有字段被隐藏时整体上移）
        y = 188.0 + dy - shift
        creditor = data["creditor"]

        self.draw_line(d, [("一、贷款逾期情况", "heil", 10, BLACK)], 56, y)
        y += 22.5
        y = self.draw_paragraph(d, "根据您与相关贷款机构签订的借款合同及现有还款记录，您名下借款已出现逾期情况。", y) + 22.5
        y = self.draw_paragraph(
            d,
            "根据《中华人民共和国民法典》《中华人民共和国律师法》及相关法律规定，本事务所依法接受委托，"
            f"就您在“{creditor}”平台产生的贷款逾期事项，向您正式发出本函。",
            y,
        ) + 22.5

        self.draw_line(d, [("二、履行还款义务", "heil", 10, BLACK)], 56, y)
        y += 22.5
        y = self.draw_paragraph(d, "请您在收到本通知函后及时核实借款及还款记录，并于当日前与债权机构取得联系，协商处理逾期款项。", y) + 22.5
        y = self.draw_paragraph(d, "如对借款金额、还款记录或费用计算存在异议，可向债权机构申请核对相关账务信息。", y) + 22.5

        self.draw_line(d, [("三、逾期后续处理", "heil", 10, BLACK)], 56, y)
        y += 22.5
        y = self.draw_paragraph(d, "如您仍拒不履行还款义务，本机构将依法采取进一步措施，包括但不限于：", y, color_word="限于") + 22.5

        for item in (
            "1、联系您户籍所在地及工作单位；",
            "2、依法调取相关通讯信息；",
            "3、启动司法程序追究法律责任；",
            "4、逾期信息上报征信系统。",
        ):
            self.draw_line(d, [(item, "fang", 9.7, RED)], 56, y)
            y += 22.5

        y = self.draw_paragraph(d, "请务必重视本函内容，及时处理。", y, bold=True) + 22.5
        y = self.draw_paragraph(
            d,
            "请在工作时间（每日 10:00-20:00）内，通过下述官方网址与平台在线客服获得联系并协商处理相关事宜。",
            y,
        ) + 22.5

        hide_url2 = str(row.get("_hide_url2", "")).strip().lower() in ("1", "true", "yes", "y", "是")
        has_url1 = bool(str(data["url1"]).strip())
        has_url2 = bool(str(data["url2"]).strip()) and not hide_url2
        if has_url1 or has_url2:
            self.draw_line(d, [("请使用浏览器打开", "fangb", 10, RED)], 56, y)
            y += 22.5
            if has_url1:
                self.draw_url_line(d, "官方联系网址：", data["url1"], y)
                y += 22.5
            if has_url2:
                self.draw_url_line(d, "备用官方网址：", data["url2"], y)

        # 固定落款区
        self.draw_line(d, [("特此通告！", "fangb", 9, RED)], 40, 661)
        self.draw_line(d, [(f"联系单位：{self.firm}", "fangb", 10.5, BLACK)], 40, 638)
        self.draw_line(d, [(f"委托单位：{data['company']}", "fangb", 11, BLACK)], 429, 638, "right")
        self.draw_line(d, [(f"发函时间：{data['date']}", "fangb", 10.5, BLACK)], 426, 660, "right")
        self.draw_line(d, [(f"联系地址：{data['address']}", "fangb", 8.6, BLACK)], 436, 678, "right")
        self.draw_line(d, [(f"统一社会信用代码：{data['credit']}", "fangb", 8.3, BLACK)], 436, 696, "right")

        # 印章叠在落款上（原图位置）
        if self.seal is not None and self.seal_bbox is not None:
            x1, y1, x2, y2 = self.seal_bbox
            tw, th = max(1, round((x2 - x1) * self.R)), max(1, round((y2 - y1) * self.R))
            seal = self.seal.resize((tw, th), Image.LANCZOS)
            img.paste(seal, (round(self.X(x1)), round(self.Y(y1))), seal)

        return img


def safe_name(name: str, default: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip().strip(".")
    return name or default


def a4_pdf(img: Image.Image, dpi: int) -> Image.Image:
    """输出本身就是 A4 尺寸；此函数仅为多页合并时统一格式。"""
    return img


def main() -> int:
    ap = argparse.ArgumentParser(description="律师函高清重建批量生成")
    ap.add_argument("--template", default="template.png", help="原模板图（用于提取印章，默认 template.png）")
    ap.add_argument("--csv", "--data", "--txt", dest="csv", required=True,
                    help="数据文件 .csv / .xlsx / .txt（也可用 --data / --txt）")
    ap.add_argument("--out", required=True, help="输出目录")
    ap.add_argument("--dpi", type=int, default=300, help="输出分辨率（默认 300）")
    ap.add_argument("--pdf", action="store_true", help="同时生成每张一个 PDF")
    ap.add_argument("--merge", action="store_true", help="额外合并成一个多页 PDF")
    ap.add_argument("--hei-font")
    ap.add_argument("--song-font")
    ap.add_argument("--digit-font")
    ap.add_argument("--fang-font", help="正文仿宋字体文件（默认仿宋_GB2312/simfang）")
    ap.add_argument("--title-font", help="标题字体文件（默认小标宋/中宋，否则宋体加粗）")
    args = ap.parse_args()

    rows = load_rows(Path(args.csv))
    if not rows:
        print("数据文件没有有效数据行", file=sys.stderr)
        return 2

    renderer = HqRenderer(args.dpi, Path(args.template), args.hei_font, args.song_font,
                          args.digit_font, args.fang_font, args.title_font)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    pages = []
    for i, row in enumerate(rows, start=1):
        name = pick(row, "name")
        idno = pick(row, "idno")
        cardno = pick(row, "cardno")
        if idno and len(idno) not in (15, 18):
            print(f"[提示] 第 {i} 行身份证号长度异常：{idno}", file=sys.stderr)
        if cardno and not (16 <= len(cardno) <= 19):
            print(f"[提示] 第 {i} 行银行卡号长度异常：{cardno}", file=sys.stderr)

        img = renderer.render(row)
        outname = pick(row, "outname")
        if outname.lower().endswith((".png", ".jpg", ".jpeg", ".pdf")):
            outname = Path(outname).stem
        stem = safe_name(outname, safe_name(name, f"letter_{i:03d}"))
        png_path = out_dir / f"{stem}.png"
        img.save(png_path, dpi=(args.dpi, args.dpi))
        pages.append(img)
        if args.pdf:
            img.save(out_dir / f"{stem}.pdf", "PDF", resolution=args.dpi)
        print(f"[OK] {png_path}")

    if args.merge:
        merge_path = out_dir / "合并.pdf"
        pages[0].save(merge_path, "PDF", save_all=True, append_images=pages[1:], resolution=args.dpi)
        print(f"[OK] {merge_path}")

    print(f"完成，共 {len(pages)} 张，{args.dpi}dpi。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
