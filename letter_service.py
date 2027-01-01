#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
定制图生成服务（不依赖 Telegram）。

- 上传名单：必须包含 银行卡、姓名、身份证、金额、手机号（缺一不可）
  * 有表头：列名自动识别（银行卡/姓名/身份证/金额/手机号 的常见写法）
  * 无表头：按内容自动识别（16-19 位银行卡、18/15 位身份证、11 位手机号、数字金额、姓名）
  * 出现其它列/字段：抛 ValueError，提示删除后重新上传
- 模板目录：letter_templates/（图片；同名 .json 可覆盖落款默认值）
- 输出：zip（PNG + 名单 TXT，名单 TXT 只含 姓名/手机号，顺序可选；文件名可自定义，分包时每包各一份）
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
from secrets import token_hex
import zipfile
from datetime import date
from dataclasses import dataclass
from pathlib import Path
from itertools import product
from urllib.parse import urlsplit

from letter_engine import ALIASES, HqRenderer, pick, read_text_auto, safe_name

BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = BASE_DIR / "letter_templates"
DEFAULT_FIRM = "北京市盈科（深圳）律师事务所"
DEFAULT_ADDRESS = "广东省深圳市福田区鹏程一路广电金融中心大厦 23、30、31、32 层"
DEFAULT_CREDIT = "31440000591850460Y"
DEFAULT_SEAL = BASE_DIR / "assets" / "letter_seal.png"
MAX_ROWS = 100_000
MAX_UPLOAD_BYTES = 20 * 1024**2
MAX_WORKBOOK_EXPANDED = 128 * 1024**2
MAX_ZIP_OUTPUT = 48 * 1024**2

URL_RE = re.compile(
    r"^(https?://)?([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}(:\d+)?(/[^\s]*)?$"
)
ID_RE = re.compile(r"^(?:\d{17}[\dXx]|\d{15})$")
CARD_RE = re.compile(r"^\d{16,19}$")
PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
AMOUNT_RE = re.compile(r"^\d+(?:\.\d+)?$")

ALLOWED_KEYS = ("name", "idno", "amount", "cardno", "phone")
KEY_LABEL = {"name": "姓名", "idno": "身份证", "amount": "金额", "cardno": "银行卡", "phone": "手机号"}
REQUIRED_KEYS = ("cardno", "name", "idno", "amount", "phone")

ALIAS_MAP = {
    str(alias).strip().lower(): key
    for key in ALLOWED_KEYS
    for alias in ALIASES[key]
}


def _contact_url(text):
    text = text.strip()
    if len(text) > 160 or not URL_RE.fullmatch(text):
        return None
    parsed = urlsplit(text if "://" in text else f"https://{text}")
    return parsed.geturl() if parsed.scheme == "https" and parsed.hostname else None


def load_signing_profile(user_id, creditor):
    """Only an explicitly permitted operator can use an installed signing profile."""
    location = os.getenv("LETTER_SIGNING_CONFIG", "").strip()
    if not location or user_id is None:
        return None
    try:
        location = Path(location)
        config = json.loads(location.read_text(encoding="utf-8"))
        if user_id not in config["allowed_user_ids"] or creditor != config["creditor"]:
            return None
        firm = config["issuer"].strip()
        seal = (location.parent / config["seal_png"]).resolve()
        if not firm or len(firm) > 100 or not seal.is_file() or seal.suffix.lower() != ".png":
            raise ValueError
        return {"firm": firm, "seal": seal,
                "address": config.get("address", ""), "credit": config.get("registration", "")}
    except (AttributeError, OSError, ValueError, TypeError, KeyError):
        raise ValueError("签章配置有误，请联系管理员。") from None


def validate_contact_urls(urls):
    """Accept any user-entered contact text; normalize URLs when possible."""
    normalized = []
    for url in urls:
        text = str(url).strip()
        if text:
            normalized.append(_contact_url(text) or text)
    if len(normalized) > 2:
        normalized = [" ".join(normalized)]
    return normalized


def clean_batch_name(value, default="律师函"):
    name = str(value or "").strip()
    if name.lower() in ("", "默认", "default", "skip", "跳过", "不填"):
        name = default
    name = safe_name(name, default)
    for ext in (".zip", ".txt", ".pdf"):
        if name.lower().endswith(ext):
            name = name[:-len(ext)]
    name = name.strip(" .")[:60].strip()
    return name or default


def parse_date(text: str) -> date | None:
    m = re.match(r"^\s*(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?\s*$", text)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 名单读取（严格：银行卡、姓名、身份证、金额、手机号）
