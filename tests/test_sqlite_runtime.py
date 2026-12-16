import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from sqlalchemy import delete, select, text
from sqlalchemy.pool import StaticPool

from nycti.db.models import DailyModelTokenCounter, Memory, UserSettings
from nycti.db.session import Database
from nycti.config import Settings
from nycti.llm.token_quota import DailyTokenQuota, estimate_reservation_tokens
from nycti.reminders.service import ReminderService
from nycti.memory.retriever import MemoryRetriever


class SQLiteRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_in_memory_database_uses_one_connection(self):
        database = Database(Settings(discord_token="fixture", openai_api_key="fixture", database_url="sqlite:///:memory:"))
        try:
            self.assertIsInstance(database.engine.pool, StaticPool)
            async with database.session() as session:
                self.assertEqual(1, await session.scalar(text("SELECT 1")))
        finally:
            await database.engine.dispose()

    async def test_utc_conversion_and_deleted_memory_ids_survive_the_sqlite_schema(self):
        database = Database(Settings(discord_token="fixture", openai_api_key="fixture", database_url="sqlite:///:memory:"))
        self.addAsyncCleanup(database.engine.dispose)
        await database.init_models()
        async with database.session() as db:
            first = Memory(user_id=1, category="preference", summary="old", confidence=1)
            db.add(first)
            await db.flush()
            await db.execute(delete(Memory))
            db.add(Memory(user_id=1, category="preference", summary="new", confidence=1,
                          created_at=datetime(2027, 1, 1, 5, tzinfo=timezone(timedelta(hours=5)))))
            await db.commit()
        async with database.session() as db:
            saved = await db.scalar(select(Memory))
            self.assertGreater(saved.id, first.id)
            self.assertEqual(datetime(2027, 1, 1, tzinfo=timezone.utc), saved.created_at)

    async def test_restart_preserves_quotas_reminders_and_memory_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "original.db"
            config = Settings(discord_token="fixture", openai_api_key="fixture", database_url=f"sqlite:///{source}")
            database = Database(config)
            now = datetime.now(timezone.utc)
            reservation_size = estimate_reservation_tokens([], [], 1)
            try:
                await database.init_models()
                async with database.session() as session:
                    session.add_all([UserSettings(user_id=owner, memory_enabled=owner != 3) for owner in (1, 2, 3)])
                    session.add_all([Memory(user_id=owner, guild_id=guild, category="preference",
                        visibility=scope, summary="fixture keyboard preference", confidence=1,
                        embedding=[1.0, 0.0], tags=[]) for owner, guild, scope in
                        ((1, 10, "private"), (2, 10, "private"), (2, 10, "guild_shared"), (2, 20, "lore"),
                         (3, 10, "guild_shared"), (4, 10, "lore"))])
                    await ReminderService().create_reminder(session, guild_id=10, channel_id=20,
                        user_id=1, source_message_id=None, reminder_text="fixture due reminder", remind_at=now)
                    await session.commit()
                quota = DailyTokenQuota(database, {"fixture-model": reservation_size}, "fallback", now=lambda: now)
                routes = await asyncio.gather(*(quota.route("fixture-model", max_tokens=1) for _ in range(8)))
                active = [route for route in routes if not route.used_fallback]
                self.assertEqual(1, len(active))
            finally:
                await database.engine.dispose()
            database = Database(config)
            try:
                await database.init_models()
                quota = DailyTokenQuota(database, {"fixture-model": reservation_size}, "fallback", now=lambda: now)
                self.assertTrue(all(await asyncio.gather(*(quota.settle(active[0], total_tokens=7) for _ in range(4)))))
                async with database.session() as session:
                    counter = await session.scalar(select(DailyModelTokenCounter))
                    self.assertEqual((7, 0), (counter.consumed_tokens, counter.reserved_tokens))
                    due = await ReminderService().list_due_reminders(session, due_before=now+timedelta(seconds=1))
                    self.assertEqual(1, len(due))
                    self.assertIsNotNone(due[0].remind_at.tzinfo)
                    matches = await MemoryRetriever(config).retrieve(session, requester_user_id=1,
                        guild_id=10, query="keyboard", query_embedding=[1.0, 0.0])
                    self.assertEqual({(1, "private"), (2, "guild_shared")},
                        {(memory.user_id, memory.visibility) for memory in matches})
                    await session.commit()
            finally:
                await database.engine.dispose()

    async def test_file_database_durability_and_serialized_read_modify_write(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Database(Settings(discord_token="fixture", openai_api_key="fixture",
                database_url=f"sqlite:///{directory}/runtime.db"))
            try:
                await database.init_models()
                async with database.engine.begin() as connection:
                    self.assertEqual("wal", await connection.scalar(text("PRAGMA journal_mode")))
                    self.assertEqual(2, await connection.scalar(text("PRAGMA synchronous")))
                    self.assertEqual(1, await connection.scalar(text("PRAGMA foreign_keys")))
                    await connection.execute(text("INSERT INTO app_state(key,value,updated_at) VALUES ('counter','0',CURRENT_TIMESTAMP)"))

                async def increment():
                    async with database.session() as session:
                        value = int(await session.scalar(text("SELECT value FROM app_state WHERE key='counter'")))
                        await asyncio.sleep(0.001)
                        await session.execute(text("UPDATE app_state SET value=:value WHERE key='counter'"), {"value": str(value+1)})
                        await session.commit()

                await asyncio.gather(*(increment() for _ in range(20)))
                async with database.session() as session:
                    self.assertEqual("20", await session.scalar(text("SELECT value FROM app_state WHERE key='counter'")))
                self.assertEqual(1, database.engine.pool.size())
            finally:
                await database.engine.dispose()
