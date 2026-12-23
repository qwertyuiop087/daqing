"""Check or migrate only the PostgreSQL phone_profiles.phone column."""
import argparse

from sqlalchemy import BigInteger, String, inspect, text

from database import engine


# This form is one-to-one on a text primary key, so casting cannot merge rows.
_NONCANONICAL = r"""
    phone COLLATE "C" !~ '^(0|[1-9][0-9]{0,18})$'
    OR (length(phone) = 19 AND phone COLLATE "C" > '9223372036854775807')
"""


def check_or_migrate(db_engine, apply=False):
    if db_engine.dialect.name != "postgresql":
        raise ValueError("此迁移仅支持 PostgreSQL")
    with db_engine.begin() as conn:
        conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        if apply:
            # Prevent writes between the validation and type change.
            conn.exec_driver_sql("LOCK TABLE phone_profiles IN ACCESS EXCLUSIVE MODE")
        columns = inspect(conn).get_columns("phone_profiles")
        phone_type = next(column["type"] for column in columns if column["name"] == "phone")
        if isinstance(phone_type, BigInteger):
            return "号码列已经是 BIGINT。"
        if not isinstance(phone_type, String):
            raise ValueError("当前号码列不是支持迁移的文本类型")

        total, invalid = conn.execute(text(f"""
            SELECT count(*), count(*) FILTER (WHERE {_NONCANONICAL})
            FROM phone_profiles
        """)).one()
        if invalid:
            raise ValueError(f"发现 {invalid:,} 条号码不能直接无损转换，迁移已阻止")
        if not apply:
            return f"已检查 {total:,} 条，格式合格，转换后不会合并号码。"

        conn.exec_driver_sql("ALTER TABLE phone_profiles ALTER COLUMN phone TYPE BIGINT USING phone::bigint")
        return f"已把 {total:,} 条号码迁移到 BIGINT。请重启机器人后再使用。"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="执行迁移。默认只检查。")
    args = parser.parse_args()
    try:
        print(check_or_migrate(engine, args.apply))
    except Exception as exc:
        parser.exit(1, f"检查或迁移失败：{exc}\n")


if __name__ == "__main__":
    main()