# ---------------------------------------------------------------------------
def _norm_amount(value) -> str:
    s = str(value).strip().replace(",", "").replace("，", "")
    s = s.replace("¥", "").replace("￥", "").strip()
    if s.endswith("元"):
        s = s[:-1].strip()
    s = re.sub(r"\s+", "", s)
    if not AMOUNT_RE.fullmatch(s):
        raise ValueError("金额格式不对")
    return s


def _norm_id(value) -> str:
    s = re.sub(r"\s+", "", str(value)).upper()
    if not ID_RE.fullmatch(s):
        raise ValueError("身份证号格式不对")
    return s


def _norm_phone(value) -> str:
    s = re.sub(r"[\s\-]+", "", str(value or ""))
    if not s:
        return ""
    if not PHONE_RE.fullmatch(s):
        raise ValueError("手机号格式不对")
    return s


def _norm_card(value) -> str:
    s = re.sub(r"[\s\-]+", "", str(value or ""))
    if not CARD_RE.fullmatch(s):
        raise ValueError("银行卡号格式不对")
    return s


def _looks_id(s: str) -> bool:
    """无表头时区分身份证与银行卡：18/15 位且出生日期合法。"""
    if re.fullmatch(r"\d{17}[\dXx]", s):
        b = s[6:14]
        try:
            date(int(b[:4]), int(b[4:6]), int(b[6:8]))
            return True
        except ValueError:
            return False
    if re.fullmatch(r"\d{15}", s):
        b = s[6:12]
        try:
            date(1900 + int(b[:2]), int(b[2:4]), int(b[4:6]))
            return True
        except ValueError:
            return False
    return False


def _normalize_values(values: dict, pos: int) -> dict:
    name = str(values.get("name", "")).strip()
    id_raw = str(values.get("idno", "")).strip()
    amount_raw = str(values.get("amount", "")).strip()
    card_raw = str(values.get("cardno", "")).strip()
    phone_raw = str(values.get("phone", "")).strip()
    missing = []
    if not name:
        missing.append("姓名")
    if not id_raw:
        missing.append("身份证")
    if not amount_raw:
        missing.append("金额")
    if not card_raw:
        missing.append("银行卡")
    if not phone_raw:
        missing.append("手机号")
    if missing:
        raise ValueError(f"第 {pos} 条记录缺少：{'、'.join(missing)}。"
                         "请补齐后重新上传（银行卡、姓名、身份证、金额、手机号缺一不可）。")
    try:
        idno = _norm_id(id_raw)
    except ValueError:
        raise ValueError(f"第 {pos} 条记录的身份证号格式不对。") from None
    try:
        amount = _norm_amount(amount_raw)
    except ValueError:
        raise ValueError(f"第 {pos} 条记录的金额格式不对。") from None
    try:
        cardno = _norm_card(card_raw)
    except ValueError:
        raise ValueError(f"第 {pos} 条记录的银行卡号格式不对。") from None
    try:
        phone = _norm_phone(phone_raw)
    except ValueError:
        raise ValueError(f"第 {pos} 条记录的手机号格式不对。") from None
    if len(name) > 60 or any(ord(ch) < 32 for ch in name) or len(amount) > 24:
        raise ValueError(f"第 {pos} 条记录的姓名或金额过长，或姓名含换行、制表符。")
    return {"姓名": name, "身份证号": idno, "借款本金": amount, "银行卡号": cardno, "手机号": phone}


def _looks_like_kv(line: str) -> bool:
    m = re.match(r"^\s*([^:=：]+?)\s*[:：=]", line)
    return bool(m and m.group(1).strip().lower() in ALIAS_MAP)


