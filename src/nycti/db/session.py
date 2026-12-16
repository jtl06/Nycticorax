from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json

from sqlalchemy import delete, inspect, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from nycti.config import Settings
from nycti.db.models import Base
from nycti.timezones import DEFAULT_TIMEZONE_NAME, as_utc

LEGACY_FEEDBACK_PREFIX = "feedback_snapshot:"
LEGACY_SCHEMA_MIGRATION = "20260903_001_legacy_schema_normalization"
WATCHLIST_SCHEMA_MIGRATION = "20261005_002_explicit_market_watchlist"
MEMORY_DATA_MIGRATION = "20261215_003_legacy_memory_metadata"


class Database:
    def __init__(self, settings: Settings) -> None:
        url = make_url(settings.database_url).set(drivername="sqlite+aiosqlite")
        sqlite_file = url.database != ":memory:"
        pool_options = {"pool_size": 1, "max_overflow": 0, "pool_timeout": 30} if sqlite_file else {}
        self.engine = create_async_engine(url, **pool_options)
        if sqlite_file:
            from nycti.db.sqlite_runtime import configure_sqlite

            configure_sqlite(self.engine)
        self.session_factory = async_sessionmaker(
            bind=self.engine,
            expire_on_commit=False,
            class_=AsyncSession,
        )

    async def init_models(self) -> None:
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await self._run_versioned_migrations(connection)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as session:
            yield session

    async def _run_versioned_migrations(self, connection) -> None:
        from nycti.db.models import SchemaMigration

        applied = set(await connection.scalars(select(SchemaMigration.name)))
        for name, upgrade in (
            (LEGACY_SCHEMA_MIGRATION, self._run_legacy_schema_normalization),
            (WATCHLIST_SCHEMA_MIGRATION, self._add_watchlist),
            (MEMORY_DATA_MIGRATION, self._upgrade_legacy_memories),
        ):
            if name not in applied:
                await upgrade(connection)
                await connection.execute(insert(SchemaMigration).values(name=name))

    async def _add_watchlist(self, connection) -> None:
        columns = await connection.run_sync(self._column_names, "user_settings")
        if "market_watchlist" not in columns:
            await connection.execute(text("ALTER TABLE user_settings ADD COLUMN market_watchlist JSON"))

    async def _upgrade_legacy_memories(self, connection) -> None:
        from nycti.db.models import Memory, MemorySnapshot
        from nycti.memory.maintenance import repair_memory_store

        # Discard only the old derived prompt cache. The durable source rows and schema stay intact.
        await connection.execute(delete(MemorySnapshot))
        # Very early databases only stored an id and summary. Never infer owners or visibility.
        columns = await connection.run_sync(self._column_names, "memories")
        if set(Memory.__table__.columns.keys()) <= columns:
            async with AsyncSession(bind=connection, join_transaction_mode="rollback_only") as session:
                await repair_memory_store(session, now=datetime.now(timezone.utc))
                await session.commit()  # Flush into the outer migration transaction, not a separate commit.

    @staticmethod
    def _column_names(connection, table: str) -> set[str]:
        # init_models creates absent tables before the migration ledger runs.
        return {column["name"] for column in inspect(connection).get_columns(table)}

    async def _run_legacy_schema_normalization(self, connection) -> None:
        settings = await connection.run_sync(self._column_names, "user_settings")
        if "timezone_name" not in settings:
            await connection.execute(text(
                "ALTER TABLE user_settings ADD COLUMN timezone_name VARCHAR(64) "
                f"NOT NULL DEFAULT '{DEFAULT_TIMEZONE_NAME}'"
            ))
        if "personal_profile_md" not in settings:
            await connection.execute(
                text("ALTER TABLE user_settings ADD COLUMN personal_profile_md TEXT NOT NULL DEFAULT ''")
            )

        columns = await connection.run_sync(self._column_names, "memories")
        can_backfill_memory_lifecycle = {"user_id", "category", "created_at"} <= columns
        lifecycle_column_sql = {
            "memory_kind": "VARCHAR(24) NOT NULL DEFAULT 'fact'",
            "status": "VARCHAR(24) NOT NULL DEFAULT 'active'",
            "subject_key": "VARCHAR(255)",
            "predicate": "VARCHAR(64)",
            "object_text": "TEXT",
            "reinforcement_count": "INTEGER NOT NULL DEFAULT 1",
            "consolidation_count": "INTEGER NOT NULL DEFAULT 0",
            "related_entities": "JSON",
            "source_memory_ids": "JSON",
            "supersedes_id": "INTEGER",
            "valid_from": "TIMESTAMP",
            "valid_until": "TIMESTAMP",
            "expires_at": "TIMESTAMP",
            "last_confirmed_at": "TIMESTAMP",
            "updated_at": "TIMESTAMP",
        }
        additions = {
            "embedding": "JSON",
            "embedding_model": "VARCHAR(255)",
            "visibility": "VARCHAR(24) NOT NULL DEFAULT 'private'",
            **lifecycle_column_sql,
        }
        for name, definition in additions.items():
            if name not in columns:
                await connection.execute(text(f"ALTER TABLE memories ADD COLUMN {name} {definition}"))
        if can_backfill_memory_lifecycle and lifecycle_column_sql.keys() - columns:
            await connection.execute(
                text(
                    "UPDATE memories SET "
                    "memory_kind = CASE WHEN category = 'lore' THEN 'lore' ELSE COALESCE(memory_kind, 'fact') END, "
                    "status = COALESCE(status, 'active'), "
                    "reinforcement_count = COALESCE(reinforcement_count, 1), "
                    "consolidation_count = COALESCE(consolidation_count, 0), "
                    "valid_from = COALESCE(valid_from, created_at), "
                    "last_confirmed_at = COALESCE(last_confirmed_at, created_at), "
                    "updated_at = COALESCE(updated_at, created_at)"
                )
            )
        if can_backfill_memory_lifecycle:
            await connection.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_memories_owner_lifecycle_key "
                    "ON memories (user_id, status, subject_key, predicate)"
                )
            )
            await connection.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_memories_lifecycle_expiry "
                    "ON memories (status, expires_at, valid_until)"
                )
            )
        await self._migrate_legacy_response_diagnostics(connection)

    @staticmethod
    async def _migrate_legacy_response_diagnostics(connection) -> None:
        """Move commit-5924647 feedback JSON into the indexed expiring tables."""

        from nycti.db.models import (
            AppState,
            ResponseDiagnosticMessageRecord,
            ResponseDiagnosticSnapshotRecord,
        )

        from nycti.feedback_store import redacted_snapshot_payload

        legacy_rows = list(
            (
                await connection.execute(
                    select(AppState.key, AppState.value).where(
                        AppState.key.startswith(
                            LEGACY_FEEDBACK_PREFIX,
                            autoescape=True,
                        )
                    )
                )
            ).all()
        )
        if not legacy_rows:
            return

        now = datetime.now(timezone.utc)
        parsed_rows = [
            parsed
            for key, value in legacy_rows
            if (parsed := _parse_legacy_response_diagnostic(key, value, now=now))
            is not None
        ]
        source_ids = [snapshot.source_message_id for snapshot in parsed_rows]
        bot_message_ids = [
            message_id
            for snapshot in parsed_rows
            for message_id in snapshot.bot_message_ids
        ]
        existing_source_ids = (
            set(
                await connection.scalars(
                    select(ResponseDiagnosticSnapshotRecord.source_message_id).where(
                        ResponseDiagnosticSnapshotRecord.source_message_id.in_(source_ids)
                    )
                )
            )
            if source_ids
            else set()
        )
        existing_message_sources = (
            {
                int(message_id): int(source_id)
                for message_id, source_id in (
                    await connection.execute(
                        select(
                            ResponseDiagnosticMessageRecord.bot_message_id,
                            ResponseDiagnosticMessageRecord.source_message_id,
                        ).where(
                            ResponseDiagnosticMessageRecord.bot_message_id.in_(
                                bot_message_ids
                            )
                        )
                    )
                ).all()
            }
            if bot_message_ids
            else {}
        )

        for snapshot in parsed_rows:
            source_message_id = snapshot.source_message_id
            if any(
                existing_message_sources.get(message_id, source_message_id)
                != source_message_id
                for message_id in snapshot.bot_message_ids
            ):
                continue
            if source_message_id not in existing_source_ids:
                await connection.execute(
                    insert(ResponseDiagnosticSnapshotRecord).values(
                        source_message_id=source_message_id,
                        **redacted_snapshot_payload(snapshot),
                    )
                )
                existing_source_ids.add(source_message_id)
            for message_id in snapshot.bot_message_ids:
                if message_id in existing_message_sources:
                    continue
                await connection.execute(
                    insert(ResponseDiagnosticMessageRecord).values(
                        bot_message_id=message_id,
                        source_message_id=source_message_id,
                    )
                )
                existing_message_sources[message_id] = source_message_id

        # Every matching legacy row is now either migrated, already represented,
        # expired, or malformed. Exact primary-key deletion avoids LIKE wildcard
        # behavior for the underscores in the reserved prefix.
        await connection.execute(
            delete(AppState).where(
                AppState.key.in_([key for key, _ in legacy_rows])
            )
        )


