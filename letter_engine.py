#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
律师函 · 整页高清重建批量生成（Pillow）

整页重排输出 A4 PNG / PDF。模板图片不提供印章或署名，
已授权的签章图由机器人单独从管理员配置读取。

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
import codecs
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

DEFAULTS = {key: "" for key in ALIASES}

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
    raw = path.read_bytes()
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return raw.decode("utf-32")
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16")
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError("无法识别名单编码，请保存为 UTF-8 后重试。")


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


class HqRenderer:
    def __init__(self, dpi: int = 300, template: Path | None = None,
                 hei_font: str | None = None, song_font: str | None = None,
                 digit_font: str | None = None, fang_font: str | None = None,
                 title_font: str | None = None, style: str = "classic",
                 firm: str | None = None, seal_path: Path | None = None):
        self.firm = (firm or "").strip()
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
        self.seal = None
        if seal_path is not None:
            try:
                with Image.open(seal_path) as source:
                    if source.format != "PNG" or max(source.size) > 2048:
                        raise ValueError("印章须为最长边不超过 2048 像素的透明 PNG。")
                    seal = source.convert("RGBA")
                    alpha = seal.getchannel("A")
                    amin, amax = alpha.getextrema()
                    if amin != 0 or amax == 0 or min(source.size) < 64:
                        raise ValueError("印章须为有效透明 PNG，最短边至少 64 像素。")
                    self.seal = seal.crop(alpha.getbbox())
                    self.seal.thumbnail((round(82 * self.R), round(82 * self.R)), Image.LANCZOS)
            except (OSError, Image.DecompressionBombError) as exc:
                raise ValueError("印章图片无法读取，请联系管理员。") from exc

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

    def _flow(self, draw, text, x, y, width, bottom, *, key="fang", pt=10, color=BLACK):
        font = self.font(key, pt)
        lines = self.wrap(text, font, width * self.R, 0)
        for line in lines:
            if y + 16 > bottom or font.getlength(line) > width * self.R + 1:
                raise ValueError("姓名、机构、联系信息或网址超出版面，请缩短后重试。")
            self.draw_line(draw, [(line, key, pt, color)], x, y)
            y += 17.5
        return y

    def render(self, row: dict) -> Image.Image:
        data = {key: pick(row, key) for key in DEFAULTS}
        img = Image.new("RGB", (self.W, self.H), WHITE)
        draw = ImageDraw.Draw(img)
        preset = STYLE_PRESETS[self.style]
        signed = self.seal is not None and bool(self.firm)
        for rule_y, rule_w, rule_color in preset["rules"]:
            draw.line([(self.X(42), self.Y(rule_y)), (self.X(438), self.Y(rule_y))],
                      fill=rule_color, width=max(1, round(rule_w * self.R)))
        title = "律师函" if signed else "函件草稿 · 待审核"
        self.draw_line(draw, [(title, "title", 23, preset["top_title"][3])], 240, 53, "center")
        if data["no"]:
            self.draw_line(draw, [(f"函件编号：{data['no']}", "fang", 9, BLACK)], 240, 92, "center")

        y = 119
        fields = (
            ("致", data["name"]), ("债权机构", data["creditor"]), ("借款本金", data["amount"]),
            ("身份证号", data["idno"]), ("银行卡号", data["cardno"]),
        )
        for label, value in fields:
            if value:
                y = self._flow(draw, f"{label}：{value}", 52, y, 375, 589, key="fangb") + 9
        y += 12
        y = self._flow(draw, "请核对上述信息和相关凭证。如有疑问，请联系下方所列机构核实。",
                       52, y, 375, 589) + 12
        for key in ("url1", "url2"):
            if data[key]:
                y = self._flow(draw, f"联系网址：{data[key]}", 52, y, 375, 589, color=BLUE) + 5

        draw.line([(self.X(42), self.Y(606)), (self.X(438), self.Y(606))], fill=BLACK, width=1)
        footer = (
            ("出具单位", self.firm if signed else ""),
            ("委托单位" if signed else "拟委托单位", data["creditor"]),
            ("发函日期" if signed else "拟发函日期", format_date(data["date"])),
            ("联系地址", data["address"]),
            ("登记编号", data["credit"]),
        )
        y = 620
        for label, value in footer:
            if value:
                y = self._flow(draw, f"{label}：{value}", 42, y, 292 if signed else 396, 726, pt=8, key="fangb")
        if signed:
            img.paste(self.seal, (round(self.X(438)) - self.seal.width, round(self.Y(623))), self.seal)
        else:
            self.draw_line(draw, [("草稿 · 未盖章", "fangb", 9, RED)], 438, 716, "right")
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
