"""内置网站 + 管理后台（aiohttp）：机器人一个服务同时提供网页与后台，免去单独部署。

- GET /                 介绍页（website/index.html）
- GET /admin            管理后台登录页
- POST /api/login/logout
- GET /api/config  POST /api/config/{key}  POST /api/reset/{key}  GET /api/stats
环境变量 ADMIN_PASSWORD 为后台密码；未配置时介绍页正常展示、后台提示不可用。
"""
import asyncio
import hashlib
import hmac
import math
import os
import re
import time
from pathlib import Path

import aiohttp
from aiohttp import web

import database
from config import settings
from utils import config_api

ROOT = Path(__file__).resolve().parent
# 介绍页可以直接对外提供的小文件（白名单，防目录遍历）
SITE_ASSETS = {"favicon.svg", "og.jpg"}
COOKIE_NAME = "dqfb_admin"
PORTAL_COOKIE = "dqfb_user"     # 网页版客户登录
COOKIE_TTL = 24 * 3600  # 登录有效期 24 小时
PORTAL_MAX_UPLOAD = 19 * 1024 * 1024   # 网页洗数据单文件上限（和机器人一致）
# 网页生成的结果文件：{token: (user_id, path, filename, 过期时间)}
_PORTAL_FILES: dict[str, tuple] = {}
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")  # 后台登录用户名，默认 admin

# ---------------- 登录防护（防暴力破解） ----------------

LOGIN_FAIL_WINDOW = 600        # 失败统计窗口（秒）
LOGIN_FAIL_MAX = 15            # 单个 IP 在窗口内失败次数上限，超过则锁定该 IP 登录
LOGIN_GLOBAL_FAIL_MAX = 100    # 全局兜底：窗口内总失败次数上限（防分布式爆破）
LOGIN_LOCK_SECONDS = 900       # 锁定时长（15 分钟）
# 可选：只允许这些 IP 登录（逗号分隔，如 "1.2.3.4,5.6.7.8"；留空 = 不限）
ADMIN_IP_WHITELIST = [x.strip() for x in os.getenv("ADMIN_IP_WHITELIST", "").split(",") if x.strip()]

# 每个 IP 的失败时间戳（用于按 IP 锁定）；全局失败时间戳（用于兜底）
_ip_failures: dict[str, list[float]] = {}
_global_failures: list[float] = []

if ADMIN_PASSWORD and len(ADMIN_PASSWORD) < 8:
    print("⚠️ 警告：ADMIN_PASSWORD 少于 8 位，容易被暴力破解，建议改成 12 位以上强密码。")

_bot = None  # 由 main.py 注入，用于给用户发到账通知（可能为 None）

# ---------------- 基础防护：限流 / 缓存 ----------------

RATE_WINDOW = 60            # 统计窗口（秒）
RATE_MAX = 90               # 普通接口：每 IP 每窗口最多请求数
LOGIN_RATE_MAX = 8          # 登录接口：每 IP 每窗口最多尝试次数
PUBLIC_CACHE_TTL = 10       # 公共接口缓存秒数

_rate_hits: dict[str, list[float]] = {}
_public_cache: dict[str, tuple[float, dict]] = {}


TRUST_PROXY = os.getenv("TRUST_PROXY", "").strip() in ("1", "true", "yes")


def _client_ip(request: web.Request) -> str:
    """取客户端 IP。

    默认**只信 TCP 对端**：X-Forwarded-For / X-Real-IP 是客户端可以随便写的，
    直连或反代没重写时用它等于让攻击者自己填 IP（绕过登录限流和白名单）。
    确认部署在可信反代后面时，把环境变量 TRUST_PROXY 设成 1 才启用。
    """
    remote = request.remote or "unknown"
    if not TRUST_PROXY:
        return remote
    value = request.headers.get("X-Forwarded-For")
    if value:
        return value.split(",")[-1].strip() or remote
    value = request.headers.get("X-Real-IP")
    if value:
        return value.strip()
    return remote


def _rate_ok(ip: str, limit: int) -> bool:
    now = time.time()
    hits = [t for t in _rate_hits.get(ip, []) if now - t < RATE_WINDOW]
    hits.append(now)
    _rate_hits[ip] = hits
    # 被大量不同 IP 刷时，控制字典规模
    if len(_rate_hits) > 20000:
        for key in [k for k, v in _rate_hits.items() if not v or now - v[-1] > RATE_WINDOW]:
            _rate_hits.pop(key, None)
    return len(hits) <= limit


def _host_only(value: str) -> str:
    """从 URL 或 Host 头里取出主机名（忽略端口、协议）。"""
    if not value:
        return ""
    if "//" in value:
        value = value.split("//", 1)[1]
    return value.split("/")[0].split(":")[0].strip().lower()


def _same_origin(request: web.Request) -> bool:
    """判断写请求是否来自后台自己的页面（防 CSRF）。

    只认浏览器的 Sec-Fetch-Site：现代浏览器一定会带，跨站表单会被标成
    cross-site。没有这个头（老浏览器、curl、脚本、反代改写）时一律放行，
    避免因为 Host/Origin 端口或域名差异把管理员自己的保存也拦掉
    —— 写请求本身仍然要求登录 cookie。
    """
    site = (request.headers.get("Sec-Fetch-Site") or "").lower()
    if site in ("cross-site", "same-site"):
        print(f"[csrf] 拒绝跨站写请求：path={request.path} site={site}")
        return False
    return True


@web.middleware
async def guard_middleware(request: web.Request, handler):
    """全站基础防护：限流 + 写接口防 CSRF。"""
    if not _rate_ok(_client_ip(request), LOGIN_RATE_MAX if request.path == "/api/login" else RATE_MAX):
        raise web.HTTPTooManyRequests(text="请求过于频繁，请稍后再试")

    # 后台写接口：必须是同源 + JSON，挡住「同站页面自动提交表单」这类 CSRF
    if (
        request.method in ("POST", "PUT", "PATCH", "DELETE")
        and request.path.startswith("/api/")
        and request.path != "/api/login"
    ):
        if not _same_origin(request):
            raise web.HTTPForbidden(text="跨站请求被拒绝")
        ctype = (request.headers.get("Content-Type") or "").lower()
        if (
            request.can_read_body
            and "application/json" not in ctype
            and request.path != "/api/portal/wash"  # 网页上传是 multipart
        ):
            raise web.HTTPUnsupportedMediaType(text="只接受 application/json")

    return await handler(request)


def _cached(key: str, builder):
    """公共接口短缓存：降低高频刷新对数据库的压力。"""
    now = time.time()
    hit = _public_cache.get(key)
    if hit and now - hit[0] < PUBLIC_CACHE_TTL:
        return hit[1]
    data = builder()
    _public_cache[key] = (now, data)
    return data


_session_secret_cache: bytes | None = None