def _read_table_rows(path: Path, text: str | None = None) -> list[list[str]]:
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook

        with zipfile.ZipFile(path) as zipped:
            if sum(item.file_size for item in zipped.infolist()) > MAX_WORKBOOK_EXPANDED:
                raise ValueError("Excel 解压后过大，请拆成更小的名单。")
        wb = load_workbook(path, read_only=True, data_only=True)
        out: list[list[str]] = []
        try:
            ws = wb.active
            if ws.max_column and ws.max_column > 100:
                raise ValueError("Excel 列范围过大，请只保留名单所需的五列。")
            if ws.max_row and ws.max_row > MAX_ROWS + 5:
                raise ValueError(f"每批最多 {MAX_ROWS} 条名单，请分批上传。")
            for line, r in enumerate(ws.iter_rows(values_only=True), 1):
                if line > MAX_ROWS + 5:
                    raise ValueError(f"每批最多 {MAX_ROWS} 条名单，请分批上传。")
                vals = []
                for cell in r:
                    if cell is None:
                        vals.append("")
                    elif isinstance(cell, (int, float)) and abs(cell) >= 10**14:
                        raise ValueError(
                            f"Excel 第 {line} 行含数字格式的长号码。请从原始数据按文本重新导入身份证号和银行卡号，"
                            "已丢失的数字无法通过更改单元格格式恢复。"
                        )
                    elif isinstance(cell, float) and cell.is_integer():
                        vals.append(str(int(cell)))
                    else:
                        vals.append(str(cell).strip())
                if any(vals):
                    out.append(vals)
                if len(out) > MAX_ROWS + 5:
                    raise ValueError(f"每批最多 {MAX_ROWS} 条名单，请分批上传。")
        finally:
            wb.close()
        return out

    if text is None:
        text = read_text_auto(path)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    sample = lines[:20]
    delimiter = next((cand for cand in ("\t", ";", "|")
                      if any(ln.count(cand) >= 4 for ln in sample)), None)
    if delimiter is None and (suffix == ".csv" or any(ln.count(",") >= 4 for ln in sample)):
        delimiter = ","
    if delimiter is not None:
        rows = list(csv.reader(io.StringIO(text, newline="") if suffix == ".csv" else lines, delimiter=delimiter))
        if suffix == ".txt":
            # 兼容同一个 TXT 里有的行用 Tab、有的行用空格
            fixed = []
            for r in rows:
                if len(r) == 1 and any(ch.isspace() for ch in str(r[0]).strip()):
                    parts = re.split(r"\s+", str(r[0]).strip())
                    if len(parts) > 1:
                        r = parts
                fixed.append(r)
            rows = fixed
    elif suffix == ".txt":
        rows = [re.split(r"\s+", ln.strip()) for ln in lines]
    else:
        rows = list(csv.reader(lines))
    return [[str(c).strip() for c in r] for r in rows if any(str(c).strip() for c in r)]


def _find_header(rows: list[list[str]]):
    mapped = [ALIAS_MAP.get(str(c).strip().lower()) for c in rows[0]]
    if sum(1 for key in mapped if key) >= 2:
        return 0, mapped
    return None, None


def _records_from_table(rows: list[list[str]]) -> list[dict]:
    if not rows:
        return []
    h_idx, h_map = _find_header(rows)
    if len(rows) - (1 if h_map is not None else 0) > MAX_ROWS:
        raise ValueError(f"每批最多 {MAX_ROWS:,} 条名单，请分批上传。")
    out: list[dict] = []

    if h_idx is not None:
        header = rows[h_idx]
        extras = [str(header[i]).strip() for i, k in enumerate(h_map)
                  if not k and str(header[i]).strip()]
        if extras:
            raise ValueError("名单有多余列，请只保留银行卡、姓名、身份证、金额、手机号。")
        seen: dict[str, int] = {}
        for k in h_map:
            if k:
                seen[k] = seen.get(k, 0) + 1
        dups = [KEY_LABEL[k] for k, n in seen.items() if n > 1]
        if dups:
            raise ValueError("名单列重复：" + "、".join(dups) + "。请删除后重新上传。")
        missing = [KEY_LABEL[k] for k in REQUIRED_KEYS if k not in seen]
        if missing:
            raise ValueError("名单缺少列：" + "、".join(missing)
                             + "（银行卡、姓名、身份证、金额、手机号缺一不可）。"
                             "请补齐后重新上传。")
        for pos, row in enumerate(rows[h_idx + 1:], start=1):
            if not any(str(c).strip() for c in row):
                continue
            vals: dict[str, str] = {}
            for j, cell in enumerate(row):
                cell_s = str(cell).strip()
                if j < len(h_map):
                    key = h_map[j]
                    if key:
                        vals[key] = cell_s
                    elif cell_s:
                        raise ValueError(f"第 {pos} 条记录在多出来的列里有内容。"
                                         "请删除多余列后重新上传。")
                elif cell_s:
                    raise ValueError(f"第 {pos} 条记录有多余字段。"
                                     "每行只能有 银行卡、姓名、身份证、金额、手机号。")
            if vals:
                out.append(_normalize_values(vals, pos))
        return out

    # Refuse ambiguous assignments rather than guessing which long number is the ID.
    for pos, row in enumerate(rows, start=1):
        cells = [str(cell).strip() for cell in row if str(cell).strip()]
        if len(cells) != 5:
            raise ValueError(f"第 {pos} 条记录须有五个字段。格式不明确时请加表头。")
        cards, names, ids, amounts, phones = [], [], [], [], []
        for index, value in enumerate(cells):
            if CARD_RE.fullmatch(value):
                cards.append(index)
            if any(char.isalpha() for char in value):
                names.append(index)
            if _looks_id(value):
                ids.append(index)
            if PHONE_RE.fullmatch(value):
                phones.append(index)
            try:
                _norm_amount(value)
            except ValueError:
                pass
            else:
                amounts.append(index)
        matches = [assignment for assignment in product(cards, names, ids, amounts, phones)
                   if len(set(assignment)) == len(REQUIRED_KEYS)]
        if len(matches) != 1:
            raise ValueError(f"第 {pos} 条记录无法唯一识别姓名、手机号、身份证、银行卡和金额，请加表头。")
        out.append(_normalize_values(dict(zip(REQUIRED_KEYS, (cells[index] for index in matches[0]))), pos))
    return out


