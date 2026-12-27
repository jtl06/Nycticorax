"""Hybrid recall: the shared access policy, then relevance-gated ranking and diversity caps."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timezone
from math import hypot, isfinite
from operator import mul

from sqlalchemy.ext.asyncio import AsyncSession

from nycti.timezones import as_utc
from nycti.config import Settings
from nycti.db.models import Memory
from nycti.memory.filtering import PERSONAL_TICKER
from nycti.memory.filtering import lexical_similarity, mentions_ticker, tokenize
from nycti.memory.lifecycle import MemoryKind, MemoryStatus, covered_ids, effective_memory_confidence, supported_memories
from nycti.memory.queries import MemoryAccess, load_candidates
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
        now: datetime | None = None,
    ) -> list[Memory]:
        """Rank the requester-visible candidates; only selected rows record a retrieval."""
        owners = None if owner_user_ids is None else tuple(dict.fromkeys(int(owner) for owner in owner_user_ids))
        access = MemoryAccess(requester_user_id, guild_id, normalize_visibility_scopes(visibility_scopes), owners)
        _, selected = await self.load_ranked(
            session, access, now=now or datetime.now(timezone.utc), query=query.strip(), query_embedding=query_embedding,
            limit=limit, include_history=include_history,
        )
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
        query_words = Counter(tokenize(query))
        half_life = getattr(self.settings, "memory_confidence_half_life_days", 365)
        query_norm = hypot(*query_embedding) if query_embedding else 0.0
        embedding_model = getattr(self.settings, "openai_embedding_model", None)
        ranked: list[tuple[float, float, Memory]] = []
        for memory in supported_memories(memories, now):
            score = 0.0
            if query_norm and (not embedding_model or memory.embedding_model == embedding_model):
                score = cosine_similarity(query_embedding, memory.embedding, left_norm=query_norm)
            relevance = _relevance(query, query_words, score, memory)
            if relevance is None:
                continue
            # Priors only order equally relevant rows; history ranks below current facts.
            age_days = max((now - as_utc(memory.created_at)).days, 0)
            prior = (
                max(0.0, 0.12 - age_days * 0.002)
                + (0.08 if memory.category == "preference" else 0.0)
                + effective_memory_confidence(memory, now=now, half_life_days=half_life) * 0.08
                - (0.0 if memory.status == MemoryStatus.ACTIVE else 0.10)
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
        if selected:
            await session.flush()
        return memories, selected


def cosine_similarity(
    left: list[float] | None, right: list[float] | None, *, left_norm: float | None = None,
) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    magnitude = (hypot(*left) if left_norm is None else left_norm) * hypot(*right)
    if not magnitude or not isfinite(magnitude):
        return 0.0
    return sum(map(mul, left, right)) / magnitude


def _relevance(query: str, query_words: Counter[str], semantic: float, memory: Memory) -> float | None:
    """Average only qualifying signals. Missing vectors must not penalize lexical matches."""
    predicate = memory.predicate or ""
    words = [*(memory.tags or ()), memory.category or "", predicate.replace("_", " ")]
    lexical = lexical_similarity(query_words, memory.summary, words)
    entities = set(tokenize(" ".join(memory.related_entities or ())))
    entity = len(query_words.keys() & entities) / len(entities) if entities else 0.0
    symbol = (memory.object_text or "").strip()
    if predicate.startswith(PERSONAL_TICKER) and symbol and mentions_ticker(query, symbol):
        entity = 1.0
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
    kind_counts: Counter[str] = Counter()
    seen_keys: set[tuple[object, ...]] = set()
    covered: set[int] = set()
    for _, _, memory in ranked:
        kind = memory.memory_kind
        ids = covered_ids(memory)
        key = (memory.user_id, memory.visibility, memory.status, memory.summary.casefold())
        if key in seen_keys or not covered.isdisjoint(ids):
            continue
        if kind_counts[kind] >= _KIND_CAPS.get(kind, limit):
            continue
        seen_keys.add(key)
        covered.update(ids)
        selected.append(memory)
        kind_counts[kind] += 1
        if len(selected) >= limit:
            break
    return selected
