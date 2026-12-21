"""User-facing history for wash orders."""

import json
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, or_, select

from database import AppConfig, SessionLocal, WashHistory, get_config

RETENTION = 30 * 24 * 60 * 60
_DISPLAY_TZ = timezone(timedelta(hours=8))


def record(code, user_id, service, files, lines, cost):
    now = int(time.time())
    try:
        with SessionLocal() as session:
            session.execute(delete(WashHistory).where(
                WashHistory.user_id == user_id, WashHistory.submitted_at < now - RETENTION
            ))
            session.add(WashHistory(
                code=code, user_id=user_id, submitted_at=now, service=service,
                filenames=json.dumps([str(f.get("name") or "") for f in files], ensure_ascii=False),
                row_count=lines, cost=cost,
            ))
            session.commit()
    except Exception as exc:
        print(f"[wash-history] {code} 登记失败: {type(exc).__name__}")


def display_date(ts):
    return datetime.fromtimestamp(ts, _DISPLAY_TZ).strftime("%Y-%m-%d %H:%M") if ts else "日期未知"


def _current(row):
    return {
        "code": row.code, "ts": row.submitted_at, "names": json.loads(row.filenames),
        "service": row.service, "lines": row.row_count, "cost": row.cost,
    }


def _legacy(session, code, value):
    parts = value.split(":")
    ts = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    if ts and ts < time.time() - RETENTION:
        return None
    meta = json.loads(get_config(session, f"wash_meta:{code}", "") or "{}")
    names = json.loads(get_config(session, f"wash_src:{code}", "") or "[]")
    return {
        "code": code, "ts": ts, "names": [n.removeprefix(code + "_") for n in names],
        "service": meta.get("service") or "洗数据", "lines": meta.get("lines"),
        "cost": meta.get("cost"),
    }


def recent(user_id, search=""):
    cutoff = int(time.time()) - RETENTION
    with SessionLocal() as session:
        orders = {
            row.code: _current(row) for row in session.scalars(select(WashHistory).where(
                WashHistory.user_id == user_id, WashHistory.submitted_at >= cutoff
            ))
        }
        legacy = session.scalars(select(AppConfig).where(
            AppConfig.key.like("wash\\_code:%", escape="\\"),
            or_(AppConfig.value == str(user_id), AppConfig.value.like(f"{user_id}:%")),
        ))
        for row in legacy:
            code = row.key.split(":", 1)[1]
            if code in orders:
                continue
            try:
                order = _legacy(session, code, row.value)
            except (ValueError, TypeError, AttributeError):
                continue
            if order:
                orders[code] = order

    needle = search.strip().casefold()
    return sorted(
        (item for item in orders.values() if not needle or any(
            needle in value.casefold()
            for value in [item["code"], display_date(item["ts"]), *item["names"]]
        )),
        key=lambda item: (item["ts"], item["code"]), reverse=True,
    )


def details(user_id, code):
    with SessionLocal() as session:
        row = session.get(WashHistory, code)
        if row:
            if row.user_id != user_id or row.submitted_at < time.time() - RETENTION:
                return None
            return _current(row)
        owner = get_config(session, f"wash_code:{code}", "")
        if owner.split(":", 1)[0] != str(user_id):
            return None
        try:
            return _legacy(session, code, owner)
        except (ValueError, TypeError, AttributeError):
            return None
