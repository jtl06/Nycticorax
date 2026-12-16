"""Memory lifecycle service: opt-in settings, recall, writes and prompt snapshots.

Every method takes the caller's session and only flushes; callers own commit boundaries.
Provider calls (``generate_*``) never touch a session, and every write re-checks opt-in
and row state so work planned in one transaction cannot apply stale decisions in another.
Recall and prompt snapshots re-check every owner's opt-in in SQL on each read.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import Memory
from nycti.llm.types import EmbeddingResult, LLMResult, MemoryModel
from nycti.memory.consolidation import MemoryConsolidator
from nycti.memory.extractor import MemoryCandidate, MemoryExtractor
from nycti.memory.lifecycle import (
    ACTIVE_MEMORY_STATUS,
    MemoryKind,
    MemoryOperation,
    MemoryStatus,
    build_memory_retrieval_plan,
    build_subject_key,
    coerce_enum,
)
from nycti.memory.maintenance import stale_memories
from nycti.memory.profile import MemoryPreferences, MemoryPromptSettings
from nycti.memory.queries import MemoryAccess, current_values, load_extraction_keys, unexpired
from nycti.memory.retriever import MemoryRetriever
from nycti.memory.snapshots import MemorySnapshotBlocks, prompt_snapshot
from nycti.memory.visibility import (
    MemoryVisibility,
    validate_memory_visibility_context,
)
from nycti.memory.watchlists import ActiveMarketWatchlist, resolve_watchlist
from nycti.memory.writes import (
    admit_memory_candidate,
    apply_memory_write,
    decide_memory_write,
    invalidate_derivatives,
    is_sensitive_candidate,
    load_write_targets,
)
from nycti.usage import record_usage
from nycti.timing import elapsed_ms

LOGGER = logging.getLogger(__name__)
DURABLE_MEMORY_RETENTION_MULTIPLIER = 2
_PRIVATE = MemoryVisibility.PRIVATE


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MemoryService(MemoryPreferences):
    def __init__(
        self,
        extractor: MemoryExtractor,
        retriever: MemoryRetriever,
        *,
        llm_client: MemoryModel,
        embedding_model: str | None,
    ) -> None:
        self.consolidation = MemoryConsolidator(getattr(extractor, "settings", None), llm_client)
        self.extractor = extractor
        self.retriever = retriever
        self.llm_client = llm_client
        self.embedding_model = embedding_model

    def _setting(self, name: str, default: Any) -> Any:
        value = getattr(getattr(self.extractor, "settings", None), name, None)
        return default if value is None else value

    # -- hybrid recall -------------------------------------------------------------------

    async def recall_for_prompt(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, query: str,
        query_embedding: list[float] | None = None, settings: MemoryPromptSettings | None = None,
        limit: int | None = None, include_history: bool = False, now: datetime | None = None,
        timings: dict[str, int] | None = None, related_user_ids: Iterable[int] = (),
    ) -> tuple[MemorySnapshotBlocks, list[Memory]]:
        """Build the stable profile and query-specific hits from one bounded, authorized read."""
        settings = await self._enabled_prompt_settings(session, user_id, settings)
        if settings is None:
            return MemorySnapshotBlocks(), []
        now = now or _now()
        candidates, matches = await self.retriever.load_ranked(
            session, MemoryAccess(user_id, guild_id), now=now, query=query.strip() or None,
            query_embedding=query_embedding, limit=limit, include_history=include_history,
            related_user_ids=related_user_ids,
        )
        if matches:
            await session.flush()

        # Give exact matches precedence. Removing a source also excludes its derived overview.
        started = time.perf_counter()
        covered = {row.id for row in matches}
        for row in matches:
            if row.memory_kind == MemoryKind.SUMMARY:
                covered.update(row.source_memory_ids or ())
        blocks = prompt_snapshot(
            [row for row in candidates if row.id not in covered], user_id=user_id, guild_id=guild_id, now=now,
            user_max_chars=self._setting("memory_user_snapshot_max_chars", 2400),
            guild_max_chars=self._setting("memory_guild_snapshot_max_chars", 2200),
        )
        if timings is not None:
            timings["ctx_snapshot_ms"] = elapsed_ms(started)
        return blocks, matches

    async def search_memories(
        self, session: AsyncSession, *, requester_user_id: int, guild_id: int | None, query: str,
        owner_user_ids: Iterable[int] | None = None,
        visibility_scopes: Iterable[MemoryVisibility | str] | None = None,
        query_embedding: list[float] | None = None, limit: int | None = None,
        include_history: bool | None = None,
    ) -> list[Memory]:
        """Search memories visible to a requester; suitable for a model-callable read tool."""
        query = query.strip()
        if not await self.is_enabled(session, requester_user_id) or not query:
            return []
        if include_history is None:
            include_history = build_memory_retrieval_plan(
                query, maximum=self.retriever.settings.memory_retrieval_limit,
            ).include_history
        return await self.retriever.retrieve(
            session, owner_user_ids=owner_user_ids, requester_user_id=requester_user_id, guild_id=guild_id, query=query,
            query_embedding=query_embedding, limit=limit, include_history=include_history,
            visibility_scopes=visibility_scopes,
        )

    # -- embeddings (optional; lexical recall works without them) -------------------------

    async def generate_retrieval_query_embedding(self, *, query: str) -> EmbeddingResult | None:
        return await self._embed(query.strip(), feature="memory_retrieve_embed")

    async def generate_memory_storage_embeddings(self, summaries: list[str]) -> EmbeddingResult | None:
        return await self._embed(summaries, feature="memory_store_embed")

    async def _embed(self, text: str | list[str], *, feature: str) -> EmbeddingResult | None:
        if not self.embedding_model or not text:
            return None
        try:
            return await self.llm_client.create_embedding(model=self.embedding_model, feature=feature, text=text)
        except Exception:  # pragma: no cover - defensive provider fallback
            LOGGER.exception("Embedding failed for %s; continuing without an embedding.", feature)
            return None

    @staticmethod
    async def record_retrieval_query_embedding_usage(
        session: AsyncSession, *, guild_id: int | None, usage_user_id: int | None,
        embedding_result: EmbeddingResult,
    ) -> None:
        await record_usage(
            session, usage=embedding_result.usage, guild_id=guild_id, channel_id=None, user_id=usage_user_id,
        )

    async def embedding_targets(
        self, session: AsyncSession, *, user_id: int, expected: dict[int, str],
    ) -> dict[int, str]:
        """Recheck the owner, exact text and open validity window before sending a batch."""
        rows = await session.execute(current_values(_now(), Memory.id, Memory.summary, Memory.embedding).where(
            Memory.id.in_(expected), Memory.user_id == user_id,
        ))
        # Both SQL NULL and a JSON null represent a missing vector.
        return {key: summary for key, summary, vector in rows if vector is None and expected[key] == summary}

    async def attach_memory_embeddings(
        self, session: AsyncSession, *, user_id: int, targets: dict[int, str], embeddings: list[list[float]],
    ) -> int:
        """After external I/O discard changed rows without shifting their vectors onto a neighbor."""
        if len(targets) != len(embeddings):
            return 0
        current = await self.embedding_targets(session, user_id=user_id, expected=targets)
        updates = [
            {"id": key, "embedding": vector, "embedding_model": self.embedding_model}
            for key, vector in zip(targets, embeddings, strict=True) if key in current
        ]
        if updates:
            await session.execute(update(Memory), updates)
        return len(updates)

    # -- writes ----------------------------------------------------------------------------

    async def extraction_keys(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, message: str,
    ) -> tuple[str, ...] | None:
        """Return a few existing attribute names, not values, to link corrections across turns."""
        if not await self.is_enabled(session, user_id):
            return None
        return await load_extraction_keys(session, user_id=user_id, guild_id=guild_id, message=message, now=_now())

    async def generate_memory_candidates(
        self, *, current_message: str, recent_context: str, correction_context: bool = False,
        known_keys: tuple[str, ...] = (),
    ) -> tuple[list[MemoryCandidate], LLMResult | None]:
        """Classify one message into one or more independently keyed facts."""
        return await self.extractor.extract_many(
            current_message=current_message, recent_context=recent_context,
            correction_context=correction_context, known_keys=known_keys,
        )

    async def store_memory_candidate(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, channel_id: int | None,
        source_message_id: int | None, candidate: MemoryCandidate,
        visibility: MemoryVisibility | str | None = None, candidate_embedding: list[float] | None = None,
    ) -> Memory | None:
        """Persist an already classified candidate without external provider calls.

        Sensitivity gate, then the per-write opt-in re-check,
        then pure admission and policy (``memory.writes``) around a scoped lookup.
        """
        if is_sensitive_candidate(candidate) or not await self.is_enabled(session, user_id):
            return None
        write = admit_memory_candidate(
            candidate, user_id=user_id, guild_id=guild_id, channel_id=channel_id,
            source_message_id=source_message_id, visibility=visibility,
        )
        now = _now()
        if write.kind is MemoryKind.WORKING and write.operation is MemoryOperation.UPSERT and write.expires_at(now) is None:
            return None
        current, twin = await load_write_targets(session, write, now=now)
        return await apply_memory_write(
            session, write, decide_memory_write(write, current=current, twin=twin), now=now,
            embedding=candidate_embedding, embedding_model=self.embedding_model,
        )

    async def set_memory_visibility(
        self, session: AsyncSession, *, requester_user_id: int, memory_id: int,
        visibility: MemoryVisibility | str, guild_id: int | None,
    ) -> Memory | None:
        """Apply an owner-only visibility change after an outer confirmation boundary."""
        memory = await session.get(Memory, memory_id)
        if memory is None or memory.user_id != requester_user_id:
            return None
        target = validate_memory_visibility_context(visibility, guild_id=memory.guild_id)
        if target is not _PRIVATE and (guild_id is None or memory.guild_id != guild_id):
            return None
        if memory.visibility == target:
            return memory
        if memory.memory_kind == MemoryKind.SUMMARY:
            return None  # A derived private overview is not independently shareable.
        await invalidate_derivatives(session, memory, _now())
        memory.visibility = target.value
        kind = coerce_enum(MemoryKind, memory.memory_kind, MemoryKind.FACT)
        if target is MemoryVisibility.LORE:
            kind = MemoryKind.LORE
            memory.memory_kind = kind.value
        memory.subject_key = build_subject_key(
            user_id=memory.user_id, guild_id=memory.guild_id, kind=kind, visibility=target.value,
        )
        memory.updated_at = _now()
        await session.flush()
        return memory

    async def list_memories(self, session: AsyncSession, user_id: int, limit: int = 10) -> list[Memory]:
        stmt = select(Memory).where(Memory.user_id == user_id).order_by(Memory.created_at.desc()).limit(limit)
        return list((await session.scalars(stmt)).all())

    async def delete_memory(self, session: AsyncSession, user_id: int, memory_id: int) -> bool:
        memory = await session.get(Memory, memory_id)
        if memory is None or memory.user_id != user_id:
            return False
        await invalidate_derivatives(session, memory, _now(), forget=True)
        await session.delete(memory)
        await session.flush()
        return True

    # -- typed watchlist ---------------------------------------------------

    async def get_active_market_watchlist(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, now: datetime | None = None,
        settings: MemoryPromptSettings | None = None,
    ) -> ActiveMarketWatchlist:
        settings = await self._enabled_prompt_settings(session, user_id, settings)
        if settings is None:
            return ActiveMarketWatchlist()
        return await resolve_watchlist(
            session, user_id=user_id, guild_id=guild_id, explicit=settings.market_watchlist, now=now,
        )

    # -- retention ---------------------------------------------------------------------------

    async def prune_stale_memories(
        self, session: AsyncSession, *, now: datetime, never_retrieved_older_than_days: int,
        stale_retrieved_older_than_days: int,
    ) -> int:
        await session.execute(
            update(Memory)
            .where(Memory.status == ACTIVE_MEMORY_STATUS, ~unexpired(now))
            .values(status=MemoryStatus.EXPIRED.value, updated_at=now)
        )
        result = await session.execute(delete(Memory).where(stale_memories(
            now, durable_multiplier=DURABLE_MEMORY_RETENTION_MULTIPLIER,
            never_retrieved_days=never_retrieved_older_than_days,
            stale_retrieved_days=stale_retrieved_older_than_days,
        )))
        return int(getattr(result, "rowcount", 0) or 0)

    @staticmethod
    def format_memory_list(memories: list[Memory]) -> str:
        if not memories:
            return "No stored memories yet."
        lines = []
        for memory in memories:
            summary = memory.summary if len(memory.summary) <= 110 else f"{memory.summary[:107]}..."
            lines.append(
                f"`{memory.id}` [{memory.memory_kind}; {memory.status}; {memory.visibility}] {summary} "
                f"(confidence {memory.confidence:.2f})"
            )
        return "\n".join(lines)
