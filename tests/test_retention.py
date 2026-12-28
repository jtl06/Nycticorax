"""Retention checks exercise actual stored rows, not SQL call shapes."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import delete, select

from db_fakes import DatabaseCase
from nycti.db.models import MarketWatch, Memory, MemorySnapshot, ProcedureMemory, Reminder, SchemaMigration
from nycti.db.session import MEMORY_DATA_MIGRATION
from nycti.memory.retriever import MemoryRetriever
from nycti.memory.service import MemoryService
from nycti.reminders.service import ReminderService
from nycti.retention import RetentionPolicy, run_retention_maintenance

NOW = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)


def _memory(summary, **kwargs):
    return Memory(guild_id=10, user_id=1, summary=summary, category="plan", confidence=0.9,
                  created_at=NOW, updated_at=NOW, **kwargs)


class RetentionMaintenanceTests(DatabaseCase):
    async def _run(self, procedures=None):
        services = SimpleNamespace(
            reminders=ReminderService(),
            memory=MemoryService(None, MemoryRetriever(self.settings), llm_client=None, embedding_model=None),
            procedures=procedures,
        )
        policy = RetentionPolicy(memory_never_retrieved_days=90, memory_stale_retrieved_days=200)
        await run_retention_maintenance(self.database, services=services, policy=policy, now=NOW)

    async def test_daily_cleanup_keeps_pending_reminders_and_recent_memories(self):
        cutoff = NOW - timedelta(days=30)
        async with self.sessions.begin() as session:
            for delivered in (None, cutoff, cutoff - timedelta(seconds=1)):
                session.add(Reminder(channel_id=1, user_id=1, reminder_text="task", remind_at=cutoff, delivered_at=delivered))
            for age, retrieved in ((91, False), (90, False), (201, True), (200, True)):
                then = NOW - timedelta(days=age)
                session.add(_memory(str(age), last_confirmed_at=then, last_retrieved_at=then if retrieved else None,
                                    times_retrieved=int(retrieved)))
            session.add(_memory("Net worth target is private"))
        await self._run()
        async with self.sessions() as session:
            self.assertEqual({None, cutoff}, set(await session.scalars(select(Reminder.delivered_at))))
            self.assertEqual({"90", "200"}, set(await session.scalars(select(Memory.summary))))

    async def test_inactive_skills_expire_even_without_background_learning(self):
        async with self.sessions.begin() as db:
            for key, owner, status, age in (("old", 1, "candidate", 46), ("new", 1, "candidate", 1),
                                             ("active", 1, "validated", 365), ("shared", None, "candidate", 46)):
                db.add(ProcedureMemory(guild_id=1, owner_settings_id=owner, task_key=key, task_pattern=key,
                                       status=status, updated_at=NOW - timedelta(days=age)))
        await self._run()
        async with self.sessions() as db:
            self.assertEqual({"new", "active", "shared"}, set(await db.scalars(select(ProcedureMemory.task_key))))

    async def test_old_alerts_expire_but_open_watches_and_prediction_scores_survive(self):
        async with self.sessions.begin() as db:
            for symbol, kind, status in (("ONE", "price", "hit"), ("TWO", "move", "cancelled"),
                                         ("THREE", "prediction", "miss"), ("FOUR", "price", "open")):
                db.add(MarketWatch(guild_id=1, channel_id=2, user_id=3, kind=kind, symbol=symbol, comparison="above",
                                   target="3", start_day=NOW.date(), through=NOW.date(), status=status,
                                   resolved_at=NOW - timedelta(days=8) if status != "open" else None))
        await self._run()
        async with self.sessions() as db:
            self.assertEqual({"THREE", "FOUR"}, set(await db.scalars(select(MarketWatch.symbol))))

    async def test_scrub_also_deletes_derived_text(self):
        async with self.sessions.begin() as session:
            source = _memory("Net worth target is private")
            safe = _memory("Likes blue")
            session.add_all([source, safe])
            await session.flush()
            session.add(_memory("Derived detail", memory_kind="summary", source_memory_ids=[source.id, safe.id]))
        await self._run()
        async with self.sessions() as session:
            self.assertEqual(["Likes blue"], list(await session.scalars(select(Memory.summary))))

    async def test_expiry_alone_is_committed(self):
        async with self.sessions.begin() as session:
            session.add(_memory("Temporary plan", expires_at=NOW - timedelta(seconds=1)))
        await self._run()
        async with self.sessions() as session:
            self.assertEqual("expired", await session.scalar(select(Memory.status)))

    async def test_upgrade_preserves_private_predicates_and_never_reclassifies_new_rows(self):
        summary = "Include NVDA and MU in future market reports"
        async with self.sessions.begin() as session:
            await session.execute(delete(SchemaMigration).where(SchemaMigration.name == MEMORY_DATA_MIGRATION))
            session.add(MemorySnapshot(
                scope_key="user:1:guild:10", scope_type="user", user_id=1, guild_id=10,
                content_md="- stale private text", source_fingerprint="legacy",
            ))
            session.add(_memory(summary, predicate="private_watchlist", source_excerpt=summary, tags=["market"]))
        await self.database.init_models()
        async with self.sessions.begin() as session:
            self.assertIsNone(await session.scalar(select(MemorySnapshot)))
            session.add(_memory(summary, source_excerpt=summary, tags=["market"]))
        await self.database.init_models()
        await self._run()
        async with self.sessions() as session:
            self.assertEqual(["private", "private"], list(await session.scalars(select(Memory.visibility))))

    async def test_upgrade_never_turns_generic_or_malformed_rows_into_public_tickers(self):
        async with self.sessions.begin() as session:
            await session.execute(delete(SchemaMigration).where(SchemaMigration.name == MEMORY_DATA_MIGRATION))
            session.add(_memory("The group plays chess", visibility="guild_shared"))
            session.add(_memory("Include NVDA and MU in future market reports", visibility="unknown"))
        await self.database.init_models()
        async with self.sessions() as session:
            rows = list(await session.scalars(select(Memory).order_by(Memory.id)))
            self.assertEqual(["guild_shared", "private"], [row.visibility for row in rows])
            self.assertTrue(all(m.status == "active" and m.predicate.startswith("legacy_plan_") for m in rows))

    async def test_failure_propagates_without_commit_or_last_run_update(self):
        async with self.sessions.begin() as session:
            session.add(_memory("Net worth target is private"))
        with self.assertRaisesRegex(RuntimeError, "db down"):
            await self._run(SimpleNamespace(prune=AsyncMock(side_effect=RuntimeError("db down"))))
        async with self.sessions() as session:
            self.assertIsNotNone(await session.scalar(select(Memory.id)))

        from nycti.bot import NyctiBot

        bot = SimpleNamespace(_last_retention_run_at=None, database=None, services=None, settings=None)
        failing = AsyncMock(side_effect=RuntimeError("db down"))
        with patch("nycti.bot.run_retention_maintenance", failing), self.assertRaises(RuntimeError):
            await NyctiBot._run_retention_maintenance(bot, force=True)
        self.assertIsNone(bot._last_retention_run_at)

    async def test_bot_runs_daily_unless_forced_and_records_last_run(self) -> None:
        from nycti.bot import NyctiBot

        bot = SimpleNamespace(_last_retention_run_at=None, database=object(), services=object(), settings=None)
        runner = AsyncMock()
        with patch("nycti.bot.run_retention_maintenance", runner), patch("nycti.bot.datetime") as clock:
            clock.now.return_value = NOW
            await NyctiBot._run_retention_maintenance(bot)
            self.assertEqual(NOW, bot._last_retention_run_at)
            clock.now.return_value = NOW + timedelta(hours=23)
            await NyctiBot._run_retention_maintenance(bot)
            self.assertEqual(1, runner.await_count)
            await NyctiBot._run_retention_maintenance(bot, force=True)
            self.assertEqual(2, runner.await_count)
        self.assertEqual(NOW, runner.await_args_list[0].kwargs["now"])
        self.assertEqual(RetentionPolicy(), runner.await_args_list[0].kwargs["policy"])
