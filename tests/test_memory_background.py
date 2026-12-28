from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import patch

from nycti.memory.background import BackgroundMemoryWriter

JOB: dict[str, Any] = {
    "guild_id": 1, "channel_id": 2, "user_id": 1, "source_message_id": 3,
    "current_message": "I prefer dark mode.", "recent_context": "",
}


class _FakeDatabase:
    def __init__(self) -> None:
        self.active_sessions = 0
        self.commits = 0

    @asynccontextmanager
    async def session(self):  # type: ignore[no-untyped-def]
        self.active_sessions += 1
        try:
            yield SimpleNamespace(commit=self._commit)
        finally:
            self.active_sessions -= 1

    async def _commit(self) -> None:
        self.commits += 1


class _FakeMemoryService:
    """Records each pipeline step; provider steps assert that no session is open."""

    def __init__(
        self, database: _FakeDatabase, *, candidates: tuple[str, ...] = ("Prefers dark mode",),
        opt_out_after_store: bool = False, block: bool = False,
    ) -> None:
        self.database = database
        self.candidates = candidates
        self.opt_out_after_store = opt_out_after_store
        self.enabled = True
        self.embedding_model = "fixture"
        self.extractor = self.consolidation = self
        self.store_users: list[int] = []
        self.consolidate_users: list[int] = []
        self.correction_contexts: list[bool] = []
        self.extraction_calls = self.embedding_calls = self.consolidation_calls = 0
        self.active_extractions = self.max_active_extractions = 0
        self.extraction_started = asyncio.Event()
        self.release_extraction = asyncio.Event()
        if not block:
            self.release_extraction.set()

    def _assert_no_session(self) -> None:
        if self.database.active_sessions:
            raise AssertionError("external provider work ran while a database session was open")

    async def extraction_keys(self, _session: object, **_kwargs: Any) -> tuple[str, ...] | None:
        return () if self.enabled else None

    async def extract_many(self, **kwargs: Any):  # type: ignore[no-untyped-def]
        self._assert_no_session()
        self.extraction_calls += 1
        self.correction_contexts.append(bool(kwargs.get("correction_context")))
        self.active_extractions += 1
        self.max_active_extractions = max(self.max_active_extractions, self.active_extractions)
        self.extraction_started.set()
        try:
            await self.release_extraction.wait()
        finally:
            self.active_extractions -= 1
        return [SimpleNamespace(summary=summary, suggested_visibility="private") for summary in self.candidates], None

    async def store_memory_candidate(self, _session: object, *, user_id: int, candidate, **_kwargs: Any):
        self.store_users.append(user_id)
        if self.opt_out_after_store:
            self.enabled = False
        return SimpleNamespace(id=len(self.store_users), summary=candidate.summary, embedding=None)

    async def embedding_targets(self, _session: object, *, expected, **_kwargs):
        return expected if self.enabled else {}

    async def generate_memory_storage_embeddings(self, summaries: list[str]) -> None:
        self._assert_no_session()
        self.last_batch = summaries
        self.embedding_calls += 1

    async def prepare(self, _session: object, *, user_id: int, **_kwargs: Any) -> object | None:
        self.consolidate_users.append(user_id)
        return object() if self.enabled else None

    async def generate(self, _plan: object) -> tuple[None, None]:
        self._assert_no_session()
        self.consolidation_calls += 1
        return None, None


