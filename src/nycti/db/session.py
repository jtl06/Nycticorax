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
from nycti.timezones import DEFAULT_TIMEZONE_NAME

LEGACY_FEEDBACK_PREFIX = "feedback_snapshot:"
LEGACY_SCHEMA_MIGRATION = "20260903_001_legacy_schema_normalization"
WATCHLIST_SCHEMA_MIGRATION = "20261005_002_explicit_market_watchlist"


def _normalize_database_url(url: str) -> str:
    if url.startswith("sqlite:///"):
        return url.replace("sqlite:///", "sqlite+aiosqlite:///", 1)
    return url


class Database:
    def __init__(self, settings: Settings) -> None:
        url = _normalize_database_url(settings.database_url)
        parsed = make_url(url)
        sqlite_file = parsed.get_backend_name() == "sqlite" and parsed.database not in (None, "", ":memory:")
        pool_options = {}
        if parsed.get_backend_name() == "postgresql":
            pool_options = {"pool_size": settings.database_pool_size, "max_overflow": settings.database_max_overflow}
        elif sqlite_file:
            pool_options = {"pool_size": 1, "max_overflow": 0, "pool_timeout": 30}
        self.engine = create_async_engine(url, future=True, **pool_options)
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

        applied = await connection.scalar(
            select(SchemaMigration.name).where(
                SchemaMigration.name == LEGACY_SCHEMA_MIGRATION
            )
        )
        if applied is None:
            await self._run_legacy_schema_normalization(connection)
            await connection.execute(insert(SchemaMigration).values(name=LEGACY_SCHEMA_MIGRATION))
        applied = await connection.scalar(
            select(SchemaMigration.name).where(SchemaMigration.name == WATCHLIST_SCHEMA_MIGRATION)
        )
        if applied is None:
            columns = await connection.run_sync(
                lambda conn: {column["name"] for column in inspect(conn).get_columns("user_settings")}
            )
            if "market_watchlist" not in columns:
                await connection.execute(text("ALTER TABLE user_settings ADD COLUMN market_watchlist JSON"))
            await connection.execute(insert(SchemaMigration).values(name=WATCHLIST_SCHEMA_MIGRATION))

    async def _run_legacy_schema_normalization(self, connection) -> None:
        needs_timezone_column = await connection.run_sync(self._user_settings_missing_timezone_column)
        if needs_timezone_column:
            await connection.execute(
                text(
                    "ALTER TABLE user_settings "
                    f"ADD COLUMN timezone_name VARCHAR(64) NOT NULL DEFAULT '{DEFAULT_TIMEZONE_NAME}'"
                )
            )
        needs_profile_column = await connection.run_sync(self._user_settings_missing_profile_column)
        if needs_profile_column:
            await connection.execute(
                text("ALTER TABLE user_settings ADD COLUMN personal_profile_md TEXT NOT NULL DEFAULT ''")
            )
        needs_memory_embedding_columns = await connection.run_sync(self._memory_missing_embedding_columns)
        if needs_memory_embedding_columns["embedding"]:
            await connection.execute(text("ALTER TABLE memories ADD COLUMN embedding JSON"))
        if needs_memory_embedding_columns["embedding_model"]:
            await connection.execute(text("ALTER TABLE memories ADD COLUMN embedding_model VARCHAR(255)"))
        needs_memory_visibility_column = await connection.run_sync(
            self._memory_missing_visibility_column
        )
        if needs_memory_visibility_column:
            await connection.execute(
                text(
                    "ALTER TABLE memories ADD COLUMN visibility VARCHAR(24) "
                    "NOT NULL DEFAULT 'private'"
                )
            )
        can_backfill_memory_lifecycle = await connection.run_sync(
            self._memory_supports_lifecycle_backfill
        )
        missing_memory_lifecycle_columns = await connection.run_sync(
            self._memory_missing_lifecycle_columns
        )
        timestamp_type = (
            "TIMESTAMP WITH TIME ZONE"
            if connection.dialect.name == "postgresql"
            else "TIMESTAMP"
        )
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
            "valid_from": timestamp_type,
            "valid_until": timestamp_type,
            "expires_at": timestamp_type,
            "last_confirmed_at": timestamp_type,
            "updated_at": timestamp_type,
        }
        for column_name in missing_memory_lifecycle_columns:
            await connection.execute(
                text(
                    f"ALTER TABLE memories ADD COLUMN {column_name} "
                    f"{lifecycle_column_sql[column_name]}"
                )
            )
        if missing_memory_lifecycle_columns and can_backfill_memory_lifecycle:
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
                        **_legacy_snapshot_record_values(snapshot),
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

    @staticmethod
    def _user_settings_missing_timezone_column(sync_connection) -> bool:
        inspector = inspect(sync_connection)
        tables = set(inspector.get_table_names())
        if "user_settings" not in tables:
            return False
        columns = {column["name"] for column in inspector.get_columns("user_settings")}
        return "timezone_name" not in columns

    @staticmethod
    def _user_settings_missing_profile_column(sync_connection) -> bool:
        inspector = inspect(sync_connection)
        tables = set(inspector.get_table_names())
        if "user_settings" not in tables:
            return False
        columns = {column["name"] for column in inspector.get_columns("user_settings")}
        return "personal_profile_md" not in columns

    @staticmethod
    def _memory_missing_embedding_columns(sync_connection) -> dict[str, bool]:
        inspector = inspect(sync_connection)
        tables = set(inspector.get_table_names())
        if "memories" not in tables:
            return {"embedding": False, "embedding_model": False}
        columns = {column["name"] for column in inspector.get_columns("memories")}
        return {
            "embedding": "embedding" not in columns,
            "embedding_model": "embedding_model" not in columns,
        }

    @staticmethod
    def _memory_missing_visibility_column(sync_connection) -> bool:
        inspector = inspect(sync_connection)
        tables = set(inspector.get_table_names())
        if "memories" not in tables:
            return False
        columns = {column["name"] for column in inspector.get_columns("memories")}
        return "visibility" not in columns

    @staticmethod
    def _memory_missing_lifecycle_columns(sync_connection) -> tuple[str, ...]:
        inspector = inspect(sync_connection)
        tables = set(inspector.get_table_names())
        if "memories" not in tables:
            return ()
        columns = {column["name"] for column in inspector.get_columns("memories")}
        expected = (
            "memory_kind",
            "status",
            "subject_key",
            "predicate",
            "object_text",
            "reinforcement_count",
            "consolidation_count",
            "related_entities",
            "source_memory_ids",
            "supersedes_id",
            "valid_from",
            "valid_until",
            "expires_at",
            "last_confirmed_at",
            "updated_at",
        )
        return tuple(column_name for column_name in expected if column_name not in columns)

    @staticmethod
    def _memory_supports_lifecycle_backfill(sync_connection) -> bool:
        inspector = inspect(sync_connection)
        tables = set(inspector.get_table_names())
        if "memories" not in tables:
            return False
        columns = {column["name"] for column in inspector.get_columns("memories")}
        return {"user_id", "category", "created_at"}.issubset(columns)


def _parse_legacy_response_diagnostic(
    key: str,
    value: str,
    *,
    now: datetime,
):
    from nycti.feedback import LATEST_FEEDBACK_MAX_AGE, ResponseDiagnosticSnapshot

    try:
        payload = json.loads(value)
        if not isinstance(payload, dict):
            return None
        captured_at = datetime.fromisoformat(_required_string(payload, "captured_at"))
        captured_at = _as_utc(captured_at)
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


def _legacy_snapshot_record_values(snapshot) -> dict[str, object]:
    # Reapply current redaction while converting a legacy payload so a manually
    # modified AppState row cannot bypass the structured store's privacy boundary.
    from nycti.feedback import _redacted_snapshot_payload

    return _redacted_snapshot_payload(snapshot)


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


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
