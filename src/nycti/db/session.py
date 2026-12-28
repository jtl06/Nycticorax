from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import TYPE_CHECKING

from sqlalchemy import delete, inspect, insert, literal, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker, create_async_engine

from nycti.config import Settings
from nycti.db.models import AppState, Base, Memory, MemorySnapshot, SchemaMigration, UserSettings
from nycti.db.models import ResponseDiagnosticMessageRecord as Message
from nycti.db.models import ResponseDiagnosticSnapshotRecord as Snapshot
from nycti.db.sqlite_runtime import configure_sqlite
from nycti.db.sqlite_schema import UTCDateTime
from nycti.timezones import as_utc

if TYPE_CHECKING:
    from nycti.feedback_store import ResponseDiagnosticSnapshot

LEGACY_FEEDBACK_PREFIX = "feedback_snapshot:"
LEGACY_SCHEMA_MIGRATION = "20260903_001_legacy_schema_normalization"
WATCHLIST_SCHEMA_MIGRATION = "20261005_002_explicit_market_watchlist"
MEMORY_DATA_MIGRATION = "20261215_003_legacy_memory_metadata"
MARKET_WATCH_MIGRATION = "20261222_004_market_watches"
PERSONAL_SKILL_MIGRATION = "20261228_005_personal_skills"
PAGE_WATCH_MIGRATION = "20261228_006_page_watches"

_LIFECYCLE = (
    "memory_kind", "status", "subject_key", "predicate", "object_text", "reinforcement_count",
    "consolidation_count", "related_entities", "source_memory_ids", "supersedes_id", "valid_from",
    "valid_until", "expires_at", "last_confirmed_at", "updated_at",
)


class Database:
    def __init__(self, settings: Settings) -> None:
        url = make_url(settings.database_url).set(drivername="sqlite+aiosqlite")
        sqlite_file = url.database != ":memory:"
        pool_options = {"pool_size": 1, "max_overflow": 0, "pool_timeout": 30} if sqlite_file else {}
        self.engine = create_async_engine(url, **pool_options)
        if sqlite_file:
            configure_sqlite(self.engine)
        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)

    def session(self) -> AsyncSession:
        return self.session_factory()

    async def init_models(self) -> None:
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            applied = set(await connection.scalars(select(SchemaMigration.name)))
            for name, upgrade in (
                (LEGACY_SCHEMA_MIGRATION, _normalize_legacy_schema),
                (WATCHLIST_SCHEMA_MIGRATION, _add_watchlist),
                (MEMORY_DATA_MIGRATION, _upgrade_legacy_memories),
                (MARKET_WATCH_MIGRATION, _check_market_watches),
                (PERSONAL_SKILL_MIGRATION, _add_skill_owner),
                (PAGE_WATCH_MIGRATION, _check_page_watches),
            ):
                if name not in applied:
                    await upgrade(connection)
                    await connection.execute(insert(SchemaMigration).values(name=name))


async def _columns(connection: AsyncConnection, model: type[Base]) -> set[str]:
    columns = await connection.run_sync(lambda sync: inspect(sync).get_columns(model.__tablename__))
    return {column["name"] for column in columns}


async def _check_market_watches(connection: AsyncConnection) -> None:
    # create_all above adds the table and its two partial unique indexes on existing volumes.
    from nycti.db.models import MarketWatch

    if not set(MarketWatch.__table__.columns.keys()) <= await _columns(connection, MarketWatch):
        raise RuntimeError("Incompatible market_watches schema")


async def _check_page_watches(connection: AsyncConnection) -> None:
    from nycti.db.models import PageWatch

    if not set(PageWatch.__table__.columns.keys()) <= await _columns(connection, PageWatch):
        raise RuntimeError("Incompatible page_watches schema")


async def _add_columns(connection: AsyncConnection, model: type[Base], *names: str) -> set[str]:
    """Add only the named legacy columns, returning the pre-upgrade shape for backfills."""
    existing = await _columns(connection, model)
    for name in names:
        if name in existing:
            continue
        column = model.__table__.c[name]
        # Legacy timestamps, including updated_at, were nullable TIMESTAMP, not DATETIME.
        if isinstance(column.type, UTCDateTime):
            definition = "TIMESTAMP"
        else:
            definition = column.type.compile(dialect=connection.dialect)
            if not column.nullable:
                default = literal(column.default.arg).compile(
                    dialect=connection.dialect, compile_kwargs={"literal_binds": True}
                )
                definition += f" NOT NULL DEFAULT {default}"
        await connection.exec_driver_sql(f"ALTER TABLE {model.__tablename__} ADD COLUMN {name} {definition}")
    return existing


async def _add_watchlist(connection: AsyncConnection) -> None:
    await _add_columns(connection, UserSettings, "market_watchlist")


async def _add_skill_owner(connection: AsyncConnection) -> None:
    from nycti.db.models import ProcedureMemory

    await _add_columns(connection, ProcedureMemory, "owner_settings_id")


async def _upgrade_legacy_memories(connection: AsyncConnection) -> None:
    from nycti.memory.maintenance import repair_memory_store

    # Drop only the derived cache; never infer owners on early id/summary-only tables.
    await connection.execute(delete(MemorySnapshot))
    if set(Memory.__table__.columns.keys()) <= await _columns(connection, Memory):
        async with AsyncSession(bind=connection, join_transaction_mode="rollback_only") as session:
            await repair_memory_store(session, now=datetime.now(timezone.utc))
            await session.commit()  # Flush into the outer migration transaction.