def _secret() -> bytes:
    """登录令牌的签名密钥。

    优先用环境变量 SESSION_SECRET（推荐）；没配就随机生成一份存数据库，
    绝不再直接用 sha256(密码) —— 那样拿到一个 cookie 就能离线爆破密码。
    """
    global _session_secret_cache
    if _session_secret_cache:
        return _session_secret_cache
    env_secret = (os.getenv("SESSION_SECRET") or "").strip()
    if env_secret:
        _session_secret_cache = hashlib.sha256(env_secret.encode("utf-8")).digest()
        return _session_secret_cache
    try:
        import secrets as _secrets

        with database.SessionLocal() as session:
            stored = database.get_config(session, "web_session_secret", "")
            if not stored:
                stored = _secrets.token_hex(32)
                database.set_config(session, "web_session_secret", stored)
        _session_secret_cache = hashlib.sha256(stored.encode("utf-8")).digest()
    except Exception:
        # 数据库不可用时退回密码派生，保证后台还能用
        _session_secret_cache = hashlib.sha256(
            ("dqs:" + ADMIN_PASSWORD).encode("utf-8")
        ).digest()
    return _session_secret_cache


def _make_token(username: str = "admin") -> str:
    expires = int(time.time()) + COOKIE_TTL
    user = str(username or "admin").replace(".", "_")
    msg = f"{expires}.{user}".encode()
    sig = hmac.new(_secret(), msg, hashlib.sha256).hexdigest()
    return f"{expires}.{user}.{sig}"


def _check_token(token) -> str | None:
    """校验登录令牌，返回登录用户名；无效返回 None。"""
    if not token:
        return None
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        exp_s, user, sig = parts
        expires = int(exp_s)
    except ValueError:
        return None
    if expires < int(time.time()):
        return None
    msg = f"{exp_s}.{user}".encode()
    # 签名必须是 64 位十六进制：非 ASCII 走 compare_digest 会抛 TypeError
    if not re.fullmatch(r"[0-9a-f]{64}", sig or ""):
        return None
    if not hmac.compare_digest(sig, hmac.new(_secret(), msg, hashlib.sha256).hexdigest()):
        return None
    return user


def _auth(request: web.Request) -> str:
    """校验登录，返回登录用户名（用于审计）。"""
    if not ADMIN_PASSWORD:
        raise web.HTTPForbidden(text="未配置 ADMIN_PASSWORD，后台不可用")
    user = _check_token(request.cookies.get(COOKIE_NAME))
    if not user:
        raise web.HTTPUnauthorized(text="未登录")
    return user


# ---------------- 网页版客户登录（验证码 → cookie） ----------------


def _portal_user(request: web.Request) -> int | None:
    """读取并校验网页登录 cookie，返回 Telegram user_id。"""
    from utils import web_login

    return web_login.check_session(_secret(), request.cookies.get(PORTAL_COOKIE))


def _portal_require(request: web.Request) -> int:
    uid = _portal_user(request)
    if not uid:
        raise web.HTTPUnauthorized(text="未登录")
    return uid


async def portal_login(request: web.Request):
    """用机器人发的 6 位验证码换一个 7 天会话。"""
    from utils import web_login

    try:
        data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="请求格式错误")
    code = str(data.get("code") or "").strip()
    with database.SessionLocal() as session:
        uid = web_login.redeem_code(session, code)
    if not uid:
        return web.json_response(
            {"ok": False, "error": "验证码不正确或已过期，去机器人发 /登录 重新获取"}, status=400
        )
    resp = web.json_response({"ok": True})
    resp.set_cookie(
        PORTAL_COOKIE,
        web_login.make_session(_secret(), uid),
        max_age=web_login.SESSION_TTL,
        httponly=True,
        samesite="Lax",
        path="/",
    )
    return resp


async def portal_logout(request: web.Request):
    resp = web.json_response({"ok": True})
    resp.del_cookie(PORTAL_COOKIE, path="/")
    return resp


def _portal_user_payload(uid: int) -> dict:
    with database.SessionLocal() as session:
        user = session.get(database.User, int(uid))
        if user is None:
            return {"id": int(uid), "name": "", "balance": 0.0, "cash": 0.0, "member_text": "无会员"}
        now = database.utcnow()
        member_text = (
            f"{database.remaining_days(user)} 天"
            if user.membership_expires_at and user.membership_expires_at > now
            else "无会员"
        )
        name = user.first_name or (f"@{user.username}" if user.username else str(user.id))
        return {
            "id": int(user.id),
            "name": name,
            "username": user.username or "",
            "balance": round(float(user.wash_balance or 0), 4),
            "cash": round(float(user.cash_balance or 0), 4),
            "member_text": member_text,
        }


async def portal_me(request: web.Request):
    uid = _portal_require(request)
    return web.json_response({"ok": True, "user": _portal_user_payload(uid)})


_PORTAL_TASK_CACHE: dict[int, tuple[float, list]] = {}
PORTAL_TASK_CACHE_TTL = 2.0   # 秒：前端 5 秒轮询一次，这点缓存就够了