class BackgroundMemoryWriterTests(unittest.IsolatedAsyncioTestCase):
    def _writer(
        self, *, queue_maxsize: int = 64, **options: Any,
    ) -> tuple[BackgroundMemoryWriter, _FakeMemoryService, _FakeDatabase]:
        database = _FakeDatabase()
        service = _FakeMemoryService(database, **options)
        writer = BackgroundMemoryWriter(
            settings=SimpleNamespace(), database=database, memory_service=service, queue_maxsize=queue_maxsize,
        )
        return writer, service, database

    async def test_one_classification_can_store_multiple_ticker_facts(self) -> None:
        writer, service, _ = self._writer(candidates=("Follows NVDA", "Follows AMD"))
        await writer.run(**{**JOB, "current_message": "I follow NVDA and AMD."})
        self.assertEqual((1, [1, 1]), (service.extraction_calls, service.store_users))
        self.assertEqual((1, ["Follows NVDA", "Follows AMD"]), (service.embedding_calls, service.last_batch))

    async def test_durable_fact_commits_short_sessions_and_releases_locks(self) -> None:
        writer, service, database = self._writer()
        await writer.run(**{**JOB, "current_message": "I prefer dark mode, unlike MemberB."})
        self.assertEqual(([1], [1]), (service.store_users, service.consolidate_users))
        self.assertGreaterEqual(database.commits, 2)
        self.assertEqual(0, database.active_sessions)
        self.assertEqual({}, writer._user_locks)

    async def test_empty_reactions_and_sensitive_content_skip_database_and_model_work(self) -> None:
        writer, service, database = self._writer()
        with patch("nycti.memory.background.asyncio.create_task") as create_task:
            self.assertFalse(writer.schedule(**{**JOB, "current_message": "<:wow:12345>"}))
        create_task.assert_not_called()
        await writer.run(**{**JOB, "current_message": "My secret is hidden."})
        self.assertEqual((0, 0), (service.extraction_calls, database.commits))

    async def test_reported_correction_reaches_the_classifier(self) -> None:
        writer, service, _ = self._writer()
        await writer.run(**{
            **JOB, "current_message": "suxx2succ", "recent_context": "MemberB: What would MemberA say?",
            "correction_context": True,
        })
        self.assertEqual(([True], [1]), (service.correction_contexts, service.store_users))

    async def test_opt_out_before_enrichment_skips_all_later_provider_calls(self) -> None:
        writer, service, _ = self._writer(opt_out_after_store=True)
        await writer.run(**JOB)
        self.assertEqual((0, 0), (service.embedding_calls, service.consolidation_calls))

    async def test_per_user_lock_serializes_and_cleans_up_waiters(self) -> None:
        writer, service, _ = self._writer(block=True)
        first = asyncio.create_task(writer.run(**JOB))
        await service.extraction_started.wait()
        second = asyncio.create_task(writer.run(**JOB))
        await asyncio.sleep(0)  # Run the second task until it waits on the first writer.
        self.assertFalse(second.done())
        self.assertEqual(1, service.extraction_calls)
        self.assertTrue(writer._user_locks[1].locked())
        self.assertEqual([1], list(writer._user_locks))
        service.release_extraction.set()
        await asyncio.gather(first, second)
        self.assertEqual(1, service.max_active_extractions)
        self.assertEqual({}, writer._user_locks)

    async def test_schedule_uses_one_background_worker_and_drains_fifo_queue(self) -> None:
        writer, service, _ = self._writer(queue_maxsize=2, block=True)
        self.assertTrue(writer.schedule(**JOB))
        await service.extraction_started.wait()
        self.assertTrue(writer.schedule(**{**JOB, "source_message_id": 4, "current_message": "I follow NVDA."}))
        self.assertEqual(1, writer.pending_count)
        service.release_extraction.set()
        await asyncio.wait_for(writer.join(), timeout=1)
        await writer.close()
        self.assertEqual((2, 1, 0), (service.extraction_calls, service.max_active_extractions, writer.pending_count))

    async def test_full_queue_drops_new_optional_work_without_blocking_reply(self) -> None:
        writer, service, _ = self._writer(queue_maxsize=1, block=True)
        self.assertTrue(writer.schedule(**JOB))
        self.assertFalse(writer.schedule(**{**JOB, "source_message_id": 4}))
        await service.extraction_started.wait()
        service.release_extraction.set()
        await asyncio.wait_for(writer.join(), timeout=1)
        await writer.close()
        self.assertEqual(1, service.extraction_calls)


if __name__ == "__main__":
    unittest.main()
