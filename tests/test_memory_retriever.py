from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import math
from types import SimpleNamespace
from typing import Any, cast
import unittest

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from nycti.config import Settings
from nycti.db.models import Base, Memory, UserSettings
from nycti.memory.retriever import MemoryRetriever
from nycti.memory.scoring import cosine_similarity

NOW = datetime.now(timezone.utc)
KEYBOARD_QUERY = "What keyboard do I use?"
HYBRID: dict[str, Any] = {"query_embedding": [1.0, 0.0]}


def _memory(summary: str, **fields: Any) -> Memory:
    values: dict[str, Any] = {
        "user_id": 123, "guild_id": 456, "visibility": "private", "category": "project",
        "confidence": 1.0, "tags": [],
    }
    values.update(fields)
    return Memory(summary=summary, **values)


def _cosine(similarity: float) -> list[float]:
    return [similarity, math.sqrt(1.0 - similarity * similarity)]


def _tea(**fields: Any) -> Memory:
    return _memory("Prefers tea with oat milk", category="preference", tags=["beverages"], **fields)


def _with_newer_noise(target: Memory, noise: Callable[[int], Memory], count: int) -> dict[str, Memory]:
    """``target`` is older than ``count`` unrelated rows that would fill a shared candidate limit."""
    return {"target": target, **{f"noise_{index}": noise(index) for index in range(count)}}


# (case name, named rows, query, limit, retrieve kwargs, expected names)
CASES: tuple[tuple[str, Callable[[], dict[str, Memory]], str, int, dict[str, Any], tuple[str, ...]], ...] = (
    (
        "private_memory_visible_only_to_owner",
        lambda: {"own": _memory("Own keyboard preference"), "other": _memory("Other keyboard preference", user_id=999)},
        "keyboard preference", 4, {}, ("own",),
    ),
    (
        "guild_shared_and_lore_visible_only_in_their_guild",
        lambda: {
            "shared": _memory("Shared keyboard recommendation", user_id=999, visibility="guild_shared"),
            "lore": _memory("Keyboard tournament server lore", user_id=888, visibility="lore"),
            "wrong_guild": _memory(
                "Other guild keyboard recommendation", user_id=777, guild_id=654, visibility="guild_shared",
            ),
        },
        "keyboard", 4, {}, ("shared", "lore"),
    ),
    (
        "visibility_scope_filter_only_narrows_access",
        lambda: {
            "own": _memory("Private keyboard preference"),
            "shared": _memory("Shared keyboard preference", user_id=999, visibility="guild_shared"),
        },
        "keyboard preference", 4, {"visibility_scopes": ("guild_shared",)}, ("shared",),
    ),
    ("priors_cannot_qualify_without_query_relevance", lambda: {"tea": _tea()}, KEYBOARD_QUERY, 4, {}, ()),
    (
        "priors_cannot_qualify_weak_positive_semantic_match",
        lambda: {"tea": _tea(embedding=[0.1, 0.995])}, KEYBOARD_QUERY, 4, HYBRID, (),
    ),
    (
        "semantic_memory_beats_unrelated_high_bonus_preference",
        lambda: {
            "tea": _tea(embedding=[0.0, 1.0]),
            "semantic": _memory(
                "Uses a split ergonomic input device at the workstation",
                confidence=0.8, tags=["hardware"], embedding=[1.0, 0.0],
            ),
        },
        KEYBOARD_QUERY, 1, HYBRID, ("semantic",),
    ),
    (
        "relevance_outranks_recency_category_and_confidence_priors",
        lambda: {
            "tea": _tea(embedding=_cosine(0.30)),
            "old_project": _memory(
                "Uses a split ergonomic input device at the workstation", confidence=0.2, tags=["hardware"],
                embedding=_cosine(0.45), created_at=NOW - timedelta(days=365),
            ),
        },
        KEYBOARD_QUERY, 1, HYBRID, ("old_project",),
    ),
    (
        "lexical_retrieval_available_without_embedding",
        lambda: {"lexical": _memory("Uses a mechanical keyboard at work", category="preference", tags=["hardware"])},
        KEYBOARD_QUERY, 4, {}, ("lexical",),
    ),
    (
        "exact_ticker_match_retrieves_short_symbol_without_embedding",
        lambda: {"ticker": _memory(
            "Follows MU as a stock ticker of interest", category="preference",
            tags=["stock", "ticker", "watchlist", "mu"], predicate="stock_ticker_interest_mu", object_text="MU",
        )},
        "MU?", 4, {}, ("ticker",),
    ),
    (
        "private_candidate_not_starved_by_newer_guild_candidates",
        lambda: _with_newer_noise(
            _memory("Uses a mechanical keyboard", category="preference", tags=["keyboard"],
                    created_at=NOW - timedelta(days=1)),
            lambda index: _memory(
                f"Newer unrelated tea note {index}", user_id=999, visibility="guild_shared", tags=["beverage"],
                created_at=NOW + timedelta(microseconds=index),
            ),
            126,
        ),
        "mechanical keyboard", 1, {}, ("target",),
    ),
    (
        "relevant_older_private_memory_inside_expanded_candidate_pool",
        lambda: _with_newer_noise(
            _memory("Collects vintage synthesizers", category="preference", tags=["synthesizer"],
                    created_at=NOW - timedelta(days=365)),
            lambda index: _memory(
                f"Unrelated recent project {index}", tags=["project"], created_at=NOW + timedelta(microseconds=index),
            ),
            180,
        ),
        "vintage synthesizer collection", 1, {}, ("target",),
    ),
    (
        "history_never_revives_lapsed_working_memory",
        lambda: {
            "old": _memory("Used a membrane keyboard", status="superseded"),
            "lapsed": _memory("Temporary keyboard loaner", memory_kind="working", expires_at=NOW - timedelta(minutes=1)),
        },
        "keyboard", 4, {"include_history": True}, ("old",),
    ),
)