def _portal_tasks_for(uid: int) -> list[dict]:
    """拼这个用户最近 20 个任务（状态、进度），结果按用户缓存 2 秒。

    前端每 5 秒轮询一次，没有缓存的话每个用户每轮都会打 20 * 2 次库。
    """
    from sqlalchemy import func as _func

    from database import AppConfig, get_config

    items: list[dict] = []
    with database.SessionLocal() as session:
        codes: list[tuple[float, str]] = []
        imdb_codes: set[str] = set()
        sent_by_code: dict[str, int] = {}
        meta_by_code: dict[str, dict] = {}
        pending_by_code: dict[str, str] = {}
        total_by_code: dict[str, int] = {}

        # 一次把所有 wash_code / wash_sent / wash_prog_total 捞出来，别按码循环查
        for row in session.scalars(
            database.select(AppConfig).where(
                AppConfig.key.like("wash_code:%")
                | AppConfig.key.like("wash_sent:%")
                | AppConfig.key.like("wash_prog_total:%")
                | AppConfig.key.like("imdb_code:%")
            )
        ):
            key = row.key or ""
            if key.startswith("wash_code:"):
                code = key.split(":", 1)[-1]
                parts = (row.value or "").split(":")
                if not parts or parts[0] != str(uid):
                    continue
                ts = float(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0.0
                codes.append((ts, code))
            elif key.startswith("wash_sent:"):
                code = key.split(":", 2)[1] if key.count(":") >= 1 else ""
                sent_by_code[code] = sent_by_code.get(code, 0) + 1
            elif key.startswith("wash_prog_total:"):
                code = key.split(":", 1)[-1]
                try:
                    total_by_code[code] = int(row.value or 0)
                except ValueError:
                    total_by_code[code] = 0
            elif key.startswith("imdb_code:"):
                code = key.split(":", 1)[-1]
                parts = (row.value or "").split(":")
                if not parts or parts[0] != str(uid):
                    continue
                ts = float(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0.0
                codes.append((ts, code))
                imdb_codes.add(code)

        codes.sort(reverse=True)
        top = codes[:20]
        if top:
            wanted = {code for _ts, code in top}
            for row in session.scalars(
                database.select(AppConfig).where(
                    AppConfig.key.like("wash_meta:%")
                    | AppConfig.key.like("wash_pending:%")
                    | AppConfig.key.like("wash_prog:%")
                    | AppConfig.key.like("imdb_meta:%")
                )
            ):
                key = row.key or ""
                if key.startswith("imdb_meta:"):
                    code = key.split(":", 1)[-1]
                    if code not in wanted:
                        continue
                    try:
                        import json as _json

                        meta_by_code[code] = _json.loads(row.value or "{}")
                    except Exception:
                        meta_by_code[code] = {}
                elif key.startswith("wash_meta:"):
                    code = key.split(":", 1)[-1]
                    if code not in wanted:
                        continue
                    try:
                        import json as _json

                        meta_by_code[code] = _json.loads(row.value or "{}")
                    except Exception:
                        meta_by_code[code] = {}
                elif key.startswith("wash_pending:"):
                    code = key.split(":", 1)[-1]
                    if code in wanted:
                        pending_by_code[code] = row.value or ""
                elif key.startswith("wash_prog:"):
                    # wash_prog:{code}:{hash}
                    parts = key.split(":")
                    if len(parts) >= 2 and parts[1] in wanted:
                        c = parts[1]
                        meta_by_code.setdefault(c, {})
                        meta_by_code[c]["_prog"] = meta_by_code[c].get("_prog", 0) + 1

        for ts, code in top:
            meta = meta_by_code.get(code) or {}
            delivered = int(sent_by_code.get(code, 0))
            pending = pending_by_code.get(code, "")
            got = int(meta.get("_prog") or 0)
            total = int(total_by_code.get(code) or 0)
            if code in imdb_codes:
                state = "ok"
                state_text = (
                    f"完成 · 苹果{int(meta.get('apple') or 0):,}"
                    f" / 安卓{int(meta.get('android') or 0):,}"
                )
                when = time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "—"
                items.append(
                    {
                        "time": when,
                        "code": code,
                        "service": "苹果iM撞库",
                        "lines": int(meta.get("lines") or 0),
                        "cost": round(float(meta.get("cost") or 0), 4),
                        "state": state,
                        "state_text": state_text,
                        "got": 0,
                        "total": 0,
                    }
                )
                continue
            if not delivered:
                state, state_text = "wait", "处理中"
            elif pending:
                if total and got:
                    state, state_text = "wait", f"进行中 {got}/{total} 份"
                else:
                    state, state_text = "wait", f"已回 {delivered} 份"
            else:
                state, state_text = "ok", f"已送达 {delivered} 份"
            when = time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "—"
            items.append(
                {
                    "time": when,
                    "code": code,
                    "service": str(meta.get("service") or "洗数据"),
                    "lines": int(meta.get("lines") or 0),
                    "cost": round(float(meta.get("cost") or 0), 4),
                    "state": state,
                    "state_text": state_text,
                    "got": got,
                    "total": total,
                }
            )
    return items


async def portal_tasks(request: web.Request):
    """这个用户最近的洗数据任务 + 状态（前端每 5 秒轮询，做实时更新的效果）。"""
    uid = _portal_require(request)
    now = time.time()
    hit = _PORTAL_TASK_CACHE.get(uid)
    if hit and now - hit[0] < PORTAL_TASK_CACHE_TTL:
        items = hit[1]
    else:
        try:
            items = await asyncio.to_thread(_portal_tasks_for, uid)
        except Exception as e:
            print(f"[portal] 读取任务失败：{e}")
            items = []
        _PORTAL_TASK_CACHE[uid] = (now, items)
        if len(_PORTAL_TASK_CACHE) > 5000:
            for k, v in list(_PORTAL_TASK_CACHE.items()):
                if now - v[0] > 60:
                    _PORTAL_TASK_CACHE.pop(k, None)
    return web.json_response({"ok": True, "items": items, "ts": int(now)})


def _portal_store_file(uid: int, path: str, name: str) -> str:
    """登记一个可下载的结果文件，返回 token。"""
    import secrets as _secrets

    token = _secrets.token_urlsafe(16)
    _PORTAL_FILES[token] = (int(uid), str(path), str(name), time.time() + 3600)
    # 顺手清过期
    for key, ( _u, _p, _n, exp) in list(_PORTAL_FILES.items()):
        if exp < time.time():
            _PORTAL_FILES.pop(key, None)
    return token


async def portal_download(request: web.Request):
    uid = _portal_require(request)
    token = request.match_info.get("token", "")
    info = _PORTAL_FILES.get(token)
    if not info:
        raise web.HTTPNotFound(text="链接已过期，请重新处理")
    owner, path, name, exp = info
    if int(owner) != int(uid):
        raise web.HTTPForbidden(text="不是你的文件")
    if exp < time.time() or not os.path.exists(path):
        _PORTAL_FILES.pop(token, None)
        raise web.HTTPNotFound(text="链接已过期，请重新处理")
    resp = web.FileResponse(path)
    resp.headers["Content-Disposition"] = f'attachment; filename="{name}"'
    return resp


def _clean_upload_name(name: str) -> str:
    """上传文件名归一：去掉旧任务码前缀和 `-苹果-967` / `_安卓_5` 这类计数尾巴。

    用户常常把上次洗好的结果再传回来，名字里已经带 `abc1234_原名-苹果-967.txt`，
    如果直接再拼一次任务码，群里回来的名字就会变成
    `新码_旧码_原名-苹果-967-苹果-962.txt`，客户看着一脸问号。
    """
    from services import im_prewash

    stem = im_prewash.clean_stem(name or "") or (os.path.splitext(name or "result")[0])
    return f"{stem}.txt"


async def portal_status(request: web.Request):
    """控制台用的状态：群洗小号连没连上（决定「苹果 iMessage」能不能用）。"""
    _portal_require(request)
    from utils import telethon_client as _tc

    ready = bool(_tc.userbot and _tc.userbot.is_connected())
    if not ready:
        # 顺手拉一次，很多时候只是还没启动/断线了
        try:
            await _tc.start_userbot(_bot)
            ready = bool(_tc.userbot and _tc.userbot.is_connected())
        except Exception as e:
            print(f"[portal] 尝试拉起小号失败：{e}")
    return web.json_response(
        {
            "ok": True,
            "group_ready": ready,
            "hint": ""
            if ready
            else "洗数据小号未连接：苹果 iMessage 暂时不能用，可先用「苹果iM撞库」；"
            "在机器人里发 /小号 能看到连接状态",
        }
    )


async def portal_wash(request: web.Request):
    """网页版洗数据：撞库本地出结果，苹果 iMessage 走群洗（结果发 Telegram）。"""
    import tempfile

    uid = _portal_require(request)

    if not _bot:
        return web.json_response({"ok": False, "error": "机器人还没启动好，稍后再试"}, status=503)

    # 机器人 / 网页共用的「正在提交」锁：防止网页连点，或者网页+机器人同时提交
    from utils import submit_guard as _guard

    left = _guard.try_begin(int(uid))
    if left > 0:
        return web.json_response(
            {"ok": False, "error": f"上一次提交还在处理中，大约还要 {int(left)} 秒"}, status=409
        )
    try:
        return await _portal_wash_locked(request, uid)
    finally:
        _guard.end(int(uid))


async def _portal_wash_locked(request: web.Request, uid: int):
    """真正干活的实现（已经拿到提交锁）。"""
    import tempfile
    try:
        reader = await request.multipart()
    except Exception:
        raise web.HTTPBadRequest(text="请用表单上传文件")

    workdir = Path(tempfile.mkdtemp(prefix="webwash_"))
    uploads: list[tuple[str, Path]] = []   # [(原始文件名, 落盘路径)]
    service = "IMDB"
    total_size = 0
    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name == "file":
            filename = os.path.basename(part.filename or "upload.txt") or "upload.txt"
            if not filename.lower().endswith(".txt"):
                return web.json_response(
                    {"ok": False, "error": "只支持 .txt 文件（单行一个号码）"}, status=400
                )
            idx = len(uploads) + 1
            saved = workdir / f"in{idx}.txt"
            size = 0
            with open(saved, "wb") as fh:
                while True:
                    chunk = await part.read_chunk(64 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    total_size += len(chunk)
                    if size > PORTAL_MAX_UPLOAD:
                        return web.json_response(
                            {
                                "ok": False,
                                "error": f"单个文件不能超过 19MB：{filename}",
                            },
                            status=400,
                        )
                    if total_size > PORTAL_MAX_UPLOAD * 5:
                        return web.json_response(
                            {"ok": False, "error": "一次最多传 5 个文件 / 共 95MB"},
                            status=400,
                        )
                    fh.write(chunk)
            uploads.append((filename, saved))
        elif part.name == "service":
            service = (await part.text()).strip() or "IMDB"

    if not uploads:
        return web.json_response({"ok": False, "error": "没收到文件"}, status=400)
    if len(uploads) > 5:
        return web.json_response(
            {"ok": False, "error": "一次最多传 5 个文件"}, status=400
        )

    from services.file_ops import decode_bytes, read_file
    from utils.phone_db import extract_phones

    def _parse() -> list[dict]:
        out = []
        for name, path in uploads:
            text = decode_bytes(read_file(str(path)))
            out.append(
                {
                    "name": name,
                    # 名字洗干净：别人把上次的结果再传回来时，别把旧任务码、
                    # `-苹果-967` 这种计数再叠一层（否则群里回来的名字会很脏）
                    "clean": _clean_upload_name(name),
                    "phones": extract_phones(text),
                    "lines": len(text.splitlines()),
                }
            )
        return out

    parsed = await asyncio.to_thread(_parse)

    for item in parsed:
        if not item["phones"]:
            return web.json_response(
                {"ok": False, "error": f"《{item['name']}》里没有识别到手机号"}, status=400
            )
        if item["lines"] != len(item["phones"]):
            return web.json_response(
                {
                    "ok": False,
                    "error": f"《{item['name']}》里不只有号码（共 {item['lines']:,} 行，"
                    f"识别 {len(item['phones']):,} 个），请先用「提取手机号」处理一下",
                },
                status=400,
            )

    phones = [p for item in parsed for p in item["phones"]]
    total_lines = len(phones)

    # ---- 撞库：完全在网页侧出结果 ----
    if service.upper() == "IMDB":
        from database import PhoneProfile, SessionLocal, lookup_phone_profiles

        def _collide() -> dict:
            with SessionLocal() as session:
                kinds = lookup_phone_profiles(session, phones)
                per_wan = float(database.get_wash_svc_prices(session).get("IMDB", 20.0) or 0)
            return {"kinds": kinds, "per_wan": per_wan}

        stat = await asyncio.to_thread(_collide)
        kinds = stat["kinds"]
        per_wan = stat["per_wan"]
        submitted = len(phones)
        cost = round(per_wan * submitted / 10000.0, 4)

        with database.SessionLocal() as session:
            balance = database.get_wash_balance(session, uid)
        if cost > 0 and balance < cost:
            return web.json_response(
                {"ok": False, "error": f"余额不足：需要 ¥{cost:.4f}，当前 ¥{balance:.4f}"},
                status=400,
            )
        if cost > 0:
            with database.SessionLocal() as session:
                if not database.deduct_wash_balance(session, uid, cost):
                    return web.json_response(
                        {"ok": False, "error": "扣费失败，余额不足"}, status=400
                    )
                session.add(
                    database.WashOrder(
                        user_id=uid,
                        filename=f"网页撞库 {filename} {submitted}个号码",
                        row_count=submitted,
                        cost=cost,
                        type="deduct",
                    )
                )
                session.commit()

        out: list[dict] = []
        apple_cnt = android_cnt = 0
        for item in parsed:
            stem = os.path.splitext(item.get("clean") or item["name"])[0] or "result"
            apple = [p for p in item["phones"] if p in kinds]
            android = [p for p in item["phones"] if p not in kinds]
            apple_cnt += len(apple)
            android_cnt += len(android)
            for label, rows in (("苹果", apple), ("安卓", android)):
                if not rows:
                    continue
                name = f"{stem}_{label}_{len(rows)}.txt"
                path = workdir / f"{len(out)}_{name}"
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("\n".join(rows))
                token = _portal_store_file(uid, str(path), name)
                out.append(
                    {
                        "name": name,
                        "count": len(rows),
                        "url": f"/api/portal/download/{token}",
                    }
                )
        # 记一条撞库任务，控制台「最近的任务」才看得到
        try:
            with database.SessionLocal() as session:
                database.log_imdb_task(
                    session,
                    uid,
                    lines=submitted,
                    cost=cost,
                    apple=apple_cnt,
                    android=android_cnt,
                    files=[x["name"] for x in out],
                )
        except Exception as e:
            print(f"[portal] 记录撞库任务失败：{e}")
        _PORTAL_TASK_CACHE.pop(int(uid), None)

        return web.json_response(
            {
                "ok": True,
                "mode": "collision",
                "cost": cost,
                "apple": apple_cnt,
                "android": android_cnt,
                "files": out,
            }
        )

    # ---- 苹果 iMessage：走群里洗，结果发 Telegram ----
    from utils import telethon_client as _tc

    if not (_tc.userbot and _tc.userbot.is_connected()):
        # 断线时先尝试拉一次，很多情况能自愈
        try:
            await _tc.start_userbot(_bot)
        except Exception as e:
            print(f"[portal] 拉起小号失败：{e}")
    if not (_tc.userbot and _tc.userbot.is_connected()):
        return web.json_response(
            {
                "ok": False,
                "error": "洗数据小号未连接，暂时不能在网页提交群洗（可先用「苹果iM撞库」）。"
                "在机器人里发 /小号 可以看连接状态并重连。",
            },
            status=503,
        )

    with database.SessionLocal() as session:
        alt_user_id = (database.get_config(session, "alt_user_id", "") or "").strip()
    if not alt_user_id:
        return web.json_response(
            {"ok": False, "error": "后台还没配置洗数据小号"}, status=503
        )

    import secrets as _secrets
    import string as _string

    code = "".join(_secrets.choice(_string.ascii_letters + _string.digits) for _ in range(7))
    with database.SessionLocal() as session:
        balance = database.get_wash_balance(session, uid)
        cost = database.calc_wash_cost(session, total_lines)
        if cost > 0 and balance < cost:
            return web.json_response(
                {"ok": False, "error": f"余额不足：需要 ¥{cost:.4f}，当前 ¥{balance:.4f}"},
                status=400,
            )
        if cost > 0 and not database.deduct_wash_balance(session, uid, cost):
            return web.json_response({"ok": False, "error": "扣费失败"}, status=400)

    sent_any = 0
    send_error = ""
    try:
        from aiogram.types import FSInputFile as _FSInputFile

        for i, (name, path) in enumerate(uploads):
            clean = (parsed[i].get("clean") if i < len(parsed) else "") or name
            await _bot.send_document(
                chat_id=int(alt_user_id),
                document=_FSInputFile(str(path), filename=f"{code}_{clean}"),
                caption="im",
            )
            sent_any += 1
    except Exception as e:
        send_error = str(e)[:80]

    if sent_any == 0:
        # 一个都没发出去：全退
        with database.SessionLocal() as session:
            if cost > 0:
                database.add_wash_balance(session, uid, cost)
        return web.json_response(
            {"ok": False, "error": f"转给小号失败：{send_error}（费用已退回）"}, status=502
        )

    # 部分/全部发出：只对没发出去的那部分退款，发出去的正常等回传
    sent_lines = sum(len(item["phones"]) for item in parsed[:sent_any])
    unsent_lines = total_lines - sent_lines
    refund = round(cost * unsent_lines / total_lines, 4) if total_lines else 0.0
    if refund > 0:
        with database.SessionLocal() as session:
            database.add_wash_balance(session, uid, refund)
            session.add(
                database.WashOrder(
                    user_id=uid,
                    filename="网页提交部分失败退款",
                    row_count=0,
                    cost=refund,
                    type="refund",
                )
            )
            session.commit()
    if sent_any < len(uploads):
        with database.SessionLocal() as session:
            database.set_config(session, f"wash_code:{code}", f"{uid}:{int(time.time())}")
            database.set_config(
                session, f"wash_pending:{code}", f"{uid}:{sent_lines}:{cost - refund}:0:{{}}"
            )
            _json_dump = __import__("json").dumps
            database.set_config(
                session,
                f"wash_meta:{code}",
                _json_dump(
                    {
                        "files": sent_any,
                        "lines": sent_lines,
                        "phones": sent_lines,
                        "cost": round(cost - refund, 4),
                        "service": "苹果 iMessage",
                        "ts": time.time(),
                    },
                    ensure_ascii=False,
                ),
            )
        return web.json_response(
            {
                "ok": True,
                "mode": "group",
                "code": code,
                "cost": round(cost - refund, 4),
                "warning": f"{len(uploads) - sent_any} 个文件转小号失败，已退回 ¥{refund:.4f}",
            }
        )

    import json as _json

    with database.SessionLocal() as session:
        database.set_config(session, f"wash_code:{code}", f"{uid}:{int(time.time())}")
        database.set_config(session, f"wash_pending:{code}", f"{uid}:{total_lines}:{cost}:0:{{}}")
        database.set_config(
            session,
            f"wash_meta:{code}",
            _json.dumps(
                {
                    "files": len(uploads),
                    "lines": total_lines,
                    "phones": len(phones),
                    "cost": cost,
                    "service": "苹果 iMessage",
                    "ts": time.time(),
                },
                ensure_ascii=False,
            ),
        )
    return web.json_response({"ok": True, "mode": "group", "code": code, "cost": cost})


# ---------------- 页面 ----------------

_FALLBACK_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>错落雨分包机器人 · CUOLUOYU</title>
<style>
body{margin:0;background:#05060f;color:#eef0fa;font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
display:grid;place-items:center;min-height:100vh;text-align:center;padding:24px}
h1{font-size:30px;margin-bottom:12px}
p{color:#9aa1bd;margin-bottom:26px;line-height:1.8}
a{display:inline-block;padding:12px 26px;border-radius:12px;
background:linear-gradient(120deg,#8b5cf6,#22d3ee);color:#fff;text-decoration:none;font-weight:700}
.note{margin-top:28px;font-size:12px;color:#555}
</style></head>
<body><div>
<h1>错落雨分包机器人</h1>
<p>号码数据处理 · 抽奖系统 · 会员服务</p>
<a href="https://t.me/sechou_bot">✈️ 打开机器人</a>
<p class="note">网站页面文件还未上传（缺少 website/index.html），当前为备用页</p>
</div></body></html>"""


async def index(request: web.Request):
    """首页：已登录进控制台，没登录看登录页（介绍页挪到 /about）。"""
    if _portal_user(request):
        raise web.HTTPFound("/portal")
    page = ROOT / "website" / "login.html"
    if page.exists():
        resp = web.FileResponse(page)
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        return resp
    return web.Response(text=_FALLBACK_HTML, content_type="text/html")


async def about_page(request: web.Request):
    """产品介绍页（原来的首页）。"""
    page = ROOT / "website" / "index.html"
    if page.exists():
        resp = web.FileResponse(page)
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        return resp
    return web.Response(text=_FALLBACK_HTML, content_type="text/html")


async def portal_page(request: web.Request):
    """控制台页面：没登录直接踢回登录页。"""
    if not _portal_user(request):
        raise web.HTTPFound("/")
    page = ROOT / "website" / "portal.html"
    if page.exists():
        resp = web.FileResponse(page)
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        return resp
    return web.Response(text="控制台页面文件缺失（website/portal.html）", status=500)


async def site_asset(request: web.Request):
    """介绍页用的小文件：favicon.svg / og.jpg（链接预览图）。

    只认这两个名字，不做目录遍历——避免 /favicon.svg/../../etc/passwd 这类花活。
    """
    name = request.path.rsplit("/", 1)[-1]
    if name not in SITE_ASSETS:
        raise web.HTTPNotFound()
    path = ROOT / "website" / name
    if not path.exists():
        raise web.HTTPNotFound()
    resp = web.FileResponse(path)
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


async def admin_page(request: web.Request):
    page = ROOT / "webadmin" / "static" / "admin.html"
    if page.exists():
        resp = web.FileResponse(page)
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        return resp
    print("⚠️ 缺少 webadmin/static/admin.html（代码没传全），后台页面不可用")
    return web.Response(
        text="<h2 style='font-family:sans-serif'>⚠️ 缺少 webadmin/static/admin.html</h2>"
        "<p style='font-family:sans-serif'>请完整上传代码后再打开后台。</p>",
        content_type="text/html",
    )


async def health(request: web.Request):
    return web.Response(text="ok")


async def version_api(request: web.Request):
    """公开版本号：后台页面显示，方便确认线上到底部署到哪一版。"""
    from config import settings as _settings

    return web.json_response({"ok": True, "version": _settings.VERSION})


# ---------------- 认证 ----------------

async def login(request: web.Request):
    try:
        data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="请求格式错误")

    # 按 IP 锁定 + 全局兜底：单个 IP 窗口内失败过多就锁该 IP；
    # 全局失败次数过高（分布式爆破）才整体锁定，避免一人捣乱锁死管理员
    now = time.time()
    ip = _client_ip(request)
    ip_fails = [t for t in _ip_failures.get(ip, []) if now - t < LOGIN_FAIL_WINDOW]
    if len(ip_fails) >= LOGIN_FAIL_MAX:
        raise web.HTTPTooManyRequests(text="尝试次数过多，请 15 分钟后再试")
    _global_failures[:] = [t for t in _global_failures if now - t < LOGIN_FAIL_WINDOW]
    if len(_global_failures) >= LOGIN_GLOBAL_FAIL_MAX:
        raise web.HTTPTooManyRequests(text="尝试次数过多，请 15 分钟后再试")

    # IP 白名单（配置了才生效）
    if ADMIN_IP_WHITELIST and ip not in ADMIN_IP_WHITELIST:
        raise web.HTTPForbidden(text="当前网络不在允许登录的白名单内")

    # 用户名 + 密码双验证（用户名未配置时默认 admin）
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))
    ok_user = bool(ADMIN_USERNAME) and hmac.compare_digest(
        username.encode("utf-8"), ADMIN_USERNAME.encode("utf-8")
    )
    ok_pass = bool(ADMIN_PASSWORD) and hmac.compare_digest(password, ADMIN_PASSWORD)
    if not (ok_user and ok_pass):
        ip_fails.append(now)
        _ip_failures[ip] = ip_fails
        _global_failures.append(now)
        if len(_ip_failures) > 5000:  # 控制字典规模
            for k in [k for k, v in _ip_failures.items() if not v or now - v[-1] > LOGIN_FAIL_WINDOW]:
                _ip_failures.pop(k, None)
        await asyncio.sleep(0.5)  # 失败延时，拖慢爆破速度
        raise web.HTTPUnauthorized(text="用户名或密码错误")
    with database.SessionLocal() as session:
        database.log_audit(session, username, "login", f"后台登录成功（IP: {ip}）")
    resp = web.json_response({"ok": True})
    # 只有 https 访问才打 secure：线上（Railway/反代）用 X-Forwarded-Proto 判断，
    # 本地 http 调试不加，否则浏览器根本不会保存登录 cookie
    proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    is_https = request.scheme == "https" or proto == "https"
    resp.set_cookie(
        COOKIE_NAME, _make_token(username), max_age=COOKIE_TTL,
        httponly=True, samesite="lax", secure=is_https,
    )
    return resp


async def logout(request: web.Request):
    resp = web.json_response({"ok": True})
    resp.del_cookie(COOKIE_NAME)
    return resp


# ---------------- 配置 API ----------------

async def get_config_api(request: web.Request):
    _auth(request)
    with database.SessionLocal() as session:
        return web.json_response(config_api.get_all_config(session))


async def save_config_api(request: web.Request):
    admin = _auth(request)
    key = request.match_info["key"]
    try:
        data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="请求格式错误")
    value = str(data.get("value", ""))
    with database.SessionLocal() as session:
        try:
            config_api.save_config(session, key, value)
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e))
        # 密钥类配置不落明文到审计表
        shown = "******" if key in ("okpay_token",) else value[:120]
        database.log_audit(session, admin, "config_save", f"{key} = {shown}")
    return web.json_response({"ok": True})


async def reset_config_api(request: web.Request):
    admin = _auth(request)
    key = request.match_info["key"]
    with database.SessionLocal() as session:
        try:
            config_api.reset_config(session, key)
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e))
        database.log_audit(session, admin, "config_reset", f"{key}")
    return web.json_response({"ok": True})


async def stats_api(request: web.Request):
    _auth(request)
    with database.SessionLocal() as session:
        return web.json_response(config_api.get_stats(session))


async def public_feed(request: web.Request):
    """公开中奖播报（无需登录）：最近 10 条真实中奖记录，用户名打码。"""

    def build():
        with database.SessionLocal() as session:
            records = database.get_lottery_records(session, 50)
        items = []
        for r in records:
            if r.prize_type == "none" or not r.prize_label or r.prize_label == "谢谢参与":
                continue
            name = (r.username or "").strip()
            if name:
                masked = (name[:3] + "**") if len(name) > 3 else (name[:1] + "**")
            else:
                masked = "匿名用户"
            items.append(
                {
                    "user": masked,
                    "prize": r.prize_label,
                    "time": database.beijing_str(r.created_at),
                }
            )
            if len(items) >= 10:
                break
        return {"ok": True, "items": items}

    return web.json_response(_cached("feed", build))


async def public_plans(request: web.Request):
    """公开套餐列表（无需登录）：与机器人后台配置同步。"""

    def build():
        with database.SessionLocal() as session:
            plans = database.get_plans(session)
        return {"ok": True, "items": [{"days": int(p["days"]), "price": p["price"]} for p in plans]}

    return web.json_response(_cached("plans", build))


# ---------------- 成员管理 ----------------

async def members_api(request: web.Request):
    """成员列表：搜索 ID / 用户名 / 昵称。"""
    _auth(request)
    q = request.query.get("q", "")
    with database.SessionLocal() as session:
        return web.json_response({"ok": True, "items": config_api.search_members(session, q)})


async def members_adjust_api(request: web.Request):
    """调整成员天数/余额（正数增加、负数扣减），并给用户发到账通知（仅增加时）。"""
    admin = _auth(request)
    try:
        data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="请求格式错误")
    try:
        user_id = int(data.get("user_id", 0) or 0)
        days_delta = int(data.get("days_delta", 0) or 0)
        balance_delta = float(data.get("balance_delta", 0) or 0)
        cash_delta = float(data.get("cash_delta", 0) or 0)
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="数值格式错误")
    # 拒绝 NaN / Infinity：JSON 解析会接受这些值，写库会永久损坏余额
    if (
        not math.isfinite(balance_delta)
        or not math.isfinite(float(days_delta))
        or not math.isfinite(cash_delta)
    ):
        raise web.HTTPBadRequest(text="数值格式错误")
    if abs(days_delta) > 365000 or abs(balance_delta) > 1e9 or abs(cash_delta) > 1e9:
        raise web.HTTPBadRequest(text="调整数值超出允许范围")
    note = data.get("note", None)
    if note is not None:
        note = str(note)[:255]
    if not user_id:
        raise web.HTTPBadRequest(text="缺少用户")
    if not days_delta and not balance_delta and not cash_delta and note is None:
        raise web.HTTPBadRequest(text="调整值不能为空")
    with database.SessionLocal() as session:
        try:
            result = config_api.adjust_member(
                session, user_id, days_delta, balance_delta, cash_delta, note=note
            )
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e))
        detail = "、".join(result.get("changed") or [])
        database.log_audit(session, admin, "member_adjust", f"用户 {user_id}：{detail}")
    # 通知用户：加钱/加天数叫「到账通知」，扣钱/扣天数叫「账户调整通知」；
    # 带了备注就把备注一起发过去（老板要求：扣费 10 元的通知里要看到备注）。
    if _bot and (days_delta or balance_delta or cash_delta):
        parts = []
        if days_delta > 0:
            parts.append(f"· 会员 +<b>{days_delta}</b> 天")
        elif days_delta < 0:
            parts.append(f"· 会员 −<b>{-days_delta}</b> 天")
        if balance_delta > 0:
            parts.append(f"· 洗数据余额 +<b>¥{balance_delta:.4f}</b>")
        elif balance_delta < 0:
            parts.append(f"· 洗数据余额 −<b>¥{-balance_delta:.4f}</b>")
        if cash_delta > 0:
            parts.append(f"· 用户余额 +<b>¥{cash_delta:.4f}</b>")
        elif cash_delta < 0:
            parts.append(f"· 用户余额 −<b>¥{-cash_delta:.4f}</b>")

        if parts:
            plus_only = all(
                d > 0 for d in (days_delta, balance_delta, cash_delta) if d
            )
            title = "🎉 <b>到账通知</b>" if plus_only else "🔔 <b>账户调整通知</b>"
            head = "管理员为你添加了：" if plus_only else "管理员调整了你的账户："
            lines = [title, "", head, *parts]

            note_text = (result.get("note") or "").strip()
            if note_text:
                lines += ["", f"📝 备注：{note_text}"]

            tail = []
            if balance_delta:
                tail.append(f"洗数据余额：¥{float(result.get('wash_balance') or 0):.4f}")
            if cash_delta:
                tail.append(f"用户余额：¥{float(result.get('cash_balance') or 0):.4f}")
            if tail:
                lines += ["", *tail]

            try:
                await _bot.send_message(
                    user_id, "\n".join(lines), parse_mode="HTML"
                )
            except Exception:
                pass
    return web.json_response({"ok": True, "result": result})


async def public_site(request: web.Request):
    """公开网站配置（无需登录）：落地页读取，用于动态渲染标题/联系方式/主色等。"""

    def build():
        with database.SessionLocal() as session:
            return {"ok": True, "site": config_api.get_site_config(session)}

    return web.json_response(_cached("site", build))


async def site_api(request: web.Request):
    """后台读取网站配置。"""
    _auth(request)
    with database.SessionLocal() as session:
        return web.json_response({"ok": True, "site": config_api.get_site_config(session)})


async def site_save_api(request: web.Request):
    """后台保存网站配置。"""
    admin = _auth(request)
    try:
        data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="请求格式错误")
    with database.SessionLocal() as session:
        try:
            cfg = config_api.set_site_config(session, data)
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e))
        database.log_audit(session, admin, "site_save", "、".join(sorted((data or {}).keys())) or "（空）")
    _public_cache.pop("site", None)  # 立即让公开接口生效
    return web.json_response({"ok": True, "site": cfg})


# ---------------- 机器人资料（改名字 / 简介） ----------------

def _bot_token() -> str:
    return str(getattr(settings, "BOT_TOKEN", "") or "").strip()


async def bot_profile_api(request: web.Request):
    """读取机器人当前显示名称、简介与简短说明（调用 Telegram Bot API）。"""
    _auth(request)
    token = _bot_token()
    if not token:
        raise web.HTTPBadRequest(text="未配置 BOT_TOKEN")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"https://api.telegram.org/bot{token}/getMe",
                timeout=aiohttp.ClientTimeout(total=15),
            ) as r:
                me = await r.json()
            async with session.get(
                f"https://api.telegram.org/bot{token}/getMyDescription",
                timeout=aiohttp.ClientTimeout(total=15),
            ) as r:
                desc = await r.json()
            async with session.get(
                f"https://api.telegram.org/bot{token}/getMyShortDescription",
                timeout=aiohttp.ClientTimeout(total=15),
            ) as r:
                short = await r.json()
    except Exception as e:
        raise web.HTTPBadRequest(text=f"读取失败：{str(e)[:100]}")
    name = (me.get("result") or {}).get("first_name", "") or ""
    description = (desc.get("result") or {}).get("description", "") or ""
    short_description = (short.get("result") or {}).get("short_description", "") or ""
    return web.json_response(
        {
            "ok": True,
            "name": name,
            "description": description,
            "short_description": short_description,
        }
    )


async def bot_profile_save_api(request: web.Request):
    """修改机器人显示名称与简介（调用 Telegram Bot API，立即生效）。"""
    admin = _auth(request)
    try:
        data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="请求格式错误")
    token = _bot_token()
    if not token:
        raise web.HTTPBadRequest(text="未配置 BOT_TOKEN")

    updated: list[str] = []
    try:
        async with aiohttp.ClientSession() as session:
            if "name" in data:
                name = str(data.get("name", "")).strip()
                if not (1 <= len(name) <= 64):
                    raise web.HTTPBadRequest(text="名字需 1~64 个字符")
                async with session.get(
                    f"https://api.telegram.org/bot{token}/setMyName",
                    params={"name": name},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as r:
                    j = await r.json()
                if not j.get("ok"):
                    raise web.HTTPBadRequest(text=f"改名失败：{j.get('description', '')}")
                updated.append("名字")
            if "description" in data:
                desc = str(data.get("description", "")).strip()
                if len(desc) > 512:
                    raise web.HTTPBadRequest(text="简介不能超过 512 个字符")
                async with session.get(
                    f"https://api.telegram.org/bot{token}/setMyDescription",
                    params={"description": desc},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as r:
                    j = await r.json()
                if not j.get("ok"):
                    raise web.HTTPBadRequest(text=f"改简介失败：{j.get('description', '')}")
                updated.append("简介")
            if "short_description" in data:
                sd = str(data.get("short_description", "")).strip()
                if len(sd) > 120:
                    raise web.HTTPBadRequest(text="简短说明不能超过 120 个字符")
                async with session.get(
                    f"https://api.telegram.org/bot{token}/setMyShortDescription",
                    params={"short_description": sd},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as r:
                    j = await r.json()
                if not j.get("ok"):
                    raise web.HTTPBadRequest(text=f"改简短说明失败：{j.get('description', '')}")
                updated.append("简短说明")
    except web.HTTPException:
        raise
    except Exception as e:
        raise web.HTTPBadRequest(text=f"操作失败：{str(e)[:100]}")
    with database.SessionLocal() as session:
        database.log_audit(session, admin, "bot_profile", "、".join(updated) or "（无变化）")
    return web.json_response({"ok": True, "updated": updated})


# ---------------- 操作审计 ----------------

async def audit_api(request: web.Request):
    """后台操作记录（谁在什么时候改了什么）。"""
    _auth(request)
    with database.SessionLocal() as session:
        logs = database.get_audit_logs(session, 100)
    items = [
        {
            "time": database.beijing_str(l.created_at),
            "admin": l.admin,
            "action": l.action,
            "detail": l.detail,
        }
        for l in logs
    ]
    return web.json_response({"ok": True, "items": items})


# ---------------- OKPay 配置自检 ----------------

async def okpay_test_api(request: web.Request):
    """用 /balance 试调一次，把 OKPay 的真实原因带回来给后台看。"""
    _auth(request)
    from utils import okaypay_client as okpay

    ok, msg = await asyncio.to_thread(okpay.test_connection)
    return web.json_response({"ok": ok, "msg": msg})


# ---------------- OKPay 收款回调 ----------------

async def okpay_callback(request: web.Request):
    """OKPay 充值成功回调：验签 → 幂等入账 → 返回 200。

    OKPay 要求：处理成功返回 HTTP 200，否则会重试（最多约 5 次）。
    """
    from utils import okaypay_client as okpay
    from utils.pay_credit import credit_order

    shop_id, token, _cb = okpay.get_config_values()
    if not (shop_id and token):
        return web.json_response({"ok": False, "error": "okpay not configured"}, status=503)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad json"}, status=400)
    if not okpay.verify(body, token):
        return web.json_response({"ok": False, "error": "bad sign"}, status=400)

    data = body.get("data") or {}
    if str(data.get("type")) != "deposit" or str(data.get("status")) != "1":
        return web.json_response({"ok": True, "ignored": True})

    order_id = str(data.get("unique_id") or "").strip()
    if not order_id:
        return web.json_response({"ok": True, "ignored": True})
    try:
        amount = float(data.get("amount") or 0)
    except Exception:
        amount = 0.0

    from sqlalchemy import select

    from database import PaymentOrder, SessionLocal, get_usdt_rate_async

    notify_text = None
    user_id = None
    with SessionLocal() as session:
        order = session.scalar(
            select(PaymentOrder)
            .where(PaymentOrder.order_id == order_id)
            .with_for_update()
        )
        if order is None:
            # 不是本系统的订单：返回 200，避免平台反复重试
            return web.json_response({"ok": True, "unknown_order": order_id})
        rate = await get_usdt_rate_async(session)
        notify_text = credit_order(
            session, order, amount or float(order.amount or 0), rate,
            str(data.get("order_id") or ""),
        )
        if notify_text is None:
            return web.json_response({"ok": True, "already": True})
        user_id = order.user_id
        session.commit()

    if _bot and notify_text and user_id:
        try:
            await _bot.send_message(user_id, notify_text, parse_mode="HTML")
        except Exception:
            pass
    return web.json_response({"ok": True})


# ---------------- 管理员管理（网页后台） ----------------
# 网页后台只有站长一个登录账号，等同于总管理员权限

async def admins_api(request: web.Request):
    """管理员名单：总管理员 / 环境变量管理员 / 数据库动态管理员。"""
    _auth(request)
    from utils.roles import super_admin_ids
    with database.SessionLocal() as session:
        db_admins = database.get_admin_ids(session)
    sups = super_admin_ids()
    return web.json_response(
        {
            "ok": True,
            "super_admins": sups,
            "env_admins": sorted(set(settings.ADMIN_IDS) - set(sups)),
            "db_admins": db_admins,
            "super_configured": bool(settings.SUPER_ADMIN_IDS),
        }
    )


async def admins_add_api(request: web.Request):
    """添加管理员（写入数据库动态管理员）。"""
    user = _auth(request)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "参数错误", "detail": "参数错误"}, status=400)
    raw = str(body.get("user_id") or "").strip().lstrip("@")
    if not raw.isdigit() or int(raw) <= 0:
        return web.json_response(
            {"ok": False, "error": "请输入纯数字的 Telegram ID", "detail": "请输入纯数字的 Telegram ID"}, status=400
        )
    tg_id = int(raw)
    with database.SessionLocal() as session:
        added = database.add_admin_id(session, tg_id)
        database.log_audit(session, user, "admin_add", f"添加管理员 {tg_id}")
    return web.json_response({"ok": True, "added": added, "user_id": tg_id})


async def admins_remove_api(request: web.Request):
    """删除管理员（只能删数据库动态添加的，环境变量里的删不掉）。"""
    user = _auth(request)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "参数错误", "detail": "参数错误"}, status=400)
    raw = str(body.get("user_id") or "").strip()
    if not raw.isdigit():
        return web.json_response(
            {"ok": False, "error": "请输入纯数字的 Telegram ID", "detail": "请输入纯数字的 Telegram ID"}, status=400
        )
    tg_id = int(raw)
    from utils.roles import super_admin_ids

    if tg_id in super_admin_ids():
        return web.json_response(
            {"ok": False, "error": "总管理员不能在这里删除，请改环境变量 SUPER_ADMIN_IDS", "detail": "总管理员不能在这里删除，请改环境变量 SUPER_ADMIN_IDS"},
            status=400,
        )
    with database.SessionLocal() as session:
        removed = database.remove_admin_id(session, tg_id)
        database.log_audit(session, user, "admin_remove", f"删除管理员 {tg_id}")
    return web.json_response({"ok": True, "removed": removed, "user_id": tg_id})


# ---------------- 洗数据账单 ----------------

async def wash_orders_api(request: web.Request):
    """洗数据流水：充值/扣费/退款/抽奖 + 汇总，可按类型与用户筛选。"""
    _auth(request)
    type_filter = (request.query.get("type") or "").strip()
    q = (request.query.get("q") or "").strip()[:64]
    try:
        limit = int(request.query.get("limit") or 100)
    except Exception:
        limit = 100
    limit = max(1, min(limit, 500))
    with database.SessionLocal() as session:
        data = config_api.get_wash_orders(session, limit, type_filter, q)
    return web.json_response({"ok": True, **data})


def build_app(bot=None) -> web.Application:
    global _bot
    if bot is not None:
        _bot = bot
    app = web.Application(client_max_size=256 * 1024, middlewares=[guard_middleware])
    app.router.add_get("/", index)
    app.router.add_get("/about", about_page)
    app.router.add_get("/portal", portal_page)
    app.router.add_post("/api/portal/login", portal_login)
    app.router.add_post("/api/portal/logout", portal_logout)
    app.router.add_get("/api/portal/me", portal_me)
    app.router.add_get("/api/portal/status", portal_status)
    app.router.add_get("/api/portal/tasks", portal_tasks)
    app.router.add_post("/api/portal/wash", portal_wash)
    app.router.add_get("/api/portal/download/{token}", portal_download)
    app.router.add_get("/admin", admin_page)
    app.router.add_get("/favicon.svg", site_asset)
    app.router.add_get("/og.jpg", site_asset)
    app.router.add_get("/health", health)
    app.router.add_get("/api/version", version_api)
    app.router.add_get("/api/public/feed", public_feed)
    app.router.add_get("/api/public/plans", public_plans)
    app.router.add_get("/api/public/site", public_site)
    app.router.add_post("/api/login", login)
    app.router.add_post("/api/logout", logout)
    app.router.add_get("/api/config", get_config_api)
    app.router.add_post("/api/config/{key}", save_config_api)
    app.router.add_post("/api/reset/{key}", reset_config_api)
    app.router.add_get("/api/stats", stats_api)
    app.router.add_get("/api/members", members_api)
    app.router.add_post("/api/members/adjust", members_adjust_api)
    app.router.add_get("/api/site", site_api)
    app.router.add_post("/api/site", site_save_api)
    app.router.add_get("/api/bot/profile", bot_profile_api)
    app.router.add_post("/api/bot/profile", bot_profile_save_api)
    app.router.add_get("/api/audit", audit_api)
    app.router.add_post("/api/okpay/test", okpay_test_api)
    app.router.add_post("/okpay/callback", okpay_callback)
    app.router.add_get("/api/admins", admins_api)
    app.router.add_post("/api/admins/add", admins_add_api)
    app.router.add_post("/api/admins/remove", admins_remove_api)
    app.router.add_get("/api/wash/orders", wash_orders_api)
    return app