def _parse_legacy_response_diagnostic(
    key: str,
    value: str,
    *,
    now: datetime,
):
    from nycti.feedback_store import LATEST_FEEDBACK_MAX_AGE, ResponseDiagnosticSnapshot

    try:
        payload = json.loads(value)
        if not isinstance(payload, dict):
            return None
        captured_at = datetime.fromisoformat(_required_string(payload, "captured_at"))
        captured_at = as_utc(captured_at)
        if captured_at + LATEST_FEEDBACK_MAX_AGE <= now:
            return None
        source_message_id = _positive_int(payload["source_message_id"])
        if key != f"{LEGACY_FEEDBACK_PREFIX}{source_message_id}":
            return None
        bot_message_ids = tuple(
            dict.fromkeys(
                _positive_int(message_id)
                for message_id in _required_list(payload, "bot_message_ids")
            )
        )
        if not bot_message_ids:
            return None
        metrics = payload.get("metrics", {})
        if not isinstance(metrics, dict):
            return None
        return ResponseDiagnosticSnapshot(
            captured_at=captured_at,
            guild_id=_positive_int(payload["guild_id"]),
            channel_id=_positive_int(payload["channel_id"]),
            source_message_id=source_message_id,
            source_message_url=_required_string(payload, "source_message_url"),
            source_user_id=_positive_int(payload["source_user_id"]),
            prompt=_required_string(payload, "prompt"),
            context_lines=tuple(
                str(item) for item in _required_list(payload, "context_lines")
            ),
            image_context_lines=tuple(
                str(item)
                for item in _required_list(payload, "image_context_lines")
            ),
            reply_text=_required_string(payload, "reply_text"),
            metrics={str(metric_key): item for metric_key, item in metrics.items()},
            bot_message_ids=bot_message_ids,
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


def _required_string(payload: dict[str, object], key: str) -> str:
    value = payload[key]
    if not isinstance(value, str):
        raise TypeError(f"{key} must be a string")
    return value


def _required_list(payload: dict[str, object], key: str) -> list[object]:
    value = payload[key]
    if not isinstance(value, list):
        raise TypeError(f"{key} must be a list")
    return value


def _positive_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise TypeError("Discord IDs must be integers")
    parsed = int(value)
    if parsed <= 0:
        raise ValueError("Discord IDs must be positive")
    return parsed
