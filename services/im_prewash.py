"""苹果 iMessage 洗数据「预撞库」：先按本地库把号码拆成苹果 / 安卓，再送群洗。

业务背景（老板原话）：洗数据里有「苹果 iM」和「苹果 iM 撞库」两个服务。
撞库只查本地号码库（phone_profiles），不花钱也不占群里的工位；
送群洗的苹果 iM 才是真金白银按行数计费。

当前流程：

1. 用户点「🍎 苹果 iMessage」提交（不是「苹果 iM 撞库」那一项）时，
   先用本地库把这批号码拆成两份：
   · 苹果（本地库命中）→ 带随机码发给小号 → 洗数据群洗；
   · 安卓（本地库没命中，含库里没有的号）→ 不送群，留在本地；
2. 群洗回来的苹果结果单独发回，并按原文件记录洗回来的苹果号码；
3. 等结果到齐后，从每个完整原文件里删掉这些苹果号码，每个原文件只发一份安卓差集。

为什么只送苹果：安卓号送群洗是白花钱，本地库已经能判掉；
而且用户真正要的是苹果号的清洗结果；安卓结果按「原文件 - 洗回苹果」生成。

号码状态按 7 位随机码落盘（`%TEMP%/dq_im_prewash` 下的 meta 与号码清单），
供手动降级命令使用，7 天后自动清理。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time

# 状态目录：放在系统临时目录，和用户的 tmp_workdir 分开，
# 这样上传目录被 cleanup_state 删掉之后合并状态还在。
STATE_DIR = os.path.join(tempfile.gettempdir(), "dq_im_prewash")

# library_size() / has_apple_phones() 的缓存：几千万行的扫描不能每次提交都跑
_LIB_CACHE: dict[str, float] = {"ts": 0.0, "n": 0, "has_ts": 0.0, "has": 0}
LIB_CACHE_TTL = 600.0   # 秒；导入/清空库时会主动失效
# 状态保留时长：群洗结果一般几分钟内回来，留 7 天足够排查
STATE_TTL_SECONDS = 7 * 24 * 60 * 60

_PREFIX_RE = re.compile(r"^[a-zA-Z0-9]{5,10}_")   # 随机码前缀（群回传名前面那串）
_FIELD_SPLIT_RE = re.compile(r"[-_—－\s]+")
_DIGITS_RE = re.compile(r"^\d+$")
_CODE_RE = re.compile(r"^[A-Za-z0-9]{7}$")
_ANDROID_TOKENS = ("安卓", "android")
# 群里可能用的安卓标签（倒数第二段），全部小写比较
_ANDROID_LABELS = {"安卓", "安卓机", "安卓号", "安卓版", "andriod", "android"}

# 同一随机码的多个结果文件是并发到达的，合并状态必须串行读改写
_LOCK = threading.Lock()


# ---------------- 开关 ----------------

DEFAULT_MIN_ROWS = 5000      # 默认：5000 行以上才走预撞库


def min_rows(session) -> int:
    """多少行以上才做预撞库（0 = 不限制，永远做）。"""
    from database import get_config

    raw = (get_config(session, "im_prewash_min_rows", "") or "").strip()
    if not raw:
        return DEFAULT_MIN_ROWS
    try:
        return max(0, int(float(raw)))
    except ValueError:
        return DEFAULT_MIN_ROWS


def set_min_rows(session, rows: int) -> int:
    from database import set_config

    value = max(0, int(rows))
    set_config(session, "im_prewash_min_rows", str(value))
    return value


def enabled(session) -> bool:
    """读取「苹果 iM 预撞库」开关（后台可配，默认开启）。"""
    from database import get_config

    try:
        raw = (get_config(session, "im_prewash", "1") or "").strip().lower()
    except Exception:
        return True
    return raw not in ("0", "false", "off", "no", "关", "关闭")


def library_size(session, ttl: float | None = None) -> int:
    """本地库里有多少个「苹果」号（撞库前的兜底检查用）。

    库里一个苹果号都没有时，整批都会被判成安卓 —— 那样用户的苹果数据
    会被当成「全是安卓」免费放走，根本送不进洗数据群。
    所以苹果名单为空时调用方要跳过预撞库，走原来整批送群的流程。

    性能：这是个 `count(*) where kind='苹果'`，在几千万行的库上是重查询，
    而它只在「提交洗数据」时用来判空 —— 所以结果缓存 LIB_CACHE_TTL 秒，
    导入/清空库的时候调用 invalidate_library_cache() 立刻失效。
    """
    from sqlalchemy import func, select

    from database import PhoneProfile

    now = time.time()
    ttl = LIB_CACHE_TTL if ttl is None else ttl
    if ttl > 0 and _LIB_CACHE["ts"] and now - _LIB_CACHE["ts"] < ttl:
        return _LIB_CACHE["n"]

    try:
        n = int(
            session.scalar(
                select(func.count())
                .select_from(PhoneProfile)
                .where(PhoneProfile.kind == "苹果")
            )
            or 0
        )
    except Exception:
        # 查不出来就用上次的值（总比把整批当安卓强）
        return _LIB_CACHE["n"]

    if ttl > 0:
        _LIB_CACHE["ts"] = now
        _LIB_CACHE["n"] = n
    return n


def has_apple_phones(session, ttl: float | None = None) -> bool:
    """库里**有没有**苹果号（撞库前的兜底检查）。

    这里只要「有没有」，不要「有多少」：
    `SELECT 1 ... WHERE kind='苹果' LIMIT 1` 命中一行就返回，几千万行的库也是毫秒级；
    而 `count(*)` 在没有索引时要扫全表 —— 之前 `/库优化` 删掉了 kind 索引，
    提交洗数据时这个 count 直接卡住事件循环，用户看到就是「点了没反应」。

    结果同样缓存 LIB_CACHE_TTL 秒，导入/清空库时由 invalidate_library_cache() 失效。
    """
    from sqlalchemy import select

    from database import PhoneProfile

    now = time.time()
    ttl = LIB_CACHE_TTL if ttl is None else ttl
    if ttl > 0 and _LIB_CACHE.get("has_ts") and now - _LIB_CACHE["has_ts"] < ttl:
        return bool(_LIB_CACHE.get("has"))

    try:
        row = session.execute(
            select(PhoneProfile.phone)
            .where(PhoneProfile.kind == "苹果")
            .limit(1)
        ).first()
        has = row is not None
    except Exception:
        # 查不出来就按「有」处理：宁可多送群，也不能把用户的苹果数据当安卓免费放走
        return True

    if ttl > 0:
        _LIB_CACHE["has_ts"] = now
        _LIB_CACHE["has"] = 1 if has else 0
    return has


def invalidate_library_cache() -> None:
    """导入 / 清空号码库之后调用：下次 library_size / has_apple_phones 重新查库。"""
    _LIB_CACHE["ts"] = 0.0
    _LIB_CACHE["n"] = 0
    _LIB_CACHE["has_ts"] = 0.0
    _LIB_CACHE["has"] = 0


# ---------------- 号码读写 ----------------

def _read_phones(path: str) -> list[str]:
    """读一个 txt，按出现顺序取出全部手机号。"""
    from services.file_ops import decode_bytes, read_file
    from utils.phone_db import extract_numbers as extract_phones

    return extract_phones(decode_bytes(read_file(path)))


def read_files_phones(files: list) -> list[str]:
    """Read and deduplicate phone numbers from a selected set of wash files."""
    phones = []
    for item in files or []:
        phones.extend(_read_phones(item.get("path") or ""))
    return list(dict.fromkeys(phone for phone in phones if phone))


def _write_lines(path: str, lines: list[str]) -> None:
    """写文本文件（一行一个号码，UTF-8）。"""
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines))


_KNOWN_EXTS = (".txt", ".text", ".csv", ".xlsx", ".xls", ".zip", ".json")


def _strip_ext(name: str) -> str:
    """只去掉**认识的扩展名**。

    不能用 `os.path.splitext`：用户把文件叫 `2.4.txt` 时，去掉前缀/后缀之后
    名字是 `2.4`，splitext 会把 `.4` 当成扩展名，结果只剩 `2` ——
    这就是「安卓那份文件名对不上原名」的原因。
    """
    low = name.lower()
    for ext in _KNOWN_EXTS:
        if low.endswith(ext):
            return name[: -len(ext)]
    return name


def file_stem(name: str) -> str:
    """取文件名主体（去掉扩展名与路径），最多 50 字，避免文件名过长。"""
    from services.file_ops import sanitize_filename

    base = os.path.basename(str(name or "").replace("\\", "/"))
    stem = _strip_ext(base) or "result"
    return (sanitize_filename(stem) or "result")[:50]


def _unique_name(name: str, used: set) -> str:
    """同一批里两个同名文件不能互相覆盖，重名自动加 (2)(3)。"""
    if name not in used:
        used.add(name)
        return name
    stem, ext = os.path.splitext(name)
    n = 2
    while f"{stem}({n}){ext}" in used:
        n += 1
    final = f"{stem}({n}){ext}"
    used.add(final)
    return final


# ---------------- 本地撞库拆分 ----------------

def split_files(files: list, workdir: str) -> dict:
    """把这批上传文件按本地号码库拆成「苹果（送群洗）/ 安卓（不送群）」。

    files: 上传时登记的 [{"name", "path", "lines", "phones"}, ...]
    返回：
        apple_files    送群洗的苹果文件（可直接替换 files 传给转发流程）
        android_files  撞库安卓文件（全部安卓时直接发给用户）
        android        撞库安卓号码（原样保留，含重复，供兼容旧流程）
        source_files   每个输入文件的原始号码清单、安卓预筛清单与回传路由
        stats          统计：files / phones / apple / android
    """
    from database import SessionLocal, lookup_phone_profiles

    os.makedirs(workdir, exist_ok=True)

    # 逐文件处理，写出规范化的原始号码清单，后面用「原始清单 - 洗回苹果」生成唯一安卓文件。
    apple_files: list[dict] = []
    android_files: list[dict] = []
    source_files: list[dict] = []
    android_all: list[str] = []
    used_names: set = set()
    used_delivery_names: set[str] = set()
    apple_total = 0
    apple_all: list[str] = []
    phone_total = 0

    for idx, f in enumerate(files):
        # 不去重：用户给多少行就洗多少行、算多少行的钱，重复号码照洗
        phones = [p for p in _read_phones(f.get("path") or "") if p]
        phone_total += len(phones)
        if not phones:
            continue

        kinds: dict[str, str] = {}
        with SessionLocal() as session:
            kinds = lookup_phone_profiles(session, phones)

        stem = clean_stem(f.get("name") or "input.txt")
        base = stem.strip(" -_—.") or "result"   # 剥掉尾部残留分隔符，文件名好看点
        apple = [p for p in phones if kinds.get(p) == "苹果"]
        # 不去重：用户给多少行就洗多少行、算多少行的钱，重复号码照洗。
        # （去重只发生在「洗好的苹果自动入库」那一步，见 bulk_upsert_phone_profiles）
        android = [p for p in phones if kinds.get(p) != "苹果"]
        bill_lines = len(phones)
        input_path = os.path.join(workdir, f"source{idx}_input.txt")
        _write_lines(input_path, phones)
        apple_total += len(apple)
        apple_all.extend(apple)
        android_all.extend(android)
        del phones
        apple_name = None
        android_path = None
        if apple:
            # 送群的文件名**不带「苹果」标记**：群里会自己再追加 `-苹果-N`，
            # 我们再加一遍就变成 `12.2-_苹果_16494-苹果-5060.txt`（两个苹果），
            # 客户下载到的文件名也跟着难听。这里只用原名（同名自动加 (2)）。
            apple_name = _unique_name(f"{base}.txt", used_names)
            path = os.path.join(workdir, f"pre{idx}_{apple_name}")
            _write_lines(path, apple)
            apple_files.append(
                {
                    "name": apple_name,
                    "path": path,
                    "lines": len(apple),
                    "phones": len(apple),
                    # 计费口径：这个文件对应源文件的原始行数（不去重、不因为只洗苹果而少收）
                    "bill_lines": bill_lines,
                    "src": f.get("name") or "",
                }
            )
        if android:
            name = _unique_name(f"{base}_安卓_{len(android)}.txt", used_names)
            android_path = os.path.join(workdir, f"pre{idx}_安卓_{name}")
            _write_lines(android_path, android)
            android_files.append(
                {
                    "name": name,
                    "delivery_name": _unique_name(
                        f"{file_stem(f.get('name') or base)}-安卓-{len(android)}.txt",
                        used_delivery_names,
                    ),
                    "source": f.get("name") or base,
                    "path": android_path,
                    "lines": len(android),
                    "phones": len(android),
                }
            )
        source_files.append(
            {
                "source_index": idx,
                # 保存完整原始清单；最终安卓 = 原始清单减去群洗回来的苹果号码。
                "input_path": input_path,
                "input_count": bill_lines,
                "route": apple_name or "",
                "stem": base,
                "source": f.get("name") or "",
                "pre_path": android_path or "",
                "pre_count": len(android),
            }
        )

    return {
        "apple_files": apple_files,
        "apple": list(dict.fromkeys(apple_all)),
        "android_files": android_files,
        "android": android_all,
        "source_files": source_files,
        "stats": {
            "files": len(files),
            "phones": phone_total,
            "apple": apple_total,
            "android": len(android_all),
        },
    }


# ---------------- 状态落盘 ----------------

def _safe_code(code: str) -> str:
    """随机码只能是 7 位字母数字，别的一律当没有（防路径穿越）。"""
    code = str(code or "")
    return code if _CODE_RE.match(code) else ""


def _paths(code: str) -> tuple[str, str, str]:
    return (
        os.path.join(STATE_DIR, f"{code}.json"),
        os.path.join(STATE_DIR, f"{code}.pre.txt"),
        os.path.join(STATE_DIR, f"{code}.post.txt"),
    )


def _sent_path(code: str) -> str:
    return os.path.join(STATE_DIR, f"{code}.sent.txt")


def has_sent_list(code: str) -> bool:
    """Whether this task has a prewash sent-phone list for exact reconciliation."""
    code = _safe_code(code)
    return bool(code and os.path.isfile(_sent_path(code)))


def _source_paths(code: str, index: int) -> tuple[str, str]:
    return (
        os.path.join(STATE_DIR, f"{code}.source{index}.pre.txt"),
        os.path.join(STATE_DIR, f"{code}.source{index}.post.txt"),
    )


def _source_input_path(code: str, index: int) -> str:
    return os.path.join(STATE_DIR, f"{code}.source{index}.input.txt")


def _source_apple_path(code: str, index: int) -> str:
    return os.path.join(STATE_DIR, f"{code}.source{index}.apple.txt")


def _got_path(code: str) -> str:
    return os.path.join(STATE_DIR, f"{code}.got.txt")


# ---------------- 降级对账：送群的苹果 vs 群里判定的苹果 ----------------

def save_sent(code: str, phones: list) -> int:
    """记下这一批**实际送群**的号码（本地库判定为苹果的那部分）。

    有了它才能算「群里到底否掉了哪些」：送群的减去回来的苹果，
    剩下的就是被否掉的 —— 不依赖群里是否单独回一份「安卓」结果。
    """
    code = _safe_code(code)
    if not code:
        return 0
    items = list(dict.fromkeys(p for p in (phones or []) if p))
    if not items:
        return 0
    try:
        _ensure_dir()
        _write_lines(_sent_path(code), items)
        return len(items)
    except Exception as e:
        print(f"[im-pre] 记录送群号码失败 {code}: {e}")
        return 0


def add_got(code: str, phones: list) -> int:
    """记下群里**判定成苹果**、已经回到我们手上的号码（可多次累加）。"""
    code = _safe_code(code)
    if not code:
        return 0
    items = [p for p in (phones or []) if p]
    if not items:
        return 0
    try:
        _ensure_dir()
        path = _got_path(code)
        existing = set(_read_lines(path)) if os.path.exists(path) else set()
        new = [p for p in dict.fromkeys(items) if p not in existing]
        if new:
            with open(path, "a", encoding="utf-8") as fh:
                for p in new:
                    fh.write(p + "\n")
        return len(new)
    except Exception as e:
        print(f"[im-pre] 记录已回苹果失败 {code}: {e}")
        return 0


def reconcile_rejects(code: str) -> dict:
    """算出「送群了但没回成苹果」的号码：这些就是该降级的。

    返回 {"sent": N, "got": M, "rejects": [...], "unexpected": [...]}；
    unexpected 是「回来的苹果里有、但我们没送过的号」——出现这种情况说明数据对不上
    （混了任务、或者号被改过），调用方应当跳过这次降级。
    """
    code = _safe_code(code)
    if not code:
        return {"sent": 0, "got": 0, "rejects": [], "unexpected": []}
    sent_path = _sent_path(code)
    if not os.path.exists(sent_path):
        return {"sent": 0, "got": 0, "rejects": [], "unexpected": []}
    sent = _read_lines(sent_path)
    sent_set = set(sent)
    got = set(_read_lines(_got_path(code))) if os.path.exists(_got_path(code)) else set()
    rejects = [p for p in sent if p not in got]
    unexpected = [p for p in got if p not in sent_set]
    return {
        "sent": len(sent),
        "got": len(got),
        "rejects": rejects,
        "unexpected": unexpected,
    }


def clear_rejects(code: str) -> None:
    """降级完把对账文件删掉，避免下次重复处理。"""
    code = _safe_code(code)
    if not code:
        return
    for path in (_sent_path(code), _got_path(code)):
        try:
            os.remove(path)
        except OSError:
            pass


def _ensure_dir() -> None:
    os.makedirs(STATE_DIR, exist_ok=True)


def _cleanup_expired_locked() -> None:
    """清掉超过保留期的状态（只在写状态时顺手做，不额外跑后台任务）。"""
    try:
        cutoff = time.time() - STATE_TTL_SECONDS
        for name in os.listdir(STATE_DIR):
            path = os.path.join(STATE_DIR, name)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                continue
    except Exception:
        pass


def _write_meta(path: str, meta: dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False)
    os.replace(tmp, path)


def save_state(
    code: str,
    user_id: int,
    stem: str,
    android: list,
    submitted: int,
    sources: list[dict] | None = None,
) -> bool:
    """登记本任务的安卓号码；可选地按原输入文件分开保存。"""
    code = _safe_code(code)
    if not code:
        return False
    android = [p for p in (android or []) if p]
    meta_path, pre_path, post_path = _paths(code)
    with _LOCK:
        try:
            _ensure_dir()
            _cleanup_expired_locked()
            _write_lines(pre_path, android)
            # 新任务必须从空的「洗完安卓」开始：同码残留（上次跑测试/极端撞码）不能算进来
            _write_lines(post_path, [])
            meta = {
                "user": int(user_id),
                "stem": stem or "result",
                "submitted": int(submitted or 0),
                "pre": len(android),
                "post": 0,
                "ts": int(time.time()),
            }
            if sources is not None:
                import shutil

                source_records = []
                for index, source in enumerate(sources):
                    source_pre, source_post = _source_paths(code, index)
                    source_input = _source_input_path(code, index)
                    source_apple = _source_apple_path(code, index)
                    # The complete source is stored once below; do not duplicate its
                    # locally screened Android partition in the per-source state.
                    _write_lines(source_pre, [])
                    _write_lines(source_post, [])
                    input_path_src = str(source.get("input_path") or "")
                    if not input_path_src or not os.path.isfile(input_path_src):
                        raise FileNotFoundError(
                            f"original source file missing: {input_path_src or source.get('source') or index}"
                        )
                    shutil.copyfile(input_path_src, source_input)
                    input_count = int(source.get("input_count") or 0)
                    if _count_lines(source_input) != input_count:
                        raise OSError(f"original source count mismatch: {source.get('source') or index}")
                    _write_lines(source_apple, [])
                    source_records.append(
                        {
                            "source_index": int(source.get("source_index", index)),
                            "route": str(source.get("route") or ""),
                            "stem": str(source.get("stem") or "result"),
                            "source": str(source.get("source") or ""),
                            "input_file": os.path.basename(source_input),
                            "input_count": input_count,
                            "apple_file": os.path.basename(source_apple),
                            "apple_count": 0,
                            "apple_seen": False,
                            "apple_parse_failed": False,
                            "result_ready": False,
                            "residual_sent": False,
                            "active": True,
                            "pre_file": os.path.basename(source_pre),
                            "post_file": os.path.basename(source_post),
                            "pre": 0,
                            "post": 0,
                            "sent": False,
                            "sent_post": 0,
                        }
                    )
                meta["sources"] = source_records
                meta["unmatched_file"] = os.path.basename(
                    os.path.join(STATE_DIR, f"{code}.unmatched.post.txt")
                )
                meta["unmatched"] = 0
                meta["unmatched_apple_file"] = os.path.basename(
                    os.path.join(STATE_DIR, f"{code}.unmatched.apple.txt")
                )
                meta["unmatched_apple"] = 0
                meta["routing_ready"] = False
                meta["finalized"] = False
                _write_lines(os.path.join(STATE_DIR, meta["unmatched_file"]), [])
                _write_lines(os.path.join(STATE_DIR, meta["unmatched_apple_file"]), [])
            _write_meta(meta_path, meta)
            return True
        except Exception as e:
            print(f"[im-pre] 登记撞库安卓失败 {code}: {e}")
            return False


def load_state(code: str) -> dict | None:
    """读本任务的合并状态；没有就返回 None。"""
    code = _safe_code(code)
    if not code:
        return None
    meta_path, _pre, _post = _paths(code)
    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def state_exists(code: str) -> bool:
    return load_state(code) is not None


def ensure_state(code: str, user_id: int, stem: str, submitted: int = 0) -> bool:
    """给「没走预撞库」的任务补一份合并状态。

    什么时候会用到：本地库没有苹果号 / 用户关掉了预撞库 / 老任务 ——
    这时机器人没登记过撞库安卓，但群里照样会判出安卓，
    那份也得发回给用户，所以第一次见到安卓结果时把状态补上（撞库那份为空）。
    """
    if state_exists(code):
        return True
    return save_state(code, user_id, stem or "result", [], submitted)


def add_washed_android(code: str, phones: list, source_name: str = "") -> int:
    """登记群里判定出来的安卓，可按来源文件归类并返回本次条数。

    追加写、不去重：多个结果文件并发到达时不会互相覆盖，
    号码按群里给的原始顺序原样记下来。
    """
    code = _safe_code(code)
    phones = [p for p in (phones or []) if p]
    if not code or not phones:
        return 0
    meta_path, _pre, post_path = _paths(code)
    with _LOCK:
        if not os.path.exists(meta_path):
            return 0
        try:
            meta = load_state(code) or {}
            sources = meta.get("sources")
            target_path = post_path
            matched_source = None
            if isinstance(sources, list):
                matches = []
                if source_name:
                    route_key = file_stem(clean_stem(source_name))
                    matches = [
                        source
                        for source in sources
                        if source.get("route")
                        and file_stem(clean_stem(source["route"])) == route_key
                    ]
                if len(matches) == 1 and not meta.get("finalized"):
                    matched_source = matches[0]
                    target_path = os.path.join(
                        STATE_DIR, os.path.basename(matched_source["post_file"])
                    )
                elif "unmatched_file" in meta and not meta.get("finalized"):
                    target_path = os.path.join(
                        STATE_DIR, os.path.basename(meta["unmatched_file"])
                    )

            with open(target_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(phones))
                fh.write("\n")
            # 仍保留整批安卓清单，供旧的「手动降级」工具查看。
            if target_path != post_path:
                try:
                    with open(post_path, "a", encoding="utf-8", newline="\n") as fh:
                        fh.write("\n".join(phones))
                        fh.write("\n")
                except OSError as e:
                    # The per-source file is the customer delivery source of truth;
                    # the aggregate copy only supports the manual downgrade command.
                    print(f"[im-pre] 追加安卓兼容清单失败 {code}: {e}")
            if matched_source is not None:
                matched_source["post"] = int(matched_source.get("post") or 0) + len(phones)
            elif "unmatched_file" in meta:
                meta["unmatched"] = int(meta.get("unmatched") or 0) + len(phones)
            meta["post"] = int(meta.get("post") or 0) + len(phones)
            _write_meta(meta_path, meta)
        except Exception as e:
            print(f"[im-pre] 记录洗完安卓失败 {code}: {e}")
            return 0
    return len(phones)


def add_washed_apple(
    code: str, phones: list, source_name: str, parse_ok: bool = True
) -> int:
    """记录按来源回来的苹果号码，最终从原文件中删除这些号码。"""
    code = _safe_code(code)
    phones = [p for p in (phones or []) if p]
    if not code:
        return 0
    meta_path, _pre, _post = _paths(code)
    with _LOCK:
        if not os.path.isfile(meta_path):
            return 0
        try:
            meta = load_state(code) or {}
            sources = meta.get("sources")
            if not isinstance(sources, list):
                return 0
            route_key = file_stem(clean_stem(source_name)).casefold() if source_name else ""
            matches = [
                source
                for source in sources
                if route_key
                and source.get("route")
                and file_stem(clean_stem(source["route"])).casefold() == route_key
            ]
            if len(matches) != 1:
                unmatched_file = meta.get("unmatched_apple_file")
                if unmatched_file and phones:
                    unmatched_path = os.path.join(
                        STATE_DIR, os.path.basename(unmatched_file)
                    )
                    with open(unmatched_path, "a", encoding="utf-8", newline="\n") as fh:
                        fh.write("\n".join(phones) + "\n")
                    meta["unmatched_apple"] = int(meta.get("unmatched_apple") or 0) + len(phones)
                if not parse_ok:
                    meta["unmatched_apple_parse_failed"] = True
                _write_meta(meta_path, meta)
                return 0

            source = matches[0]
            if source.get("residual_sent") or source.get("result_ready"):
                return 0
            source["apple_seen"] = True
            source["apple_parse_failed"] = not parse_ok
            if phones:
                apple_path = os.path.join(
                    STATE_DIR, os.path.basename(source.get("apple_file") or "")
                )
                with open(apple_path, "a", encoding="utf-8", newline="\n") as fh:
                    fh.write("\n".join(phones) + "\n")
                source["apple_count"] = int(source.get("apple_count") or 0) + len(phones)
            if not source.get("residual_sent"):
                meta["finalized"] = False
            _write_meta(meta_path, meta)
            return len(phones)
        except Exception as e:
            print(f"[im-pre] 记录洗回苹果失败 {code}: {e}")
            return 0


def confirm_source_result(code: str, source_name: str, *, no_apple: bool = False) -> int | None:
    """Confirm one source after delivering Apple, or receiving an explicit zero Apple count."""
    code = _safe_code(code)
    if not code or not source_name:
        return None
    meta_path, _, _ = _paths(code)
    route = file_stem(clean_stem(source_name)).casefold()
    with _LOCK:
        meta = load_state(code) or {}
        matches = [
            (index, source) for index, source in enumerate(meta.get("sources") or [])
            if source.get("active", True)
            and source.get("route")
            and file_stem(clean_stem(source["route"])).casefold() == route
        ]
        if len(matches) != 1:
            return None
        index, source = matches[0]
        if no_apple:
            if source.get("apple_count") or source.get("apple_parse_failed"):
                return None
        elif not source.get("apple_seen") or source.get("apple_parse_failed"):
            return None
        if source.get("residual_sent") or source.get("result_ready"):
            return None
        source["result_ready"] = True
        source["no_apple_confirmed"] = no_apple
        _write_meta(meta_path, meta)
        return index


def source_ready(source: dict) -> bool:
    return not source.get("route") or bool(source.get("result_ready"))


def needs_apple_recovery(state: dict, filename: str, caption: str) -> bool:
    if not needs_count_probe(filename) and is_android_result(filename, caption):
        return False
    route = file_stem(clean_stem(filename)).casefold()
    return any(
        source.get("active", True)
        and source.get("route")
        and not source_ready(source)
        and not source.get("residual_sent")
        and file_stem(clean_stem(source["route"])).casefold() == route
        for source in state.get("sources") or []
    )


def build_android_residual_files(code: str, *, ready_only: bool = False) -> list[dict]:
    """Build one Android file per source: original numbers minus returned Apple numbers."""
    code = _safe_code(code)
    meta = load_state(code) if code else None
    if not meta or not isinstance(meta.get("sources"), list):
        return []

    outputs: list[dict] = []
    with _LOCK:
        meta = load_state(code) or {}
        sources = meta.get("sources") or []
        used_names = {s["residual_name"] for s in sources if s.get("residual_name")}
        if not ready_only and meta.get("unmatched_apple_parse_failed"):
            raise OSError(f"unmatched Apple result could not be parsed for {code}")
        unmatched_file = meta.get("unmatched_apple_file")
        unmatched_apple: set[str] = set()
        if not ready_only and unmatched_file:
            unmatched_path = os.path.join(STATE_DIR, os.path.basename(unmatched_file))
            if not os.path.isfile(unmatched_path):
                raise FileNotFoundError(f"unmatched Apple state missing for {code}")
            if _count_lines(unmatched_path) != int(meta.get("unmatched_apple") or 0):
                raise OSError(f"unmatched Apple count mismatch for {code}")
            unmatched_apple.update(_read_line_set(unmatched_path))

        for index, source in enumerate(sources):
            if not source.get("active", True) or source.get("residual_sent"):
                continue
            if ready_only and not source_ready(source):
                continue
            if source.get("apple_parse_failed"):
                raise OSError(
                    f"Apple result for {source.get('source') or index} could not be parsed"
                )
            input_path = os.path.join(
                STATE_DIR, os.path.basename(source.get("input_file") or "")
            )
            apple_path = os.path.join(
                STATE_DIR, os.path.basename(source.get("apple_file") or "")
            )
            if not os.path.isfile(input_path) or not os.path.isfile(apple_path):
                raise FileNotFoundError(f"source state missing for {code}, index {index}")
            if _count_lines(apple_path) != int(source.get("apple_count") or 0):
                raise OSError(f"Apple count mismatch for {code}, index {index}")
            apple_set = _read_line_set(apple_path)
            apple_set.update(unmatched_apple)

            temp_path = os.path.join(STATE_DIR, f"{code}.android.residual{index}.tmp")
            input_count = 0
            residual_count = 0
            try:
                with open(input_path, "r", encoding="utf-8") as src, open(
                    temp_path, "w", encoding="utf-8", newline="\n"
                ) as dst:
                    for line in src:
                        phone = line.strip()
                        if not phone:
                            continue
                        input_count += 1
                        if phone not in apple_set:
                            dst.write(phone + "\n")
                            residual_count += 1
                if input_count != int(source.get("input_count") or 0):
                    raise OSError(f"original count mismatch for {code}, index {index}")
                if residual_count == 0:
                    os.remove(temp_path)
                    source["residual_sent"] = True
                    continue
                stem = file_stem(source.get("source") or source.get("stem") or "result")
                name = source.get("residual_name") or _unique_name(
                    f"{stem}-安卓-{residual_count}.txt", used_names
                )
                source["residual_name"] = name
                path = os.path.join(STATE_DIR, f"{code}.android.residual{index}.txt")
                os.replace(temp_path, path)
                outputs.append(
                    {
                        "path": path,
                        "name": name,
                        "total": residual_count,
                        "source_index": index,
                        "source_name": source.get("source") or name,
                        "no_apple_confirmed": bool(source.get("no_apple_confirmed")),
                    }
                )
            except Exception:
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
                raise
        _write_meta(_paths(code)[0], meta)
    return outputs


def _read_lines(path: str) -> list[str]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return [ln.strip() for ln in fh if ln.strip()]
    except Exception:
        return []


def _count_lines(path: str) -> int:
    with open(path, "r", encoding="utf-8") as fh:
        return sum(1 for line in fh if line.strip())


def _read_line_set(path: str) -> set[str]:
    with open(path, "r", encoding="utf-8") as fh:
        return {line.strip() for line in fh if line.strip()}


def washed_android(code: str) -> list[str]:
    """读取这个任务里「群里判定成安卓」的号码（post.txt）。

    手动降级用：/降级 <码> 就是拿这份名单去库里改 kind。
    """
    code = _safe_code(code)
    if not code:
        return []
    _meta_path, _pre_path, post_path = _paths(code)
    try:
        return _read_lines(post_path)
    except Exception as exc:
        print(f"[im-pre] 读取洗完安卓失败 {code}: {exc}")
        return []


def build_merged(code: str) -> dict | None:
    """合成旧版整批安卓文件，供旧任务与兼容接口使用。

    直接相加、不去重（2026-11-28.7 按需求回退）：撞库那份在前，
    群里判出来的接在后面，一行不多一行不少。
    去重只在「洗好的苹果自动入库」那一步做，发给客户的结果保持原样。
    """
    code = _safe_code(code)
    if not code:
        return None
    meta = load_state(code)
    if not meta:
        return None
    _meta_path, pre_path, post_path = _paths(code)
    with _LOCK:
        pre = _read_lines(pre_path)
        post = _read_lines(post_path)
        merged = pre + post
        if not merged:
            return None

        path = os.path.join(STATE_DIR, f"{code}.android.txt")
        try:
            _ensure_dir()
            _write_lines(path, merged)
        except Exception as e:
            print(f"[im-pre] 写安卓合计失败 {code}: {e}")
            return None

    stem = file_stem(meta.get("stem") or "result")
    return {
        "path": path,
        # 文件名不写「合计」：客户看到的就应该是「原名_安卓_N.txt」这种普通结果名
        "name": f"{stem}_安卓_{len(merged)}.txt",
        "pre": len(pre),
        "post": len(post),
        "total": len(merged),
    }


def build_merged_files(code: str) -> list[dict]:
    """Legacy helper for older callers; active user delivery forwards each result file.

    Older tasks retain their original single combined result for compatibility.
    """
    code = _safe_code(code)
    meta = load_state(code) if code else None
    if not meta:
        return []
    sources = meta.get("sources")
    if not isinstance(sources, list):
        merged = build_merged(code)
        if not merged:
            return []
        merged["source_key"] = "legacy"
        return [merged]

    outputs: list[dict] = []
    used_names: set[str] = set()
    with _LOCK:
        for index, source in enumerate(sources):
            pre_path = os.path.join(STATE_DIR, os.path.basename(source.get("pre_file") or ""))
            post_path = os.path.join(STATE_DIR, os.path.basename(source.get("post_file") or ""))
            if not os.path.isfile(pre_path) or not os.path.isfile(post_path):
                raise FileNotFoundError(f"source state file missing for {code}, index {index}")
            pre = _read_lines(pre_path)
            post = _read_lines(post_path)
            if len(pre) != int(source.get("pre") or 0):
                raise OSError(f"source pre-count mismatch for {code}, index {index}")
            if len(post) != int(source.get("post") or 0):
                raise OSError(f"source post-count mismatch for {code}, index {index}")
            if source.get("sent") and int(source.get("sent_post") or 0) >= len(post):
                continue
            merged = pre + post
            if not merged:
                continue

            stem = file_stem(source.get("stem") or source.get("source") or "result")
            name = _unique_name(f"{stem}_安卓_{len(merged)}.txt", used_names)
            path = os.path.join(STATE_DIR, f"{code}.android.source{index}.txt")
            try:
                _write_lines(path, merged)
            except Exception as e:
                raise OSError(f"写安卓结果失败 {code}/{name}：{e}") from e
            outputs.append(
                {
                    "path": path,
                    "name": name,
                    "pre": len(pre),
                    "post": len(post),
                    "total": len(merged),
                    "source_key": f"source:{index}",
                    "source_index": index,
                    "post_version": len(post),
                }
            )

        unmatched_file = meta.get("unmatched_file")
        if unmatched_file:
            unmatched_path = os.path.join(STATE_DIR, os.path.basename(unmatched_file))
            if not os.path.isfile(unmatched_path):
                raise FileNotFoundError(f"unmatched state file missing for {code}")
            unmatched = _read_lines(unmatched_path)
            if len(unmatched) != int(meta.get("unmatched") or 0):
                raise OSError(f"unmatched count mismatch for {code}")
            if unmatched and int(meta.get("unmatched_sent") or 0) < len(unmatched):
                stem = file_stem(meta.get("stem") or "result")
                name = _unique_name(f"{stem}_安卓_{len(unmatched)}.txt", used_names)
                path = os.path.join(STATE_DIR, f"{code}.android.unmatched.txt")
                try:
                    _write_lines(path, unmatched)
                    outputs.append(
                        {
                            "path": path,
                            "name": name,
                            "pre": 0,
                            "post": len(unmatched),
                            "total": len(unmatched),
                            "source_key": "unmatched",
                            "source_index": None,
                            "post_version": len(unmatched),
                        }
                    )
                except Exception as e:
                    raise OSError(f"写安卓未匹配结果失败 {code}/{name}：{e}") from e
    return outputs


def _sent_key(code: str) -> str:
    return f"im_prewash_sent:{code}"


def already_sent(code: str) -> bool:
    """安卓分类结果是否已发完（重启后也不会重复发）。"""
    from database import SessionLocal, get_config

    code = _safe_code(code)
    if not code:
        return False
    try:
        with SessionLocal() as session:
            return bool(get_config(session, _sent_key(code), ""))
    except Exception:
        return False


def mark_sent(code: str) -> None:
    from database import SessionLocal, set_config

    code = _safe_code(code)
    if not code:
        return
    try:
        with SessionLocal() as session:
            set_config(session, _sent_key(code), str(int(time.time())))
    except Exception as e:
        print(f"[im-pre] 标记安卓结果已发送失败 {code}: {e}")


def is_finalized(code: str) -> bool:
    """Whether all grouped Android results for a source-aware task were sent."""
    meta = load_state(code)
    if not meta or "sources" not in meta:
        return True
    return bool(meta.get("finalized"))


def mark_finalized(code: str) -> None:
    """Mark source-aware result assembly complete after all Android files send."""
    code = _safe_code(code)
    if not code:
        return
    meta_path, _pre, _post = _paths(code)
    with _LOCK:
        meta = load_state(code)
        if not meta or "sources" not in meta:
            return
        meta["finalized"] = True
        _write_meta(meta_path, meta)


def set_active_routes(code: str, active_routes: set[str]) -> None:
    """Exclude source files that failed to reach the wash service."""
    code = _safe_code(code)
    if not code:
        return
    meta_path, _pre, _post = _paths(code)
    with _LOCK:
        meta = load_state(code)
        if not meta or not isinstance(meta.get("sources"), list):
            return
        for source in meta["sources"]:
            route = str(source.get("route") or "")
            if route:
                source["active"] = route in active_routes
                if not source["active"]:
                    source["residual_sent"] = True
        meta["routing_ready"] = True
        meta["finalized"] = False
        _write_meta(meta_path, meta)


def cleanup_source_payloads(code: str) -> None:
    """Release copied full-source and returned-Apple files after residual delivery."""
    code = _safe_code(code)
    if not code:
        return
    meta = load_state(code)
    if not meta or not meta.get("finalized"):
        return
    for index, source in enumerate(meta.get("sources") or []):
        for key in ("input_file", "apple_file", "pre_file", "post_file"):
            name = os.path.basename(str(source.get(key) or ""))
            if not name:
                continue
            try:
                os.remove(os.path.join(STATE_DIR, name))
            except OSError:
                pass
        residual_path = os.path.join(
            STATE_DIR, f"{code}.android.residual{index}.txt"
        )
        try:
            os.remove(residual_path)
        except OSError:
            pass
    unmatched = os.path.basename(str(meta.get("unmatched_apple_file") or ""))
    if unmatched:
        try:
            os.remove(os.path.join(STATE_DIR, unmatched))
        except OSError:
            pass


def mark_source_sent(code: str, source_index: int | None, post_version: int) -> None:
    """Record a completed per-source Android output so retries do not duplicate it."""
    code = _safe_code(code)
    if not code:
        return
    meta_path, _pre, _post = _paths(code)
    with _LOCK:
        meta = load_state(code)
        if not meta or "sources" not in meta:
            return
        if source_index is None:
            meta["unmatched_sent"] = max(
                int(meta.get("unmatched_sent") or 0), int(post_version)
            )
        else:
            sources = meta.get("sources") or []
            if source_index < 0 or source_index >= len(sources):
                return
            source = sources[source_index]
            source["sent"] = True
            source["residual_sent"] = True
            source["sent_post"] = max(
                int(source.get("sent_post") or 0), int(post_version)
            )
        _write_meta(meta_path, meta)


# ---------------- 结果文件识别 ----------------

# 群里的结果名常把两种数量都写进去：`原名-苹果-285-安卓-205.txt`。
# 这时候光看名字分不出这份文件装的是哪一半，得靠行数对号入座。
_COUNT_PAIR_RE = re.compile(r"苹果[^0-9]{0,4}(\d+).{0,8}?安卓[^0-9]{0,4}(\d+)")
_SINGLE_ANDROID_COUNT_RE = re.compile(r"安卓[^0-9]{0,4}(\d+)")


def count_pair(filename: str) -> tuple[int, int] | None:
    """从结果文件名里取 (苹果数, 安卓数)；名字里没同时写两个数量就返回 None。"""
    tail = _PREFIX_RE.sub("", str(filename or ""))
    m = _COUNT_PAIR_RE.search(tail)
    if not m:
        return None
    try:
        return int(m.group(1)), int(m.group(2))
    except Exception:
        return None


def needs_count_probe(filename: str) -> bool:
    """名字里同时写了苹果数和安卓数时，必须下载数一下行数才知道是哪一半。"""
    return count_pair(filename) is not None


def declares_no_apple(filename: str, caption: str) -> bool:
    """Only explicit upstream results can stand in for a missing Apple document."""
    count = apple_result_count(filename)
    if count is not None:
        return count == 0
    return bool(re.search(
        r"(?m)^[^\w\n]{0,8}苹果(?:数量|数|号数量)[ \t]*[：:][ \t]*0[ \t]*(?:个|条)?[ \t]*$",
        caption or "",
    ))


def apple_result_count(filename: str) -> int | None:
    pair = count_pair(filename)
    if pair is not None:
        return pair[0]
    match = re.search(r"(?:^|[-_—\s])(?:苹果|apple|ios)[-_—\s]*(\d{1,10})$",
                      _strip_ext(filename), flags=re.IGNORECASE)
    return int(match.group(1)) if match else None


def is_android_result(
    filename: str, caption: str = "", line_count: int | None = None
) -> bool:
    """判断群回传的这个文件是不是「安卓」那份。

    判断顺序：
    1. 名字里同时有「苹果-N-安卓-M」且给了行数：按行数对号入座
       （行数≈M 就是安卓那份，≈N 就是苹果那份）。这一步最关键 ——
       群把两种数量都写进文件名时，光看最后一段会把苹果那份也判成安卓；
    2. 否则看最后一段的标签：`…-安卓-29.txt` 这种倒数第二段是
       「安卓 / 安卓机 / android」才算（「安卓对照表」这种描述段不算）；
    3. caption 里有「安卓」也算；
    4. 兜底：整个名字以「安卓」结尾。
    """
    tail = _PREFIX_RE.sub("", str(filename or ""))
    stem = os.path.splitext(tail)[0]

    pair = count_pair(filename)
    if pair and line_count:
        apple_n, android_n = pair
        if android_n == line_count and android_n != apple_n:
            return True
        if apple_n == line_count and android_n != apple_n:
            return False

    fields = [f for f in _FIELD_SPLIT_RE.split(stem) if f]
    if len(fields) >= 2 and _DIGITS_RE.match(fields[-1]):
        label = fields[-2].strip().lower()
        if label in _ANDROID_LABELS:
            return True
        if label in ("苹果", "apple", "ios"):
            return False
        if any(label.endswith(tok) for tok in _ANDROID_TOKENS):
            return True
    if any(tok in str(caption or "").lower() for tok in _ANDROID_TOKENS):
        return True
    # 兜底：整个名字就是「xxx_安卓」
    return stem.strip().endswith("安卓")


def clean_stem(filename: str) -> str:
    """去掉结果名里的 `_苹果_285-安卓_205` 尾巴，只留用户原本的名字。

    群里的结果名可能是 `2.4_苹果_17903-苹果_10489`（两段都带计数），
    所以下面两个正则要**反复剥**，直到名字不再变化为止。
    """
    tail = str(filename or "")
    for _ in range(3):              # 历史数据里可能出现「旧码_新码_原名」，连着剥
        new_tail = _PREFIX_RE.sub("", tail)
        if new_tail == tail:
            break
        tail = new_tail
    stem = _strip_ext(tail)          # 只剥真扩展名，别把 `2.4` 的 `.4` 当扩展名
    for _ in range(4):               # 最多剥 4 段，够用了
        new = re.sub(
            r"[-_—]?\s*苹果[^0-9]{0,4}\d+(\s*[-_—]\s*安卓[^0-9]{0,4}\d+)?$", "", stem
        )
        new = re.sub(r"[-_—]?\s*安卓[^0-9]{0,4}\d+$", "", new)
        if new == stem:
            break
        stem = new
    stem = stem.strip(" -_—.")      # 剥完可能剩个尾巴分隔符，比如 `12.2-`
    return file_stem(stem or tail)
