from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import logging
from typing import TYPE_CHECKING, NotRequired, TypedDict, Unpack
from weakref import WeakValueDictionary


from nycti.background_worker import BoundedBackgroundWorker
from nycti.llm.provider_policy import is_transient_provider_error
from nycti.memory.filtering import eligible_memory_text
from nycti.memory.visibility import MemoryVisibility
from nycti.usage import record_usage

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from nycti.config import Settings
    from nycti.db.session import Database
    from nycti.llm.types import EmbeddingResult, LLMResult
    from nycti.memory.service import MemoryService

LOGGER = logging.getLogger(__name__)
DEFAULT_MEMORY_QUEUE_MAXSIZE = 64


class MemoryWriteJob(TypedDict):
    guild_id: int | None
    channel_id: int | None
    user_id: int
    source_message_id: int | None
    current_message: str
    recent_context: str
    correction_context: NotRequired[bool]
    public_source: NotRequired[bool]


class BackgroundMemoryWriter:
    """Serialize writes per author. No database session spans a provider call."""

    def __init__(
        self, *, settings: Settings, database: Database, memory_service: MemoryService,
        queue_maxsize: int = DEFAULT_MEMORY_QUEUE_MAXSIZE,
    ) -> None:
        self.settings = settings
        self.database = database
        self.memory_service = memory_service
        self._user_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self._jobs = BoundedBackgroundWorker[MemoryWriteJob](
            handler=self._run_job, name="nycti-memory-writer", maxsize=queue_maxsize,
            logger=LOGGER, error_label="Background memory write",
        )

    @property
    def pending_count(self) -> int:
        return self._jobs.pending_count

    def start(self) -> None:
        if self._jobs.start():
            LOGGER.info(
                "Started background memory queue worker model=%s capacity=%s.",
                getattr(self.settings, "memory_model", "(configured service)"),
                self._jobs.queue.maxsize,
            )

    async def close(self) -> None:
        await self._jobs.close()

    async def join(self) -> None:
        await self._jobs.join()

    def schedule(self, **job: Unpack[MemoryWriteJob]) -> bool:
        if not eligible_memory_text(job["current_message"]):
            return False
        if not self._jobs.submit(job):
            LOGGER.warning(
                "Background memory queue is full; dropping optional memory work for message %s.",
                job["source_message_id"],
            )
            return False
        return True

    async def run(self, **job: Unpack[MemoryWriteJob]) -> None:
        if eligible_memory_text(job["current_message"]):
            await self._run_job(job)

    async def _run_job(self, job: MemoryWriteJob) -> None:
        user_id = job["user_id"]
        # Holders and waiters keep the lock alive; an idle user needs no permanent entry.
        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        try:
            async with lock:
                await self._write(job)
        except Exception as exc:  # pragma: no cover - defensive background path
            if is_transient_provider_error(exc):
                detail = " ".join(str(exc).split())[:240]
                LOGGER.warning("Memory extraction skipped after transient provider failure: %s", detail)
                return
            LOGGER.exception("Memory extraction failed.")

    @asynccontextmanager
    async def _transaction(
        self, job: MemoryWriteJob, result: LLMResult | EmbeddingResult | None = None,
    ) -> AsyncIterator[AsyncSession]:
        async with self.database.session() as session:
            if result is not None:
                await record_usage(
                    session, usage=result.usage, guild_id=job["guild_id"],
                    channel_id=job["channel_id"], user_id=job["user_id"],
                )
            yield session
            await session.commit()

    async def _write(self, job: MemoryWriteJob) -> None:
        service, user_id, guild_id = self.memory_service, job["user_id"], job["guild_id"]
        correction = job.get("correction_context", False)
        async with self._transaction(job) as session:
            keys = await service.extraction_keys(
                session, user_id=user_id, guild_id=guild_id, message=job["current_message"],
            )
        if keys is None:
            return
        candidates, extraction = await service.extractor.extract_many(
            current_message=job["current_message"], recent_context=job["recent_context"],
            correction_context=correction, known_keys=keys,
        )
        stored = embedded = 0
        pending: dict[int, str] = {}
        async with self._transaction(job, extraction) as session:
            for candidate in candidates:
                if candidate.suggested_visibility != MemoryVisibility.PRIVATE and not job.get("public_source"):
                    continue
                row = await service.store_memory_candidate(
                    session, user_id=user_id, guild_id=guild_id, channel_id=job["channel_id"],
                    source_message_id=job["source_message_id"], candidate=candidate,
                )
                if row is not None:
                    stored += 1
                    if candidate.summary.strip() and row.embedding is None:
                        pending[row.id] = row.summary

        if pending and service.embedding_model:
            async with self._transaction(job) as session:
                targets = await service.embedding_targets(session, user_id=user_id, expected=pending)
            if targets and (batch := await service.generate_memory_storage_embeddings(list(targets.values()))):
                async with self._transaction(job, batch) as session:
                    embedded = await service.attach_memory_embeddings(
                        session, user_id=user_id, targets=targets, embeddings=batch.embeddings,
                    )

        consolidated = False
        if stored:
            async with self._transaction(job) as session:
                plan = await service.consolidation.prepare(
                    session, user_id=user_id, guild_id=guild_id, now=datetime.now(timezone.utc),
                )
            if plan is not None:
                decision, result = await service.consolidation.generate(plan)
                if result is not None:
                    async with self._transaction(job, result) as session:
                        summary = await service.consolidation.apply(session, plan=plan, decision=decision)
                        consolidated = summary is not None

        LOGGER.info(
            "Memory outcome message=%s model=%s correction=%s candidates=%s stored=%s embedded=%s consolidation_applied=%s.",
            job["source_message_id"], extraction.usage.model if extraction else "none",
            correction, len(candidates), stored, embedded, consolidated,
        )
