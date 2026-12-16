"""Hybrid recall: the shared access policy, then relevance-gated ranking and diversity caps."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from math import hypot

from sqlalchemy.ext.asyncio import AsyncSession

from nycti.timezones import as_utc
from nycti.config import Settings
from nycti.db.models import Memory
from nycti.memory.filtering import lexical_similarity, mentions_ticker
from nycti.memory.lifecycle import (
    MemoryKind,
    effective_memory_confidence,
    memory_entity_overlap,
    memory_is_recallable,
    memory_kind_value,
    valid_summary_ids,
)
from nycti.memory.queries import MemoryAccess, load_candidates
from nycti.memory.scoring import cosine_similarity
from nycti.memory.visibility import MemoryVisibility, is_member_fact, normalize_visibility_scopes

MIN_LEXICAL_SIGNAL = 0.05
MIN_SEMANTIC_SIGNAL = 0.25
LEXICAL_WEIGHT = 0.28
SEMANTIC_WEIGHT = 0.72
ENTITY_WEIGHT = 0.18
_KIND_CAPS = {
    MemoryKind.SUMMARY.value: 1,
    MemoryKind.WORKING.value: 1,
    MemoryKind.EPISODE.value: 2,
}


class MemoryRetriever:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def retrieve(
        self,
        session: AsyncSession,
        *,
        requester_user_id: int,
        guild_id: int | None,
        query: str,
        query_embedding: list[float] | None = None,
        owner_user_ids: Iterable[int] | None = None,
        visibility_scopes: Iterable[MemoryVisibility | str] | None = None,
        limit: int | None = None,
        include_history: bool = False,
    ) -> list[Memory]:
        """Rank the requester-visible candidates; only selected rows record a retrieval."""
        owners = None if owner_user_ids is None else tuple(dict.fromkeys(int(owner) for owner in owner_user_ids))
        access = MemoryAccess(requester_user_id, guild_id, normalize_visibility_scopes(visibility_scopes), owners)
        _, selected = await self.load_ranked(
            session, access, now=datetime.now(timezone.utc), query=query.strip(), query_embedding=query_embedding,
            limit=limit, include_history=include_history,
        )
        await session.flush()
        return selected

    async def load_ranked(
        self, session: AsyncSession, access: MemoryAccess, *, now: datetime, query: str | None,
        query_embedding: list[float] | None, limit: int | None, include_history: bool,
        related_user_ids: Iterable[int] = (),
    ) -> tuple[list[Memory], list[Memory]]:
        """Load once for both ranking and snapshots. Snapshot-only reads don't record retrievals."""
        memories = await load_candidates(
            session, access, now, include_history=include_history, include_embeddings=bool(query_embedding),
        )
        if query is None:
            return memories, []
        selected = self.rank(
            memories, now=now, query=query, query_embedding=query_embedding, limit=limit,
            related_user_ids=related_user_ids,
        )
        return memories, selected

    def rank(
        self, memories: list[Memory], *, now: datetime, query: str,
        query_embedding: list[float] | None, limit: int | None, related_user_ids: Iterable[int] = (),
    ) -> list[Memory]:
        summaries = valid_summary_ids(memories, now)
        half_life = getattr(self.settings, "memory_confidence_half_life_days", 365)
        query_norm = hypot(*query_embedding) if query_embedding else 0.0
        embedding_model = getattr(self.settings, "openai_embedding_model", None)
        ranked: list[tuple[float, float, Memory]] = []
        for memory in memories:
            # A summary is only as current as all of its sources, whatever its own status.
            if memory_kind_value(memory) == MemoryKind.SUMMARY and memory.id not in summaries:
                continue
            score = 0.0
            if query_norm and (not embedding_model or memory.embedding_model == embedding_model):
                score = cosine_similarity(query_embedding, memory.embedding, left_norm=query_norm)
            relevance = _relevance(query, score, memory)
            if relevance is None:
                continue
            # Priors only order equally relevant rows; history ranks below current facts.
            age_days = max((now - as_utc(memory.created_at)).days, 0)
            prior = (
                max(0.0, 0.12 - age_days * 0.002)
                + (0.08 if memory.category == "preference" else 0.0)
                + effective_memory_confidence(memory, now=now, half_life_days=half_life) * 0.08
                - (0.0 if memory_is_recallable(memory, now=now) else 0.10)
            )
            ranked.append((relevance, prior, memory))
        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        # Reserve a first relevant hit for each named member, never a fact on identity alone.
        named = set(related_user_ids)
        if named:
            first_by_owner: dict[int, Memory] = {}
            for _, _, row in ranked:
                if is_member_fact(row, named):
                    first_by_owner.setdefault(row.user_id, row)
            preferred = set(first_by_owner.values())
            ranked.sort(key=lambda entry: entry[2] not in preferred)
        maximum = self.settings.memory_retrieval_limit
        selected = _select_diverse(ranked, limit=min(max(limit or maximum, 1), maximum))
        for memory in selected:
            memory.times_retrieved += 1
            memory.last_retrieved_at = now
        return selected


def _relevance(query: str, semantic: float, memory: Memory) -> float | None:
    """Weighted mean of the qualifying semantic, lexical and entity signals; None if none qualify."""
    words = [*(memory.tags or ()), memory.category, (memory.predicate or "").replace("_", " ")]
    lexical = lexical_similarity(query, memory.summary, words)
    entity = max(
        memory_entity_overlap(query, memory.related_entities or []), _ticker_interest_relevance(query, memory),
    )
    signals = [
        (value, weight)
        for value, weight, qualifies in (
            (semantic, SEMANTIC_WEIGHT, semantic >= MIN_SEMANTIC_SIGNAL),
            (lexical, LEXICAL_WEIGHT, lexical >= MIN_LEXICAL_SIGNAL),
            (entity, ENTITY_WEIGHT, entity > 0),
        )
        if qualifies
    ]
    if not signals:
        return None
    return sum(value * weight for value, weight in signals) / sum(weight for _, weight in signals)


def _select_diverse(ranked: list[tuple[float, float, Memory]], *, limit: int) -> list[Memory]:
    """Best-first, skipping duplicate facts and capping low-signal kinds."""
    selected: list[Memory] = []
    kind_counts: dict[str, int] = {}
    seen_keys: set[tuple[object, ...]] = set()
    covered: set[int] = set()
    for _, _, memory in ranked:
        kind = memory_kind_value(memory)
        sources = (memory.source_memory_ids or ()) if kind == MemoryKind.SUMMARY else ()
        key = (memory.user_id, memory.visibility, memory.status, memory.summary.casefold())
        if key in seen_keys or memory.id in covered or covered.intersection(sources):
            continue
        if kind_counts.get(kind, 0) >= _KIND_CAPS.get(kind, limit):
            continue
        seen_keys.add(key)
        covered.add(memory.id)
        covered.update(sources)
        selected.append(memory)
        kind_counts[kind] = kind_counts.get(kind, 0) + 1
        if len(selected) >= limit:
            break
    return selected


def _ticker_interest_relevance(query: str, memory: Memory) -> float:
    predicate = str(memory.predicate or "")
    symbol = str(memory.object_text or "").strip()
    return float(
        predicate.startswith("stock_ticker_interest_") and bool(symbol) and mentions_ticker(query, symbol)
    )
