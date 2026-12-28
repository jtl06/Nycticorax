from datetime import datetime, timedelta, timezone
import json
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import select

from nycti.config import Settings
from nycti.db.models import AppState, Base
from nycti.db.models import ResponseDiagnosticMessageRecord as Message
from nycti.db.models import ResponseDiagnosticSnapshotRecord as Snapshot
from nycti.db.session import (
    Database, LEGACY_SCHEMA_MIGRATION, MARKET_WATCH_MIGRATION, MEMORY_DATA_MIGRATION, WATCHLIST_SCHEMA_MIGRATION,
    PAGE_WATCH_MIGRATION, PERSONAL_SKILL_MIGRATION,
)


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    def database(self, path=":memory:"):
        db = Database(Settings("fixture", "fixture", f"sqlite:///{path}"))
        self.addAsyncCleanup(db.engine.dispose)
        return db

    async def test_only_generated_ids_use_autoincrement_even_with_table_constraints(self):
        db = self.database()
        await db.init_models()
        async with db.engine.connect() as conn:
            rows = await conn.exec_driver_sql("SELECT name, sql FROM sqlite_master WHERE type = 'table'")
            generated = {row.name for row in rows if "AUTOINCREMENT" in row.sql}
        self.assertEqual({table.name for table in Base.metadata.tables.values() if "id" in table.primary_key}, generated)

    async def test_partial_schema_preserves_data_and_only_backfills_once(self):
        db = self.database()
        async with db.engine.begin() as conn:
            await conn.exec_driver_sql("CREATE TABLE user_settings (id INTEGER PRIMARY KEY, user_id BIGINT)")
            await conn.exec_driver_sql("INSERT INTO user_settings VALUES (1, 42)")
            await conn.exec_driver_sql("""
                CREATE TABLE memories (id INTEGER PRIMARY KEY, user_id BIGINT, category TEXT, created_at DATETIME,
                                       reinforcement_count INTEGER, status TEXT)
            """)
            await conn.exec_driver_sql("INSERT INTO memories VALUES (1, 42, 'lore', '2025-01-01', 7, 'expired')")
        await db.init_models()
        async with db.engine.begin() as conn:
            row = (await conn.exec_driver_sql("SELECT * FROM user_settings")).one()
            self.assertEqual((1, 42, "America/Los_Angeles", "", None), tuple(row))
            row = (await conn.exec_driver_sql("SELECT * FROM memories")).one()
            self.assertEqual(("private", "lore", 7, "expired"),
                             (row.visibility, row.memory_kind, row.reinforcement_count, row.status))
            self.assertEqual((row.created_at,) * 3, (row.valid_from, row.last_confirmed_at, row.updated_at))
            columns = {r.name: r for r in await conn.exec_driver_sql("PRAGMA table_info(memories)")}
            self.assertEqual(("TIMESTAMP", 0), (columns["updated_at"].type, columns["updated_at"].notnull))
            indexes = {r.name for r in await conn.exec_driver_sql("PRAGMA index_list(memories)")}
            self.assertEqual({"ix_memories_owner_lifecycle_key", "ix_memories_lifecycle_expiry"}, indexes)
            await conn.exec_driver_sql("UPDATE memories SET memory_kind='fact', updated_at=NULL")
        await db.init_models()
        async with db.engine.connect() as conn:
            self.assertEqual(("fact", None), (await conn.exec_driver_sql("SELECT memory_kind, updated_at FROM memories")).one())
            self.assertEqual([LEGACY_SCHEMA_MIGRATION, WATCHLIST_SCHEMA_MIGRATION, MEMORY_DATA_MIGRATION,
                              MARKET_WATCH_MIGRATION, PERSONAL_SKILL_MIGRATION, PAGE_WATCH_MIGRATION],
                             list((await conn.exec_driver_sql("SELECT name FROM schema_migrations ORDER BY rowid")).scalars()))

    async def test_existing_methods_remain_shared_after_upgrade_and_restart(self):
        db = self.database()
        async with db.engine.begin() as conn:
            await conn.exec_driver_sql("CREATE TABLE procedure_memories (id INTEGER PRIMARY KEY, status TEXT)")
            await conn.exec_driver_sql("INSERT INTO procedure_memories VALUES (1, 'validated')")
        await db.init_models()
        await db.init_models()
        async with db.engine.connect() as conn:
            row = (await conn.exec_driver_sql("SELECT status, owner_settings_id FROM procedure_memories")).one()
            self.assertEqual(("validated", None), tuple(row))
            self.assertEqual(0, (await conn.exec_driver_sql("SELECT count(*) FROM page_watches")).scalar())

    async def test_file_rollback_leaves_legacy_database_retryable(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db = self.database(f"{folder.name}/legacy.db")
        async with db.engine.begin() as conn:
            await conn.exec_driver_sql("CREATE TABLE user_settings (id INTEGER PRIMARY KEY)")
        with patch("nycti.memory.maintenance.repair_memory_store", side_effect=RuntimeError("stop")):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                await db.init_models()
        async with db.engine.connect() as conn:
            self.assertEqual(["id"], [r.name for r in await conn.exec_driver_sql("PRAGMA table_info(user_settings)")])
            self.assertEqual([], (await conn.exec_driver_sql("PRAGMA table_info(schema_migrations)")).all())
        await db.init_models()

    async def test_diagnostics_conflicts_skip_whole_snapshot_and_keep_existing_payload(self):
        db = self.database()
        now = datetime.now(timezone.utc)
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        common = dict(guild_id=1, channel_id=2, source_user_id=3, source_message_url="fixture", prompt="example",
                      context_lines=[], image_context_lines=[], reply_text="token: should-not-leak")
        async with db.session_factory.begin() as session:
            session.add(Snapshot(**common, source_message_id=10, captured_at=now, expires_at=now + timedelta(days=1)))
            await session.flush()
            session.add(Message(bot_message_id=100, source_message_id=10))
            for source, ids in ((10, [100, 101]), (11, [100, 102]), (12, [103, "103"]), (13, [103, 104]), (14, [True])):
                payload = dict(common, source_message_id=source, bot_message_ids=ids, captured_at=now.isoformat(), prompt="legacy")
                session.add(AppState(key=f"feedback_snapshot:{source}", value=json.dumps(payload)))
        await db.init_models()
        async with db.session() as session:
            self.assertIsNone(await session.scalar(select(AppState)))
            self.assertEqual([(100, 10), (101, 10), (103, 12)], (await session.execute(
                select(Message.bot_message_id, Message.source_message_id).order_by(Message.bot_message_id)
            )).all())
            original, migrated = await session.scalars(select(Snapshot).order_by(Snapshot.source_message_id))
            self.assertEqual(("example", "legacy"), (original.prompt, migrated.prompt))
            self.assertNotIn("should-not-leak", migrated.reply_text)
