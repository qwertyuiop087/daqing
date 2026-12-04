"""网页登录：机器人发一次性验证码 → 页面换成会话 cookie。

为什么不用密码：用户都从 Telegram 来，让他再记一套密码不现实；
一次性验证码走的是已经证明过身份的那个 Telegram 账号，安全且零成本。

数据都在 AppConfig 里，不新增表：
- `web_login:{六位码}` = `{user_id}:{过期时间戳}`
- 反查键 `web_login_at:{user_id}` = 同一个码（10 分钟内重复点 /登录 复用，不刷屏）
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time

CODE_TTL = 600          # 验证码有效期（秒）
SESSION_TTL = 7 * 86400  # 网页登录有效期（7 天）


def _gen_code() -> str:
    """6 位数字验证码（用 secrets，别用 random）。"""
    return f"{secrets.randbelow(1000000):06d}"


def issue_code(session, user_id: int) -> tuple[str, int]:
    """给这个用户发一个验证码，返回 (码, 剩余有效秒数)。

    10 分钟内重复请求就复用同一个码，避免用户连点把机器人刷屏。
    """
    from database import delete_config, get_config, set_config

    now = int(time.time())
    reuse_key = f"web_login_at:{int(user_id)}"
    raw = get_config(session, reuse_key, "") or ""
    if raw:
        parts = raw.split(":")
        if len(parts) == 2 and parts[1].isdigit() and int(parts[1]) > now + 60:
            code = parts[0]
            # 复用前确认主键还在（可能被用过删掉了）
            if get_config(session, f"web_login:{code}", ""):
                return code, int(parts[1]) - now

    code = _gen_code()
    expires = now + CODE_TTL
    set_config(session, f"web_login:{code}", f"{int(user_id)}:{expires}")
    set_config(session, reuse_key, f"{code}:{expires}")
    # 顺手清掉这个用户过期的旧码
    old = get_config(session, reuse_key, "")
    if old and old != f"{code}:{expires}":
        delete_config(session, f"web_login:{old.split(':')[0]}")
    return code, CODE_TTL


def redeem_code(session, code: str) -> int | None:
    """校验验证码，成功返回 user_id（一次性，用完即删）。"""
    from database import delete_config, get_config

    code = str(code or "").strip()
    if not (len(code) == 6 and code.isdigit()):
        return None
    raw = get_config(session, f"web_login:{code}", "") or ""
    if not raw:
        return None
    parts = raw.split(":")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    user_id, expires = int(parts[0]), int(parts[1])
    if expires < int(time.time()):
        delete_config(session, f"web_login:{code}")
        return None
    delete_config(session, f"web_login:{code}")
    delete_config(session, f"web_login_at:{user_id}")
    return user_id


def make_session(secret: bytes, user_id: int, ttl: int = SESSION_TTL) -> str:
    """生成 `uid.exp.sig` 形式的会话令牌。"""
    exp = int(time.time()) + int(ttl)
    msg = f"{int(user_id)}.{exp}".encode()
    sig = hmac.new(secret, b"portal|" + msg, hashlib.sha256).hexdigest()
    return f"{int(user_id)}.{exp}.{sig}"


def check_session(secret: bytes, token: str | None) -> int | None:
    """校验会话令牌，返回 user_id；无效返回 None。"""
    if not token:
        return None
    parts = str(token).split(".")
    if len(parts) != 3:
        return None
    uid_s, exp_s, sig = parts
    if not (uid_s.isdigit() and exp_s.isdigit()):
        return None
    if int(exp_s) < int(time.time()):
        return None
    if not (len(sig) == 64 and all(c in "0123456789abcdef" for c in sig)):
        return None
    msg = f"{uid_s}.{exp_s}".encode()
    want = hmac.new(secret, b"portal|" + msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, want):
        return None
    return int(uid_s)
