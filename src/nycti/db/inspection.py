"""Short-lived, read-only database access for maintenance. No app startup or migrations."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import time

from sqlalchemy import create_engine
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.pool import NullPool


def read_sqlite(path: str | Path) -> sqlite3.Connection:
    uri = Path(path).resolve(strict=True).as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=5)
    db.execute("PRAGMA query_only=ON")
    deadline = time.monotonic() + 20
    db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
    return db


def database_target(database: Path | str) -> Path:
    """Normalize a file or application URL without connecting or creating an empty SQLite file."""
    if isinstance(database, Path):
        return database.resolve(strict=True)
    url = make_url(database)
    if url.get_backend_name() == "sqlite" and url.database and url.database != ":memory:":
        return Path(url.database).resolve(strict=True)
    raise ValueError("Inspection requires a file-backed SQLite database")


@contextmanager
def inspection_connection(database: Path | str) -> Iterator[Connection]:
    """Explicit paths are SQLite. Accept the same database URLs as the application."""
    target = database_target(database)
    engine = create_engine("sqlite://", creator=lambda: read_sqlite(target), poolclass=NullPool)
    with engine.connect() as connection:
        connection.exec_driver_sql("BEGIN")
        yield connection