def _records_from_key_values(text: str):
    records, current = [], {}
    for line_no, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        if not line.strip():
            if current:
                records.append(_normalize_values(current, len(records) + 1))
                current = {}
            continue
        if all(current.get(key) for key in REQUIRED_KEYS):
            records.append(_normalize_values(current, len(records) + 1))
            current = {}
        for field in line.strip().split("\t"):
            match = re.fullmatch(r"([^:=：]+?)\s*[:：=]\s*(.*)", field)
            key = ALIAS_MAP.get(match[1].strip().lower()) if match else None
            if key is None or key in current:
                raise ValueError(f"TXT 第 {line_no} 行含未知或重复字段。")
            current[key] = match[2].strip()
    if current:
        records.append(_normalize_values(current, len(records) + 1))
    return records


def load_upload_rows(path: Path | str) -> list[dict]:
    """读取上传名单并严格校验；出错抛 ValueError（消息可直接回复用户）。"""
    path = Path(path)
    if path.stat().st_size > MAX_UPLOAD_BYTES:
        raise ValueError(f"名单超过 {MAX_UPLOAD_BYTES // 1024**2} MB，请拆分后重试。")
    if path.suffix.lower() == ".txt":
        text = read_text_auto(path)
        first_line = next((line.strip() for line in io.StringIO(text)
                           if line.strip() and not line.lstrip().startswith("#")), "")
        if not first_line:
            raise ValueError("名单为空。请上传包含 银行卡、姓名、身份证、金额、手机号 的 TXT。")
        if _looks_like_kv(first_line):
            records = _records_from_key_values(text)
        else:
            records = _records_from_table(_read_table_rows(path, text))
    else:
        records = _records_from_table(_read_table_rows(path))
    if not records:
        raise ValueError("名单为空。请上传至少一条包含 银行卡、姓名、身份证、金额、手机号 的记录。")
    if len(records) > MAX_ROWS:
        raise ValueError(f"每批最多 {MAX_ROWS} 条名单，请分批上传。")
    return records


# ---------------------------------------------------------------------------
# 模板 / 生成
# ---------------------------------------------------------------------------
def scan_templates(template_dir: Path | str = TEMPLATE_DIR) -> list[dict]:
    items = []
    for path in sorted(Path(template_dir).glob("*.json")):
        try:
            style = json.loads(path.read_text(encoding="utf-8"))["style"]
        except (OSError, ValueError, TypeError, KeyError):
            continue
        if style in ("classic", "redhead", "double", "minimal"):
            items.append({"key": path.stem, "label": path.stem, "style": style})
    order = {"classic": 0, "redhead": 1, "double": 2, "minimal": 3}
    return sorted(items, key=lambda item: (order[item["style"]], item["label"]))


def prepare_row(row, creditor, date_text, urls, reference, profile):
    prepared = dict(row)
    prepared.update({"债权机构": creditor, "日期": date_text, "编号": reference, "公司名称": creditor})
    issue_date = parse_date(date_text)
    if issue_date is not None:
        prepared["年份"] = f"{issue_date.year}"
    if profile is not None:
        prepared.update({"联系地址": profile.get("address") or DEFAULT_ADDRESS,
                         "信用代码": profile.get("credit") or DEFAULT_CREDIT})
    else:
        prepared.update({"联系地址": DEFAULT_ADDRESS, "信用代码": DEFAULT_CREDIT})
    for index, url in enumerate(urls):
        prepared["官方网址" if index == 0 else "备用网址"] = url
    return prepared


@dataclass(frozen=True)
class LetterPart:
    path: Path
    first: int
    last: int
    summary: str
    roster_name: str = ""
    roster: bytes = b""


