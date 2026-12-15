from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import math
from types import SimpleNamespace
from typing import Any, cast
import unittest

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from nycti.config import Settings
from nycti.db.models import Base, Memory
from nycti.memory.retriever import MemoryRetriever
from nycti.memory.scoring import cosine_similarity


class _ScalarResult:
    def __init__(self, memories: list[Memory]) -> None:
        self.memories = memories

    def all(self) -> list[Memory]:
        return self.memories


class _MemorySession:
    def __init__(self, memories: list[Memory]) -> None:
        self.memories = memories

    async def scalars(self, statement: object) -> _ScalarResult:
        return _ScalarResult(self.memories)


def _memory(
    summary: str,
    *,
    user_id: int = 123,
    guild_id: int | None = 456,
    visibility: str = "private",
    category: str = "project",
    confidence: float = 1.0,
    tags: list[str] | None = None,
    embedding: list[float] | None = None,
    **extra: object,
) -> Memory:
    return cast(
        Memory,
        SimpleNamespace(
            user_id=user_id,
            guild_id=guild_id,
            visibility=visibility,
            summary=summary,
            category=category,
            confidence=confidence,
            tags=tags or [],
            embedding=embedding,
            created_at=datetime.now(timezone.utc),
            times_retrieved=0,
            last_retrieved_at=None,
            **extra,
        ),
    )


def _retriever(*, limit: int = 4) -> MemoryRetriever:
    settings = cast(Settings, SimpleNamespace(memory_retrieval_limit=limit))
    return MemoryRetriever(settings)


def _embedding_with_cosine(similarity: float) -> list[float]:
    return [similarity, math.sqrt(1.0 - (similarity * similarity))]


def _tea_preference(**overrides: Any) -> Memory:
    return _memory(
        "Prefers tea with oat milk",
        category="preference",
        confidence=1.0,
        tags=["beverages"],
        **overrides,
    )


_KEYBOARD_QUERY = "What keyboard do I use?"
_OWNER_SCOPE: dict[str, object] = {"owner_user_ids": (123,)}


@dataclass(frozen=True)
class _RetrievalCase:
    name: str
    # Builds fresh named memories for each row; list order is the session order.
    build: Callable[[], dict[str, Memory]]
    query: str
    expected: tuple[str, ...]
    limit: int = 4
    kwargs: dict[str, object] = field(default_factory=dict)
    not_retrieved: tuple[str, ...] = ()
    retrieved_once: tuple[str, ...] = ()
    never_retrieved_at: tuple[str, ...] = ()


def _relevant_old_project() -> Memory:
    memory = _memory(
        "Uses a split ergonomic input device at the workstation",
        category="project",
        confidence=0.2,
        tags=["hardware"],
        embedding=_embedding_with_cosine(0.45),
    )
    memory.created_at = datetime.now(timezone.utc) - timedelta(days=365)
    return memory


VISIBILITY_CASES = (
    _RetrievalCase(
        "private_memory_visible_only_to_owner",
        lambda: {
            "own_private": _memory("Own keyboard preference"),
            "other_private": _memory("Other keyboard preference", user_id=999),
        },
        query="keyboard preference",
        expected=("own_private",),
        not_retrieved=("other_private",),
    ),
    _RetrievalCase(
        "guild_shared_and_lore_visible_only_in_their_guild",
        lambda: {
            "guild_shared": _memory(
                "Shared keyboard recommendation", user_id=999, visibility="guild_shared"
            ),
            "lore": _memory("Keyboard tournament server lore", user_id=888, visibility="lore"),
            "wrong_guild": _memory(
                "Other guild keyboard recommendation",
                user_id=777,
                guild_id=654,
                visibility="guild_shared",
            ),
        },
        query="keyboard",
        expected=("guild_shared", "lore"),
        not_retrieved=("wrong_guild",),
    ),
    _RetrievalCase(
        "visibility_scope_filter_only_narrows_access",
        lambda: {
            "own_private": _memory("Private keyboard preference"),
            "guild_shared": _memory(
                "Shared keyboard preference", user_id=999, visibility="guild_shared"
            ),
        },
        query="keyboard preference",
        kwargs={"visibility_scopes": ("guild_shared",)},
        expected=("guild_shared",),
        not_retrieved=("own_private",),
    ),
)

