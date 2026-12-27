"""Caller-owned transactions. Provider calls never touch a session; writes recheck opt-in."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from datetime import datetime, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import Memory
from nycti.llm.types import EmbeddingResult, MemoryModel
from nycti.memory.consolidation import MemoryConsolidator
from nycti.memory.extractor import MemoryCandidate, MemoryExtractor
from nycti.memory.filtering import RESPONSE_STYLE
from nycti.memory.lifecycle import (
    MAX_RELATED_ENTITIES,
    MemoryKind,
    MemoryOperation,
    MemoryStatus,
    build_memory_retrieval_plan,
    close_memory,
    invalidate_derivatives,
    subject_key,
)
from nycti.memory.maintenance import stale_memories
from nycti.memory.profile import MemoryPreferences, MemoryPromptSettings
from nycti.memory.queries import MemoryAccess, current_values, load_extraction_keys, unexpired, write_targets
from nycti.memory.retriever import MemoryRetriever
from nycti.memory.snapshots import MemorySnapshotBlocks, prompt_snapshot
from nycti.memory.visibility import (
    MemoryVisibility,
    validate_memory_visibility_context,
)
from nycti.memory.watchlists import ActiveMarketWatchlist, resolve_watchlist
from nycti.usage import record_usage
from nycti.timing import elapsed_ms

LOGGER = logging.getLogger(__name__)
DURABLE_MEMORY_RETENTION_MULTIPLIER = 2
_PRIVATE = MemoryVisibility.PRIVATE


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MemoryService(MemoryPreferences):
    def __init__(
        self, extractor: MemoryExtractor, retriever: MemoryRetriever, *,
        llm_client: MemoryModel, embedding_model: str | None,
    ) -> None:
        self.consolidation = MemoryConsolidator(getattr(extractor, "settings", None), llm_client)
        self.extractor = extractor
        self.retriever = retriever
        self.llm_client = llm_client
        self.embedding_model = embedding_model

    async def recall_for_prompt(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, query: str,
        query_embedding: list[float] | None = None, settings: MemoryPromptSettings | None = None,
        limit: int | None = None, include_history: bool = False, now: datetime | None = None,
        timings: dict[str, int] | None = None, related_user_ids: Iterable[int] = (),
    ) -> tuple[MemorySnapshotBlocks, list[Memory]]:
        """Build the stable profile and query-specific hits from one bounded, authorized read."""
        if await self._prompt_settings_for(session, user_id, settings) is None:
            return MemorySnapshotBlocks(), []
        now = now or _now()
        candidates, matches = await self.retriever.load_ranked(
            session, MemoryAccess(user_id, guild_id, require_enabled_requester=True),
            now=now, query=query.strip() or None,
            query_embedding=query_embedding, limit=limit, include_history=include_history,
            related_user_ids=related_user_ids,
        )
        started = time.perf_counter()
        config = getattr(self.extractor, "settings", None)
        blocks = prompt_snapshot(
            candidates, matches=matches, user_id=user_id, guild_id=guild_id, now=now,
            user_max_chars=getattr(config, "memory_user_snapshot_max_chars", 2400),
            guild_max_chars=getattr(config, "memory_guild_snapshot_max_chars", 2200),
        )
        if timings is not None:
            timings["ctx_snapshot_ms"] = elapsed_ms(started)
        return blocks, matches

    async def search_memories(
        self, session: AsyncSession, *, requester_user_id: int, guild_id: int | None, query: str,
        owner_user_ids: Iterable[int] | None = None,
        visibility_scopes: Iterable[MemoryVisibility | str] | None = None,
        query_embedding: list[float] | None = None, limit: int | None = None,
        include_history: bool | None = None, now: datetime | None = None,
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
            visibility_scopes=visibility_scopes, now=now,
        )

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

    async def extraction_keys(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, message: str,
    ) -> tuple[str, ...] | None:
        """Return a few existing attribute names, not values, to link corrections across turns."""
        if not await self.is_enabled(session, user_id):
            return None
        return await load_extraction_keys(session, user_id=user_id, guild_id=guild_id, message=message, now=_now())

    async def store_memory_candidate(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, channel_id: int | None,
        source_message_id: int | None, candidate: MemoryCandidate,
        visibility: MemoryVisibility | str | None = None, candidate_embedding: list[float] | None = None,
    ) -> Memory | None:
        """One scoped lookup and one flush, with no provider work in the transaction."""
        if candidate.is_sensitive() or not await self.is_enabled(session, user_id):
            return None
        now = _now()
        incoming = candidate.as_memory(
            now, user_id=user_id, guild_id=guild_id, channel_id=channel_id,
            source_message_id=source_message_id, visibility=visibility,
        )
        if incoming is None:
            return None
        retract = candidate.operation == MemoryOperation.RETRACT
        current, twin = await write_targets(session, incoming, now, retract=retract)
        row = current if current is not None and not retract and _same_value(current, incoming) else twin
        if current is not None and row is not current:
            await invalidate_derivatives(session, current, now)
            close_memory(current, MemoryStatus.RETRACTED if retract else MemoryStatus.SUPERSEDED, now)
        if retract:
            if current is None:
                return None
            row = current
        elif row is None:
            row = incoming
            row.supersedes_id = current.id if current is not None else None
            row.embedding, row.embedding_model = candidate_embedding, self.embedding_model
            session.add(row)
        else:
            if row is twin:
                # Move a same-summary row to its new key, preserving its vector.
                await invalidate_derivatives(session, row, now)
                row.subject_key, row.predicate = incoming.subject_key, incoming.predicate
                row.object_text = incoming.object_text
                if candidate_embedding and row.embedding is None:
                    row.embedding, row.embedding_model = candidate_embedding, self.embedding_model
            elif incoming.summary and row.summary != incoming.summary:
                await invalidate_derivatives(session, row, now)
                row.summary = incoming.summary
                row.embedding = candidate_embedding
                row.embedding_model = self.embedding_model if candidate_embedding else None
            _reinforce(row, incoming, now)
        await session.flush()
        return row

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
        if memory.memory_kind == MemoryKind.SUMMARY or (memory.predicate in RESPONSE_STYLE and target is not _PRIVATE):
            return None  # Overviews and personal reply settings are private.
        await invalidate_derivatives(session, memory, _now())
        memory.visibility = target.value
        if target is MemoryVisibility.LORE:
            memory.memory_kind = MemoryKind.LORE.value
        memory.subject_key = subject_key(memory)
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

    async def get_active_market_watchlist(
        self, session: AsyncSession, *, user_id: int, guild_id: int | None, now: datetime | None = None,
        settings: MemoryPromptSettings | None = None,
    ) -> ActiveMarketWatchlist:
        current = await self._prompt_settings_for(session, user_id, settings)
        # An explicit list bypasses the authorized fact query. Refresh both consent and the
        # basket together so a saved edit or opt-out wins over any earlier prompt snapshot.
        if current is not None and settings is not None and current.market_watchlist is not None:
            current = await self._prompt_settings_for(session, user_id, None)
        if current is None:
            return ActiveMarketWatchlist()
        return await resolve_watchlist(
            session, user_id=user_id, guild_id=guild_id, explicit=current.market_watchlist, now=now,
        )

    async def prune_stale_memories(
        self, session: AsyncSession, *, now: datetime, never_retrieved_older_than_days: int,
        stale_retrieved_older_than_days: int,
    ) -> int:
        await session.execute(
            update(Memory)
            .where(Memory.status == MemoryStatus.ACTIVE, ~unexpired(now))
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


def _same_value(current: Memory, incoming: Memory) -> bool:
    if current.memory_kind != incoming.memory_kind:
        return False
    old = (current.object_text or current.summary).casefold().split()
    return bool(old and old == (incoming.object_text or incoming.summary).casefold().split())


def _reinforce(row: Memory, incoming: Memory, now: datetime) -> None:
    row.object_text = incoming.object_text or row.object_text
    row.confidence = min(max(row.confidence, incoming.confidence) + 0.04, 1.0)
    row.reinforcement_count = max(row.reinforcement_count or 1, 1) + 1
    row.last_confirmed_at = row.updated_at = now
    row.source_message_id = incoming.source_message_id or row.source_message_id
    row.source_excerpt = None
    if incoming.memory_kind == MemoryKind.WORKING:
        row.expires_at = incoming.expires_at
    row.tags = list(dict.fromkeys([*(row.tags or []), *incoming.tags]))[:5]
    row.related_entities = list(dict.fromkeys(
        [*(row.related_entities or []), *(incoming.related_entities or [])]
    ))[:MAX_RELATED_ENTITIES]
