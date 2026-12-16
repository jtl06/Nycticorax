"""SQLite stores naive datetimes; bind and return UTC consistently."""

from sqlalchemy import DateTime
from sqlalchemy.types import TypeDecorator

from nycti.timezones import as_utc


class UTCDateTime(TypeDecorator):
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, _dialect):
        return None if value is None else as_utc(value)

    def process_result_value(self, value, _dialect):
        return None if value is None else as_utc(value)
