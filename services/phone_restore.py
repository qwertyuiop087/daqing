"""Restore classified exports without changing the stored phone keys."""
import re

from database import PhoneProfile, SessionLocal, utcnow


EXPORT_NAME = re.compile(r"imdb-(apple|android)-\d{4,}\.txt", re.IGNORECASE | re.ASCII)
PHONE = re.compile(r"\+?[0-9]{1,20}")
BATCH_SIZE = 2000


def export_kind(filename: str) -> str | None:
    match = EXPORT_NAME.fullmatch(filename)
    if match is None:
        return None
    return "苹果" if match[1].lower() == "apple" else "安卓"


def restore_phone_export(path, kind: str) -> int:
    """Restore one complete file in one transaction, keeping memory bounded."""
    if kind not in {"苹果", "安卓"}:
        raise ValueError("无法识别号码分类")

    total = 0
    with SessionLocal.begin() as session:
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        elif dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert
        else:
            raise ValueError("当前数据库不支持号码库恢复")

        table = PhoneProfile.__table__
        batch_size = 300 if dialect == "sqlite" else BATCH_SIZE
        updated_at = utcnow()

        def write_batch(batch):
            stmt = insert(table).values([
                {"phone": phone, "kind": kind, "updated_at": updated_at} for phone in batch
            ])
            session.execute(stmt.on_conflict_do_update(
                index_elements=[table.c.phone],
                set_={"kind": stmt.excluded.kind, "updated_at": stmt.excluded.updated_at},
                where=table.c.kind.is_distinct_from(stmt.excluded.kind),
            ))

        batch = set()
        with open(path, encoding="utf-8-sig") as src:
            for number, line in enumerate(src, start=1):
                phone = line.strip()
                if not phone:
                    continue
                if len(phone) > 20 or PHONE.fullmatch(phone) is None:
                    raise ValueError(f"第 {number:,} 行不是导出的号码格式，本段未写入")
                batch.add(phone)
                total += 1
                if len(batch) >= batch_size:
                    write_batch(batch)
                    batch.clear()
            if batch:
                write_batch(batch)
    return total