RANKING_CASES = (
    _RetrievalCase(
        "priors_cannot_qualify_without_query_relevance",
        lambda: {"unrelated_preference": _tea_preference()},
        query=_KEYBOARD_QUERY,
        kwargs={**_OWNER_SCOPE, "query_embedding": None},
        expected=(),
        not_retrieved=("unrelated_preference",),
        never_retrieved_at=("unrelated_preference",),
    ),
    _RetrievalCase(
        "priors_cannot_qualify_weak_positive_semantic_match",
        lambda: {"weak_semantic_decoy": _tea_preference(embedding=[0.1, 0.995])},
        query=_KEYBOARD_QUERY,
        kwargs={**_OWNER_SCOPE, "query_embedding": [1.0, 0.0]},
        expected=(),
        not_retrieved=("weak_semantic_decoy",),
        never_retrieved_at=("weak_semantic_decoy",),
    ),
    _RetrievalCase(
        "semantic_memory_beats_unrelated_high_bonus_preference",
        lambda: {
            "unrelated_preference": _tea_preference(embedding=[0.0, 1.0]),
            "semantic_match": _memory(
                "Uses a split ergonomic input device at the workstation",
                confidence=0.8,
                tags=["hardware"],
                embedding=[1.0, 0.0],
            ),
        },
        query=_KEYBOARD_QUERY,
        limit=1,
        kwargs={**_OWNER_SCOPE, "query_embedding": [1.0, 0.0]},
        expected=("semantic_match",),
        not_retrieved=("unrelated_preference",),
        retrieved_once=("semantic_match",),
    ),
    _RetrievalCase(
        "relevance_outranks_recency_category_and_confidence_priors",
        lambda: {
            "decoy_preference": _tea_preference(embedding=_embedding_with_cosine(0.30)),
            "relevant_project": _relevant_old_project(),
        },
        query=_KEYBOARD_QUERY,
        limit=1,
        kwargs={**_OWNER_SCOPE, "query_embedding": [1.0, 0.0]},
        expected=("relevant_project",),
        not_retrieved=("decoy_preference",),
        retrieved_once=("relevant_project",),
    ),
    _RetrievalCase(
        "lexical_retrieval_available_without_embedding",
        lambda: {
            "lexical_match": _memory(
                "Uses a mechanical keyboard at work", category="preference", tags=["hardware"]
            )
        },
        query=_KEYBOARD_QUERY,
        kwargs={**_OWNER_SCOPE, "query_embedding": None},
        expected=("lexical_match",),
        retrieved_once=("lexical_match",),
    ),
    _RetrievalCase(
        "exact_ticker_match_retrieves_short_symbol_without_embedding",
        lambda: {
            "ticker_interest": _memory(
                "Follows MU as a stock ticker of interest",
                category="preference",
                tags=["stock", "ticker", "watchlist", "mu"],
                predicate="stock_ticker_interest_mu",
                object_text="MU",
            )
        },
        query="MU?",
        kwargs={**_OWNER_SCOPE, "query_embedding": None},
        expected=("ticker_interest",),
    ),
)


def _sqlite_memory(summary: str, **fields: Any) -> Memory:
    values: dict[str, Any] = {"guild_id": 456, "user_id": 123, "confidence": 0.9}
    values.update(fields)
    return Memory(summary=summary, **values)


def _timestamp_rows() -> list[Memory]:
    return [
        _sqlite_memory(
            "Uses a mechanical keyboard",
            category="preference",
            tags=["keyboard"],
            created_at=datetime.now(timezone.utc),
        )
    ]


def _starvation_rows() -> list[Memory]:
    now = datetime.now(timezone.utc)
    return [
        _sqlite_memory(
            "Uses a mechanical keyboard",
            visibility="private",
            category="preference",
            tags=["keyboard"],
            created_at=now - timedelta(days=1),
        ),
        *(
            _sqlite_memory(
                f"Newer unrelated tea note {index}",
                user_id=999,
                visibility="guild_shared",
                category="project",
                tags=["beverage"],
                created_at=now + timedelta(microseconds=index),
            )
            for index in range(126)
        ),
    ]


def _expanded_pool_rows() -> list[Memory]:
    now = datetime.now(timezone.utc)
    return [
        _sqlite_memory(
            "Collects vintage synthesizers",
            visibility="private",
            category="preference",
            tags=["synthesizer"],
            created_at=now - timedelta(days=365),
        ),
        *(
            _sqlite_memory(
                f"Unrelated recent project {index}",
                visibility="private",
                category="project",
                tags=["project"],
                created_at=now + timedelta(microseconds=index),
            )
            for index in range(180)
        ),
    ]


