"""Keep the application's phone keys as strings, even on PostgreSQL BIGINT."""
import re

from sqlalchemy import BigInteger, String, inspect
from sqlalchemy.types import TypeDecorator


MAX_BIGINT = 2**63 - 1
CANONICAL = re.compile(r"(?:0|[1-9][0-9]{0,18})\Z")
FORMATTED = re.compile(r"(?:\+[0-9]{1,18}|0[0-9]{1,17})\Z")


def encode_phone(value: str) -> int:
    if CANONICAL.fullmatch(value) and int(value) <= MAX_BIGINT:
        return int(value)
    if FORMATTED.fullmatch(value):
        # Negative keys preserve the spelling of a leading zero or plus sign.
        marker, digits = ("2", value[1:]) if value.startswith("+") else ("1", value)
        return -int(marker + digits)
    raise ValueError("号码格式超出 BIGINT 号码库可无损保存的范围")


def decode_phone(value: int) -> str:
    if value >= 0:
        return str(value)
    encoded = str(-value)
    prefix = "" if encoded[0] == "1" else "+"
    return prefix + encoded[1:]


def configure_phone_storage(engine) -> None:
    """Detect the existing PostgreSQL column before building ORM statements."""
    if engine.dialect.name != "postgresql":
        return
    inspector = inspect(engine)
    if not inspector.has_table("phone_profiles"):
        engine.dialect.phone_profiles_text = False
        return
    columns = inspector.get_columns("phone_profiles")
    phone_type = next(column["type"] for column in columns if column["name"] == "phone")
    if not isinstance(phone_type, (String, BigInteger)):
        raise ValueError("phone_profiles.phone 的数据库类型不受支持")
    engine.dialect.phone_profiles_text = isinstance(phone_type, String)


def uses_bigint(dialect) -> bool:
    return dialect.name == "postgresql" and not getattr(dialect, "phone_profiles_text", False)


class PhoneKey(TypeDecorator):
    impl = String(20)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(BigInteger() if uses_bigint(dialect) else String(20))

    def process_bind_param(self, value, dialect):
        if value is None or not uses_bigint(dialect):
            return value
        return encode_phone(value)

    def process_result_value(self, value, dialect):
        if value is None or not uses_bigint(dialect):
            return value
        return decode_phone(value)