async def _normalize_legacy_schema(connection: AsyncConnection) -> None:
    await _add_columns(connection, UserSettings, "timezone_name", "personal_profile_md")
    existing = await _add_columns(connection, Memory, "embedding", "embedding_model", "visibility", *_LIFECYCLE)
    if {"user_id", "category", "created_at"} <= existing:
        if not existing.issuperset(_LIFECYCLE):
            await connection.exec_driver_sql("""
                UPDATE memories SET
                    memory_kind = CASE WHEN category = 'lore' THEN 'lore' ELSE COALESCE(memory_kind, 'fact') END,
                    status = COALESCE(status, 'active'),
                    reinforcement_count = COALESCE(reinforcement_count, 1),
                    consolidation_count = COALESCE(consolidation_count, 0),
                    valid_from = COALESCE(valid_from, created_at),
                    last_confirmed_at = COALESCE(last_confirmed_at, created_at),
                    updated_at = COALESCE(updated_at, created_at)
            """)
        await connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_memories_owner_lifecycle_key "
            "ON memories (user_id, status, subject_key, predicate)"
        )
        await connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_memories_lifecycle_expiry ON memories (status, expires_at, valid_until)"
        )
    await _migrate_legacy_response_diagnostics(connection)


async def _migrate_legacy_response_diagnostics(connection: AsyncConnection) -> None:
    """Never replace an existing snapshot or split a conflicting set of bot messages."""
    from nycti.feedback_store import redacted_snapshot_payload

    legacy = (await connection.execute(
        select(AppState.key, AppState.value).where(AppState.key.startswith(LEGACY_FEEDBACK_PREFIX, autoescape=True))
    )).all()
    if not legacy:
        return

    now = datetime.now(timezone.utc)
    snapshots = [row for key, value in legacy if (row := _parse_legacy_response_diagnostic(key, value, now=now))]
    if snapshots:
        source_ids = [row.source_message_id for row in snapshots]
        message_ids = [mid for row in snapshots for mid in row.bot_message_ids]
        existing = set(await connection.scalars(
            select(Snapshot.source_message_id).where(Snapshot.source_message_id.in_(source_ids))
        ))
        stored = await connection.execute(
            select(Message.bot_message_id, Message.source_message_id).where(Message.bot_message_id.in_(message_ids))
        )
        owners = {int(mid): int(source) for mid, source in stored}
        links = []
        for row in snapshots:
            source = row.source_message_id
            if any(owners.get(mid, source) != source for mid in row.bot_message_ids):
                continue
            if source not in existing:
                await connection.execute(insert(Snapshot).values(source_message_id=source, **redacted_snapshot_payload(row)))
                existing.add(source)
            for mid in row.bot_message_ids:
                if mid not in owners:
                    owners[mid] = source
                    links.append(dict(bot_message_id=mid, source_message_id=source))
        if links:
            await connection.execute(insert(Message), links)

    # Delete exactly the selected keys, including expired and malformed records.
    await connection.execute(delete(AppState).where(AppState.key.in_([key for key, _ in legacy])))


def _parse_legacy_response_diagnostic(key: str, value: str, *, now: datetime) -> ResponseDiagnosticSnapshot | None:
    from nycti.feedback_store import LATEST_FEEDBACK_MAX_AGE, ResponseDiagnosticSnapshot

    try:
        payload = json.loads(value)
        if not isinstance(payload, dict):
            return None
        captured_at = as_utc(datetime.fromisoformat(payload["captured_at"]))
        if captured_at + LATEST_FEEDBACK_MAX_AGE <= now:
            return None
        source = _positive_int(payload["source_message_id"])
        if key != f"{LEGACY_FEEDBACK_PREFIX}{source}":
            return None
        if not all(isinstance(payload[k], str) for k in ("source_message_url", "prompt", "reply_text")):
            return None
        if not all(isinstance(payload[k], list) for k in ("bot_message_ids", "context_lines", "image_context_lines")):
            return None
        bot_ids = tuple(dict.fromkeys(map(_positive_int, payload["bot_message_ids"])))
        metrics = payload.get("metrics", {})
        if not bot_ids or not isinstance(metrics, dict):
            return None
        return ResponseDiagnosticSnapshot(
            captured_at=captured_at,
            guild_id=_positive_int(payload["guild_id"]),
            channel_id=_positive_int(payload["channel_id"]),
            source_message_id=source,
            source_message_url=payload["source_message_url"],
            source_user_id=_positive_int(payload["source_user_id"]),
            prompt=payload["prompt"],
            context_lines=tuple(map(str, payload["context_lines"])),
            image_context_lines=tuple(map(str, payload["image_context_lines"])),
            reply_text=payload["reply_text"],
            metrics=metrics,
            bot_message_ids=bot_ids,
        )
    except (KeyError, TypeError, ValueError):
        return None


def _positive_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise TypeError("Discord IDs must be integers")
    parsed = int(value)
    if parsed <= 0:
        raise ValueError("Discord IDs must be positive")
    return parsed