# (case name, row builder, retrieval limit, query, extra kwargs, expected summary)
SQLITE_CASES: tuple[tuple[str, Callable[[], list[Memory]], int, str, dict[str, object], str], ...] = (
    (
        "normalizes_timestamp_reloaded_from_sqlite",
        _timestamp_rows,
        4,
        "mechanical keyboard",
        {"owner_user_ids": (123,)},
        "Uses a mechanical keyboard",
    ),
    (
        "private_candidate_not_starved_by_newer_guild_candidates",
        _starvation_rows,
        1,
        "mechanical keyboard",
        {},
        "Uses a mechanical keyboard",
    ),
    (
        "relevant_older_private_memory_inside_expanded_candidate_pool",
        _expanded_pool_rows,
        1,
        "vintage synthesizer collection",
        {},
        "Collects vintage synthesizers",
    ),
)


class MemoryRetrieverTests(unittest.TestCase):
    def test_cosine_similarity_prefers_aligned_vectors(self) -> None:
        high = cosine_similarity([1.0, 0.0], [1.0, 0.0])
        low = cosine_similarity([1.0, 0.0], [0.0, 1.0])
        self.assertGreater(high, low)

    def test_cosine_similarity_handles_missing_vectors(self) -> None:
        self.assertEqual(cosine_similarity(None, [1.0, 0.0]), 0.0)
        self.assertEqual(cosine_similarity([1.0, 0.0], None), 0.0)
        self.assertEqual(cosine_similarity([1.0], [1.0, 2.0]), 0.0)


class MemoryRetrieverRankingTests(unittest.IsolatedAsyncioTestCase):
    async def _run_cases(self, cases: tuple[_RetrievalCase, ...]) -> None:
        for case in cases:
            with self.subTest(case.name):
                memories = case.build()
                selected = await _retriever(limit=case.limit).retrieve(
                    cast(AsyncSession, _MemorySession(list(memories.values()))),
                    requester_user_id=123,
                    guild_id=456,
                    query=case.query,
                    **case.kwargs,  # type: ignore[arg-type]
                )

                self.assertCountEqual([memories[name] for name in case.expected], selected)
                for name in case.not_retrieved:
                    self.assertEqual(0, memories[name].times_retrieved, name)
                for name in case.retrieved_once:
                    self.assertEqual(1, memories[name].times_retrieved, name)
                for name in case.never_retrieved_at:
                    self.assertIsNone(memories[name].last_retrieved_at, name)

    async def test_sqlite_backed_retrieval_selects_relevant_memory(self) -> None:
        for name, build_rows, limit, query, kwargs, expected_summary in SQLITE_CASES:
            with self.subTest(name):
                engine = create_async_engine("sqlite+aiosqlite:///:memory:")
                try:
                    async with engine.begin() as connection:
                        await connection.run_sync(Base.metadata.create_all)
                    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
                    async with factory() as session:
                        session.add_all(build_rows())
                        await session.commit()

                    async with factory() as reopened_session:
                        selected = await _retriever(limit=limit).retrieve(
                            reopened_session,
                            requester_user_id=123,
                            guild_id=456,
                            query=query,
                            **kwargs,  # type: ignore[arg-type]
                        )

                    self.assertEqual(1, len(selected))
                    self.assertEqual(expected_summary, selected[0].summary)
                finally:
                    await engine.dispose()

    async def test_visibility_rules_bound_retrieval(self) -> None:
        await self._run_cases(VISIBILITY_CASES)

    async def test_relevance_gates_and_ranks_candidates(self) -> None:
        await self._run_cases(RANKING_CASES)

    async def test_missing_embedding_does_not_penalize_exact_lexical_match(self) -> None:
        lexical_match = _memory(
            "mechanical keyboard",
            category="preference",
            embedding=None,
        )
        semantic_decoys = [
            _memory(
                f"Unrelated stored detail number {index}",
                embedding=_embedding_with_cosine(0.40),
            )
            for index in range(4)
        ]

        selected = await _retriever(limit=4).retrieve(
            cast(AsyncSession, _MemorySession([lexical_match, *semantic_decoys])),
            requester_user_id=123,
            owner_user_ids=(123,),
            guild_id=456,
            query="mechanical keyboard",
            query_embedding=[1.0, 0.0],
        )

        self.assertEqual(lexical_match, selected[0])
        self.assertIn(lexical_match, selected)
        self.assertEqual(1, lexical_match.times_retrieved)
        self.assertEqual(3, sum(memory.times_retrieved for memory in semantic_decoys))


if __name__ == "__main__":
    unittest.main()
