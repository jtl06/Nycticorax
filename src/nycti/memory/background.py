from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Any, NotRequired, TypedDict, Unpack

from nycti.background_worker import BoundedBackgroundWorker
from nycti.llm.provider_policy import is_transient_provider_error
from nycti.memory.filtering import should_skip_memory_extraction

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


@dataclass(slots=True)
class _UserLockEntry:
    lock: asyncio.Lock
    references: int = 0


class BackgroundMemoryWriter:
    """Serialized per-user memory pipeline.

    Provider calls (extraction, embedding, consolidation) run between short committed
    sessions; each session step re-checks opt-in and row state inside the service.
    """

    def __init__(
        self,
        *,
        settings: Any,
        database: Any,
        memory_service: Any,
        queue_maxsize: int = DEFAULT_MEMORY_QUEUE_MAXSIZE,
    ) -> None:
        self.settings = settings
        self.database = database
        self.memory_service = memory_service
        self._user_locks: dict[int, _UserLockEntry] = {}
        self._jobs = BoundedBackgroundWorker[MemoryWriteJob](
            handler=self._run_job,
            name="nycti-memory-writer",
            maxsize=queue_maxsize,
            logger=LOGGER,
            error_label="Background memory write",
        )

    @property
    def pending_count(self) -> int:
        return self._jobs.pending_count

    def start(self) -> None:
        if self._jobs.start():
            LOGGER.info(
                "Started background memory queue worker model=%s capacity=%s.",
                getattr(self.settings, "openai_memory_model", "(configured service)"),
                self._jobs.queue.maxsize,
            )

    async def close(self) -> None:
        await self._jobs.close()

    async def join(self) -> None:
        await self._jobs.join()

    @staticmethod
    def _skip(job: MemoryWriteJob) -> bool:
        return should_skip_memory_extraction(
            job["current_message"], correction_context=job.get("correction_context", False)
        )[0]

    def schedule(self, **job: Unpack[MemoryWriteJob]) -> bool:
        if self._skip(job):
            return False
        if not self._jobs.submit(job):
            LOGGER.warning(
                "Background memory queue is full; dropping optional memory work for message %s.",
                job["source_message_id"],
            )
            return False
        return True

    async def run(self, **job: Unpack[MemoryWriteJob]) -> None:
        if not self._skip(job):
            await self._run_job(job)

    async def _run_job(self, job: MemoryWriteJob) -> None:
        user_id = job["user_id"]
        entry = self._user_locks.setdefault(user_id, _UserLockEntry(lock=asyncio.Lock()))
        entry.references += 1
        try:
            async with entry.lock:
                await self._write(job)
        except Exception as exc:  # pragma: no cover - defensive background path
            if is_transient_provider_error(exc):
                detail = " ".join(str(exc).split())[:240]
                LOGGER.warning("Memory extraction skipped after transient provider failure: %s", detail)
                return
            LOGGER.exception("Memory extraction failed.")
        finally:
            entry.references -= 1
            if entry.references == 0 and self._user_locks.get(user_id) is entry:
                del self._user_locks[user_id]

    async def _tx(
        self, job: MemoryWriteJob, step: Callable[..., Awaitable[Any]], /, *args: Any,
        usage: Any = None, **kwargs: Any,
    ) -> Any:
        """Run one service step in its own committed session, recording provider usage alongside."""
        from nycti.usage import record_usage

        async with self.database.session() as session:
            if usage is not None:
                await record_usage(
                    session, usage=usage.usage, guild_id=job["guild_id"],
                    channel_id=job["channel_id"], user_id=job["user_id"],
                )
            result = await step(session, *args, **kwargs)
            await session.commit()
            return result

    async def _store_all(
        self, session: Any, job: MemoryWriteJob, candidates: list[Any],
    ) -> tuple[int, dict[int, str]]:
        stored = 0
        pending: dict[int, str] = {}
        for candidate in candidates:
            memory = await self.memory_service.store_memory_candidate(
                session,
                user_id=job["user_id"],
                guild_id=job["guild_id"],
                channel_id=job["channel_id"],
                source_message_id=job["source_message_id"],
                candidate=candidate,
            )
            if memory is not None:
                stored += 1
                if candidate.summary.strip() and memory.embedding is None:
                    pending[int(memory.id)] = candidate.summary
        return stored, pending

    async def _write(self, job: MemoryWriteJob) -> None:
        service, user_id, guild_id = self.memory_service, job["user_id"], job["guild_id"]
        correction = job.get("correction_context", False)
        keys = await self._tx(
            job, service.extraction_keys, user_id=user_id, guild_id=guild_id, message=job["current_message"],
        )
        if keys is None:
            return
        candidates, extraction = await service.generate_memory_candidates(
            current_message=job["current_message"],
            recent_context=job["recent_context"],
            correction_context=correction, known_keys=keys,
        )
        stored, pending = await self._tx(job, self._store_all, job, candidates, usage=extraction)
        embedded = 0
        if pending and service.embedding_model:
            targets = await self._tx(job, service.embedding_targets, user_id=user_id, expected=pending)
            if targets:
                batch = await service.generate_memory_storage_embeddings(list(targets.values()))
                if batch is not None:
                    embedded = await self._tx(
                        job, service.attach_memory_embeddings, user_id=user_id, targets=targets,
                        embeddings=batch.embeddings, usage=batch,
                    )

        consolidated = False
        if stored:
            plan = await self._tx(
                job, service.consolidation.prepare,
                user_id=user_id, guild_id=guild_id, now=datetime.now(timezone.utc),
            )
            if plan is not None:
                decision, result = await service.consolidation.generate(plan)
                if result is not None:
                    summary = await self._tx(
                        job, service.consolidation.apply, plan=plan, decision=decision, usage=result,
                    )
                    consolidated = summary is not None

        LOGGER.info(
            "Memory outcome message=%s correction=%s candidates=%s stored=%s embedded=%s "
            "consolidation_applied=%s.",
            job["source_message_id"],
            correction,
            len(candidates),
            stored,
            embedded,
            consolidated,
        )