def _entry_size(name, content_size):
    return content_size + zipfile.sizeFileHeader + zipfile.sizeCentralDir + 2 * len(name.encode("utf-8"))


def iter_letter_parts(rows, row_count, tpl, workdir, creditor, date_text, urls, dpi=200, order="name_first",
                      batch_name="律师函", *, user_id=None, max_output=MAX_ZIP_OUTPUT,
                      cancelled=lambda: False, progress=lambda count: None, split=True):
    """Keep one result ZIP on disk and keep at most one pending PNG in memory."""
    if not 1 <= row_count <= MAX_ROWS:
        raise ValueError(f"每批须包含 1–{MAX_ROWS:,} 条名单。")
    if not creditor.strip() or len(creditor) > 100 or any(ord(ch) < 32 for ch in creditor):
        raise ValueError("债权机构名称须为 1–100 字，且不能含换行或制表符。")
    if parse_date(date_text) is None:
        raise ValueError("发函日期格式不正确。")
    profile = load_signing_profile(user_id, creditor)
    contacts = validate_contact_urls(urls)
    renderer = HqRenderer(dpi=dpi, style=tpl["style"],
                          firm=profile["firm"] if profile else DEFAULT_FIRM,
                          seal_path=profile["seal"] if profile else DEFAULT_SEAL)
    reference = token_hex(5).upper()
    kind = "律师函"
    base = clean_batch_name(batch_name)
    width = len(str(row_count))
    archive = path = None
    first = 1
    written = 0
    part_number = 0
    roster_hint = f"{base}-0000.txt" if split else f"{base}.txt"
    zip_overhead = zipfile.sizeEndCentDir + _entry_size(roster_hint, 0)
    content_size = zip_overhead
    roster = bytearray()

    def finish(last):
        nonlocal archive, path
        suffix = f"-{part_number:03d}" if split else ""
        roster_name = f"{base}{suffix}.txt"
        archive.writestr(roster_name, roster)
        archive.close()
        archive = None
        summary = (f"定制图 · {kind} · 第 {part_number:,} 包\n第 {first:,}–{last:,} 条，共 {row_count:,} 条\n"
                   f"版式：{tpl['label']}｜名单：{roster_name}")
        completed = LetterPart(path, first, last, summary, roster_name, bytes(roster))
        path = None
        return completed

    try:
        for index, row in enumerate(rows, 1):
            if cancelled():
                raise ValueError("本次任务已取消。")
            if index > row_count:
                raise ValueError("名单条数发生变化，请重新上传。")
            name, phone = pick(row, "name"), pick(row, "phone")
            filename = f"{index:0{width}d}_{safe_name(name, '未命名')[:60]}_{phone}.png"
            line = (f"{phone}\t{name}\n" if order == "phone_first" else f"{name}\t{phone}\n").encode("utf-8")
            prepared = prepare_row(row, creditor, date_text, contacts, f"{reference}-{index:0{width}d}", profile)
            with renderer.render(prepared) as image, io.BytesIO() as png:
                image.save(png, format="PNG", dpi=(dpi, dpi))
                content = png.getvalue()
            cost = _entry_size(filename, len(content)) + len(line)
            if cost + zip_overhead > max_output or (not split and content_size + cost > max_output):
                raise ValueError("成品 ZIP 超出发送大小上限，请减少名单条数后重试。")
            if archive is not None and (content_size + cost > max_output or (split and index - first >= 10_000)):
                yield finish(index - 1)
                roster.clear()
                content_size = zip_overhead
                first = index
            if archive is None:
                part_number += 1
                suffix = f"-{part_number:03d}" if split else ""
                path = Path(workdir) / f"{base}{suffix}.zip"
                archive = zipfile.ZipFile(path, "x", compression=zipfile.ZIP_STORED, allowZip64=False)
            archive.writestr(filename, content)
            roster.extend(line)
            content_size += cost
            written = index
            progress(written)
        if written != row_count:
            raise ValueError("名单条数发生变化，请重新上传。")
        yield finish(written)
    finally:
        if archive is not None:
            archive.close()
        if path is not None:
            path.unlink(missing_ok=True)


def generate_zip(rows, tpl, workdir, creditor, date_text, urls, dpi=200, order="name_first", **kwargs):
    """Single ZIP helper for callers that explicitly require one archive."""
    parts = iter_letter_parts(rows, len(rows), tpl, workdir, creditor, date_text, urls, dpi, order,
                              split=False, **kwargs)
    try:
        part = next(parts)
    finally:
        parts.close()
    return part.path, part.summary