async def _retrieve(
    rows: dict[str, Memory], query: str, *, limit: int = 4, **kwargs: Any,
) -> tuple[list[str], dict[str, Memory]]:
    """Store rows, then recall from a fresh session so timestamps round-trip through SQLite."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with sessions() as session:
            session.add_all(UserSettings(user_id=owner, memory_enabled=True) for owner in {m.user_id for m in rows.values()})
            session.add_all(rows.values())
            await session.commit()
        names = {row.id: name for name, row in rows.items()}
        async with sessions() as session:
            retriever = MemoryRetriever(cast(Settings, SimpleNamespace(memory_retrieval_limit=limit)))
            selected = await retriever.retrieve(session, requester_user_id=123, guild_id=456, query=query, **kwargs)
            stored = {name: await session.get(Memory, row_id) for row_id, name in names.items()}
        return [names[memory.id] for memory in selected], cast(dict[str, Memory], stored)
    finally:
        await engine.dispose()


class MemoryRetrieverTests(unittest.TestCase):
    def test_cosine_similarity_prefers_aligned_vectors(self) -> None:
        self.assertGreater(cosine_similarity([1.0, 0.0], [1.0, 0.0]), cosine_similarity([1.0, 0.0], [0.0, 1.0]))

    def test_cosine_similarity_handles_missing_vectors(self) -> None:
        self.assertEqual(cosine_similarity(None, [1.0, 0.0]), 0.0)
        self.assertEqual(cosine_similarity([1.0, 0.0], None), 0.0)
        self.assertEqual(cosine_similarity([1.0], [1.0, 2.0]), 0.0)
        self.assertEqual(cosine_similarity([0.0], [0.0]), 0.0)
        self.assertEqual(cosine_similarity([1.0], [float("nan")]), 0.0)
        self.assertAlmostEqual(cosine_similarity([3.0, 4.0], [1.0, 0.0], left_norm=5), 0.6)


class MemoryRetrieverRankingTests(unittest.IsolatedAsyncioTestCase):
    async def test_access_relevance_ranking_and_retrieval_counters(self) -> None:
        for name, build, query, limit, kwargs, expected in CASES:
            with self.subTest(name):
                selected, stored = await _retrieve(build(), query, limit=limit, **kwargs)
                self.assertCountEqual(expected, selected)
                for row_name, row in stored.items():
                    chosen = row_name in expected
                    self.assertEqual(
                        (int(chosen), chosen), (row.times_retrieved, row.last_retrieved_at is not None), row_name,
                    )

    async def test_missing_embedding_does_not_penalize_exact_lexical_match(self) -> None:
        rows = {"lexical": _memory("mechanical keyboard", category="preference")}
        rows.update({
            f"decoy_{index}": _memory(f"Unrelated stored detail number {index}", embedding=_cosine(0.40))
            for index in range(4)
        })
        selected, stored = await _retrieve(rows, "mechanical keyboard", owner_user_ids=(123,), **HYBRID)
        self.assertEqual(("lexical", 4), (selected[0], len(selected)))
        self.assertEqual(3, sum(row.times_retrieved for name, row in stored.items() if name != "lexical"))


if __name__ == "__main__":
    unittest.main()
