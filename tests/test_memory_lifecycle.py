from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import re
from types import SimpleNamespace
from typing import Any, cast
import unittest
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from db_fakes import DatabaseCase

from nycti.config import Settings
from nycti.db.models import MemberIdentity, Memory, UserSettings
from nycti.llm.types import LLMResult, LLMUsage
from nycti.memory.consolidation import MemoryConsolidationDecision
from nycti.memory.extractor import MemoryCandidate
from nycti.memory.lifecycle import (
    MemoryKind,
    MemoryOperation,
    MemoryStatus,
    build_memory_retrieval_plan,
    effective_memory_confidence,
    memory_is_recallable,
)
from nycti.memory.maintenance import repair_memory_store
from nycti.memory.retriever import MemoryRetriever
from nycti.memory.service import MemoryService
from nycti.memory.visibility import MemoryVisibility


def _settings(**overrides: object) -> object:
    values = {
        "openai_memory_model": "memory-model",
        "memory_confidence_threshold": 0.78,
        "memory_retrieval_limit": 6,
        "memory_confidence_half_life_days": 365,
        "memory_consolidation_min_memories": 3,
        "memory_consolidation_cooldown_seconds": 21600,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _candidate(
    value: str,
    *,
    predicate: str = "preferred_editor",
    operation: MemoryOperation = MemoryOperation.UPSERT,
    kind: MemoryKind = MemoryKind.FACT,
    ttl_days: int | None = None,
    entities: tuple[str, ...] = (),
) -> MemoryCandidate:
    return MemoryCandidate(
        summary=f"Prefers {value}" if value else "",
        category="preference",
        confidence=0.9,
        tags=["editor"],
        source_excerpt="source",
        memory_kind=kind,
        operation=operation,
        predicate=predicate,
        object_text=value,
        related_entities=entities,
        ttl_days=ttl_days,
    )


def _ticker(symbol: str, *, shared: bool = False) -> MemoryCandidate:
    """A typed ticker preference shaped like the extractor's expansion."""
    prefix = "shared_market_report_ticker" if shared else "stock_ticker_interest"
    return MemoryCandidate(
        summary=f"Include {symbol} in shared market reports" if shared else f"Follows {symbol} as a stock ticker of interest",
        category="preference",
        confidence=0.95,
        tags=["stock", "ticker", "shared_watchlist" if shared else "watchlist", symbol.casefold()],
        source_excerpt=f"Track {symbol}.",
        suggested_visibility=MemoryVisibility.GUILD_SHARED if shared else MemoryVisibility.PRIVATE,
        predicate=f"{prefix}_{symbol.casefold()}",
        object_text=symbol,
        related_entities=(symbol.casefold(),),
    )


def _row(summary: str, **fields: Any) -> Memory:
    """An active private preference fact owned by user 1 in guild 10 unless overridden."""
    values: dict[str, Any] = {
        "guild_id": 10, "user_id": 1, "visibility": "private", "category": "preference",
        "memory_kind": "fact", "status": "active", "tags": [], "confidence": 0.9,
    }
    values.update(fields)
    return Memory(summary=summary, **values)


def _lore(summary: str, **fields: Any) -> Memory:
    return _row(summary, visibility="lore", category="lore", memory_kind="lore", tags=["pinned"], **fields)


def _service(llm_client: object | None = None, *, embedding_model: str | None = None) -> MemoryService:
    return MemoryService(
        cast(Any, SimpleNamespace(settings=_settings())),
        MemoryRetriever(cast(Settings, _settings(memory_retrieval_limit=8))),
        llm_client=cast(Any, llm_client or SimpleNamespace(is_model_available=lambda _model: True)),
        embedding_model=embedding_model,
    )


class _ConsolidationLLMClient:
    def __init__(self) -> None:
        self.calls = 0

    def is_model_available(self, _model: str) -> bool:
        return True

    async def complete_chat(self, **kwargs):  # type: ignore[no-untyped-def]
        self.calls += 1
        source_ids = [int(value) for value in re.findall(r"- id=(\d+)", kwargs["messages"][1]["content"])][:3]
        return LLMResult(
            text=(
                '{"should_consolidate":true,'
                '"summary":"Builds Nycti in Python and prefers concise, modular tools",'
                f'"source_ids":{source_ids},'
                '"related_entities":["Nycti","Python"]}'
            ),
            usage=LLMUsage(
                feature="memory_consolidate", model="memory-model", prompt_tokens=10,
                completion_tokens=5, total_tokens=15, estimated_cost_usd=0,
            ),
        )


class MemoryLifecyclePolicyTests(unittest.TestCase):
    def test_dynamic_budget_expands_only_for_memory_heavy_requests(self) -> None:
        self.assertEqual(2, build_memory_retrieval_plan("Explain a deploy", maximum=8).limit)
        self.assertEqual(4, build_memory_retrieval_plan("What is my current project?", maximum=8).limit)
        self.assertEqual(4, build_memory_retrieval_plan("What's my editor?", maximum=8).limit)
        self.assertEqual(8, build_memory_retrieval_plan("What's our server lore?", maximum=8).limit)
        self.assertEqual(8, build_memory_retrieval_plan("What do you remember about me?", maximum=8).limit)
        self.assertTrue(build_memory_retrieval_plan("What editor did I use before?", maximum=8).include_history)

    def test_confidence_decays_and_reinforcement_offsets_decay(self) -> None:
        now = datetime.now(timezone.utc)

        def confidence(days: int, *, reinforcement_count: int = 1, category: str = "preference") -> float:
            return effective_memory_confidence(SimpleNamespace(
                confidence=0.9, memory_kind="fact", category=category, tags=[],
                last_confirmed_at=now - timedelta(days=days), reinforcement_count=reinforcement_count,
            ), now=now)

        self.assertGreater(confidence(0), confidence(365))
        self.assertGreater(confidence(365, reinforcement_count=8), confidence(365))
        self.assertLess(confidence(180, category="plan"), confidence(180))

    def test_validity_windows_fail_closed(self) -> None:
        now = datetime.now(timezone.utc)
        self.assertFalse(memory_is_recallable(_row("Expired", expires_at=now - timedelta(seconds=1)), now=now))
        self.assertFalse(memory_is_recallable(_row("Closed", status="superseded"), now=now))


class MemoryWritePolicyTests(DatabaseCase):
    async def test_decision_covers_every_write_outcome(self) -> None:
        service = _service()
        async with self.sessions() as session:
            await service.set_enabled(session, 1, True)

            async def write(candidate: MemoryCandidate) -> Memory | None:
                return await service.store_memory_candidate(
                    session, candidate=candidate, user_id=1, guild_id=10, channel_id=20, source_message_id=30,
                )

            retract = _candidate("", operation=MemoryOperation.RETRACT)
            self.assertIsNone(await write(retract))
            current = await write(_candidate("Helix"))
            assert current is not None
            self.assertIsNone(current.supersedes_id)
            twin = await write(_candidate("Vim", predicate="secondary_editor"))
            assert twin is not None
            same = await write(replace(_candidate("  helix "), summary=twin.summary))
            self.assertIs(current, same)
            self.assertEqual((2, 1), (current.reinforcement_count, twin.reinforcement_count))

            moved = await write(replace(_candidate("Zed"), summary=twin.summary))
            self.assertIs(twin, moved)
            self.assertEqual((MemoryStatus.SUPERSEDED, "preferred_editor", "Zed"),
                             (current.status, twin.predicate, twin.object_text))
            self.assertIs(twin, await write(retract))
            self.assertEqual(MemoryStatus.RETRACTED, twin.status)

            fresh = await write(_candidate("Zed"))
            assert fresh is not None
            self.assertIsNone(fresh.supersedes_id)
            changed = await write(_candidate("Vim"))
            assert changed is not None
            self.assertEqual((MemoryStatus.SUPERSEDED, fresh.id), (fresh.status, changed.supersedes_id))
            # A changed value with identical summary must not revive its own predecessor.
            replacement = await write(replace(_candidate("Helix"), summary=changed.summary))
            assert replacement is not None
            self.assertEqual((MemoryStatus.SUPERSEDED, changed.id), (changed.status, replacement.supersedes_id))

    def test_admission_normalizes_scope_and_key_without_a_session(self) -> None:
        lore = replace(_candidate("moon launches", predicate="x" * 80), suggested_visibility=MemoryVisibility.LORE)
        lore.memory_kind = MemoryKind.LORE
        now = datetime.now(timezone.utc)
        admitted = lore.as_memory(now, user_id=1, guild_id=10, channel_id=20, source_message_id=30)
        assert admitted is not None and admitted.predicate is not None
        self.assertEqual((MemoryVisibility.LORE, "guild:10", 64), (admitted.visibility, admitted.subject_key, len(admitted.predicate)))
        dm = lore.as_memory(now, user_id=1, guild_id=None, channel_id=None, source_message_id=None)
        assert dm is not None
        self.assertEqual((MemoryVisibility.PRIVATE, "user:1"), (dm.visibility, dm.subject_key))
        with self.assertRaises(ValueError):
            lore.as_memory(now, user_id=1, guild_id=None, channel_id=None, source_message_id=None, visibility="lore")
        self.assertTrue(_candidate("password hunter2").is_sensitive())
        self.assertFalse(_candidate("Helix").is_sensitive())
        self.assertTrue(_candidate("Helix", entities=("account_balance",)).is_sensitive())
        self.assertTrue(replace(_candidate("Helix"), tags=["password"]).is_sensitive())


async def _snapshot(service, session, **kwargs):
    snapshot, _ = await service.recall_for_prompt(session, query="", **kwargs)
    return snapshot


class MemoryLifecycleDatabaseTests(DatabaseCase):
    @staticmethod
    async def _enable(session: AsyncSession, *user_ids: int, enabled: bool = True) -> None:
        session.add_all([UserSettings(user_id=user_id, memory_enabled=enabled) for user_id in user_ids])
        await session.flush()

    @staticmethod
    async def _put(
        service: MemoryService, session: AsyncSession, candidate: MemoryCandidate, *,
        user_id: int = 1, guild_id: int | None = 10, **kwargs: object,
    ) -> Memory | None:
        return await service.store_memory_candidate(
            session, user_id=user_id, guild_id=guild_id, channel_id=20, source_message_id=30,
            candidate=candidate, **kwargs,  # type: ignore[arg-type]
        )

    @staticmethod
    async def _active(session: AsyncSession) -> list[Memory]:
        stmt = select(Memory).where(Memory.status == MemoryStatus.ACTIVE.value).order_by(Memory.id)
        return list((await session.scalars(stmt)).all())

    async def test_prompt_settings_loads_timezone_memory_and_profile_together(self) -> None:
        async with self.sessions() as session:
            session.add(UserSettings(
                user_id=1, memory_enabled=True, timezone_name="America/Chicago",
                personal_profile_md="- Likes concise replies",
            ))
            await session.flush()
            settings = await _service().get_prompt_settings(session, 1)
        self.assertEqual(
            ("America/Chicago", True, "- Likes concise replies"),
            (settings.timezone_name, settings.memory_enabled, settings.personal_profile_md),
        )

    async def test_prompt_settings_cannot_authorize_another_member(self) -> None:
        service = _service()
        async with self.sessions() as session:
            session.add(UserSettings(user_id=1, memory_enabled=True, market_watchlist=["AMD"]))
            session.add(_lore("Shared keyboard guide"))
            await session.flush()
            settings = await service.get_prompt_settings(session, 1)
            snapshot, hits = await service.recall_for_prompt(
                session, user_id=2, guild_id=10, query="keyboard", settings=settings,
            )
            watchlist = await service.get_active_market_watchlist(session, user_id=2, guild_id=10, settings=settings)
            self.assertEqual(("", [], ()), (snapshot.rendered, hits, watchlist.symbols))

    async def test_cached_prompt_does_not_restore_a_cleared_explicit_watchlist(self):
        service = _service()
        async with self.sessions() as session:
            owner = UserSettings(user_id=1, memory_enabled=True, market_watchlist=["AMD"])
            session.add(owner)
            settings = await service.get_prompt_settings(session, 1)
            owner.market_watchlist = []
            await session.commit()
            basket = await service.get_active_market_watchlist(session, user_id=1, guild_id=10, settings=settings)
            self.assertEqual(("AMD",), settings.market_watchlist)
            self.assertEqual((), basket.symbols)

    async def test_cached_settings_cannot_reauthorize_after_opt_out(self) -> None:
        service = _service()
        async with self.sessions() as session:
            session.add_all([
                UserSettings(user_id=1, memory_enabled=True, market_watchlist=["AMD"]),
                UserSettings(user_id=2, memory_enabled=True),
                _lore("Shared keyboard guide", user_id=2),
            ])
            settings = await service.get_prompt_settings(session, 1)
            self.assertTrue(settings.memory_enabled)
            await service.set_enabled(session, 1, False)
            blocks, hits = await service.recall_for_prompt(
                session, user_id=1, guild_id=10, query="keyboard", settings=settings,
            )
            watchlist = await service.get_active_market_watchlist(session, user_id=1, guild_id=10, settings=settings)
            self.assertEqual(("", [], ()), (blocks.rendered, hits, watchlist.symbols))

    async def test_cached_settings_cannot_read_shared_history_or_derived_tickers_after_opt_out(self):
        service = _service()
        async with self.sessions() as session:
            await self._enable(session, 1, 2)
            await self._put(service, session, _ticker("AMD", shared=True), user_id=2)
            session.add_all([
                _row("Private keyboard", user_id=1),
                _lore("Shared keyboard", user_id=2),
                _lore("Old keyboard", user_id=2, status="superseded"),
            ])
            settings = await service.get_prompt_settings(session, 1)
            read = dict(user_id=1, guild_id=10, settings=settings)
            enabled = await service.get_active_market_watchlist(session, **read)
            self.assertEqual(("AMD",), enabled.shared)
            _, hits = await service.recall_for_prompt(session, **read, query="keyboard", include_history=True)
            self.assertEqual({"Private keyboard", "Shared keyboard", "Old keyboard"}, {row.summary for row in hits})
            await service.set_enabled(session, 1, False)
            await session.commit()

        async with self.sessions() as session:
            disabled = await service.get_active_market_watchlist(session, **read)
            self.assertEqual((), disabled.symbols)
            for query in ("", "keyboard"):
                blocks, hits = await service.recall_for_prompt(session, **read, query=query, include_history=True)
                self.assertEqual(("", []), (blocks.rendered, hits))

    async def test_snapshot_view_is_scoped_current_and_opted_in(self) -> None:
        service = _service()
        now = datetime.now(timezone.utc)
        async with self.sessions() as session:
            await self._enable(session, 1, 2)
            await self._enable(session, 3, enabled=False)
            session.add_all([
                _row("User one prefers concise answers"),
                _row("Uses metric units everywhere", guild_id=None),
                _row("Expired working note", memory_kind="working", expires_at=now - timedelta(seconds=1)),
                _row("Superseded editor choice", status="superseded"),
                _row("Other guild private note", guild_id=20),
                _row("User two private fact", user_id=2),
                _lore("User one named the server cat Biscuit"),
                _lore("Failed deploys are moon launches", user_id=2),
                _lore("Other guild lore", user_id=2, guild_id=20),
                _lore("Opted-out owner lore", user_id=3),
            ])
            await session.flush()

            blocks = await _snapshot(service, session, user_id=1, guild_id=10, now=now)
            for text in ("concise answers", "metric units"):
                self.assertIn(text, blocks.user)
            for text in ("Biscuit", "moon launches"):
                self.assertIn(text, blocks.guild)
            for hidden in ("Expired", "Superseded", "Other guild", "User two", "Opted-out"):
                self.assertNotIn(hidden, blocks.rendered)
            self.assertEqual(4, blocks.source_count)
            self.assertFalse(session.dirty or session.new or session.deleted)

            dm = await _snapshot(service, session, user_id=1, guild_id=None, now=now)
            self.assertIn("metric units", dm.user)
            self.assertNotIn("concise answers", dm.user)
            self.assertEqual("", dm.guild)

            self.assertFalse(await service.set_enabled(session, 1, False))
            self.assertEqual("", (await _snapshot(service, session, user_id=1, guild_id=10)).rendered)
            other = await _snapshot(service, session, user_id=2, guild_id=10)
            self.assertNotIn("Biscuit", other.guild)
            self.assertIn("moon launches", other.guild)
            self.assertEqual(10, len((await session.scalars(select(Memory))).all()))

    async def test_recent_history_cannot_displace_active_identity_or_preferences(self):
        now = datetime.now(timezone.utc)
        async with self.sessions() as session:
            await self._enable(session, 1)
            session.add(_row("Goes by Rowan", category="identity", updated_at=now - timedelta(days=100)))
            session.add(_row("Prefers diagrams", updated_at=now - timedelta(days=1)))
            session.add_all(_row(f"Old setting {i}", status="superseded", updated_at=now) for i in range(310))
            await session.flush()
            service = _service()
            options = dict(user_id=1, guild_id=10, now=now)
            current = await _snapshot(service, session, **options)
            with_history = await _snapshot(service, session, include_history=True, **options)
            self.assertEqual(current, with_history)
            self.assertEqual(2, current.source_count)
            session.add_all(_row(f"Recent event {i}", memory_kind="episode", updated_at=now) for i in range(310))
            await session.flush()
            self.assertIn("Goes by Rowan", (await _snapshot(service, session, **options)).user)

    async def test_typed_market_preferences_share_only_guild_rows(self) -> None:
        service = _service()
        async with self.sessions() as session:
            await self._enable(session, 1, 2)
            for symbol in ("NVDA", "AMD"):
                await self._put(service, session, _ticker(symbol))
            await self._put(service, session, _candidate("private-value"))
            for symbol, shared in (("MU", True), ("SNDK", True), ("INTC", False)):
                await self._put(service, session, _ticker(symbol, shared=shared), user_id=2)

            matches = await service.search_memories(
                session, requester_user_id=1, guild_id=10, query="What is user 2's shared market watchlist?",
                owner_user_ids=(2,), visibility_scopes=("private", "guild_shared"), limit=8,
            )
            watchlist = await service.get_active_market_watchlist(session, user_id=1, guild_id=10)

        self.assertEqual({"MU", "SNDK"}, {memory.object_text for memory in matches})
        self.assertTrue(all(memory.visibility == "guild_shared" for memory in matches))
        self.assertEqual({"NVDA", "AMD"}, set(watchlist.personal))
        self.assertEqual({"MU", "SNDK"}, set(watchlist.shared))
        self.assertNotIn("INTC", watchlist.symbols)

    async def test_maintenance_scrubs_sensitive_and_keeps_legacy_private_watchlist_private(self) -> None:
        async with self.sessions() as session:
            settings = UserSettings(
                user_id=1,
                memory_enabled=True,
                personal_profile_md="- Likes concise replies\n- Net worth target is private",
            )
            session.add_all(
                [
                    settings,
                    Memory(
                        guild_id=10,
                        user_id=1,
                        visibility="private",
                        category="plan",
                        summary="Net worth target is private",
                        source_excerpt="My net worth target is private.",
                        tags=["goal"],
                        confidence=0.9,
                    ),
                    Memory(
                        guild_id=10,
                        user_id=1,
                        visibility="private",
                        category="preference",
                        summary="Include NVDA and MU in future market reports",
                        source_excerpt="Going forward include NVDA and MU in market reports.",
                        tags=["market", "tickers"],
                        confidence=0.9,
                    ),
                    Memory(
                        guild_id=10,
                        user_id=1,
                        visibility="private",
                        category="preference",
                        summary="Prefers concise replies",
                        source_excerpt="I prefer concise replies.",
                        tags=["style"],
                        confidence=0.9,
                    ),
                ]
            )
            await session.flush()

            result = await repair_memory_store(session, now=datetime.now(timezone.utc))
            rows = list((await session.scalars(select(Memory))).all())
            await self._enable(session, 2)
            service = _service()
            other = await service.search_memories(
                session, requester_user_id=2, guild_id=10, include_history=True, query="previously NVDA market reports",
            )
            self.assertEqual([], other)
            self.assertFalse((await service.get_active_market_watchlist(session, user_id=2, guild_id=10)).symbols)
            self.assertEqual({"NVDA", "MU"}, set(
                (await service.get_active_market_watchlist(session, user_id=1, guild_id=10)).personal
            ))

        self.assertEqual(1, result.sensitive_memories_deleted)
        self.assertEqual(1, result.sensitive_profile_lines_deleted)
        self.assertEqual(2, result.legacy_memories_normalized)
        self.assertEqual(2, result.watchlist_symbols_migrated)
        self.assertEqual(1, result.legacy_market_configurations_retired)
        self.assertEqual("- Likes concise replies", settings.personal_profile_md)
        original = next(row for row in rows if "future market reports" in row.summary)
        self.assertTrue(all(row.visibility == "private" for row in rows))
        self.assertTrue(original.predicate and original.subject_key)
        self.assertEqual("consolidated", original.status)
        converted = [row for row in rows if row.predicate.startswith("stock_ticker_interest_")]
        self.assertEqual({"NVDA", "MU"}, {row.object_text for row in converted})
        self.assertFalse(any(row.source_excerpt for row in converted))

    async def test_legacy_watchlist_repair_uses_known_symbols_and_rejects_member_names(
        self,
    ) -> None:
        async with self.sessions() as session:
            session.add_all(
                [
                    UserSettings(user_id=1, memory_enabled=True),
                    MemberIdentity(
                        guild_id=10,
                        user_id=2,
                        username="MemberB",
                        global_name="",
                        display_name="MemberB",
                    ),
                    Memory(
                        guild_id=10,
                        user_id=1,
                        visibility="private",
                        category="preference",
                        memory_kind="fact",
                        status="active",
                        predicate="stock_ticker_interest_sndk",
                        object_text="SNDK",
                        summary="Follows SNDK as a stock ticker of interest",
                        tags=["stock", "ticker"],
                        confidence=0.95,
                    ),
                    Memory(
                        guild_id=10,
                        user_id=1,
                        visibility="guild_shared",
                        category="preference",
                        memory_kind="fact",
                        status="active",
                        predicate="shared_market_configuration_1",
                        object_text="legacy",
                        summary="Include AMD and SDNK in future market reports",
                        source_excerpt="Going forward include AMD and SDNK in market reports.",
                        tags=["market"],
                        confidence=0.9,
                    ),
                    Memory(
                        guild_id=10,
                        user_id=1,
                        visibility="guild_shared",
                        category="preference",
                        memory_kind="fact",
                        status="active",
                        predicate="shared_market_configuration_2",
                        object_text="legacy",
                        summary="Considers MemberB an important stock to track",
                        source_excerpt="you forgot MemberB also",
                        tags=["market"],
                        confidence=0.9,
                    ),
                ]
            )
            await session.flush()

            result = await repair_memory_store(session, now=datetime.now(timezone.utc))
            rows = list((await session.scalars(select(Memory))).all())

        self.assertEqual(2, result.watchlist_symbols_migrated)
        self.assertEqual(2, result.legacy_market_configurations_retired)
        self.assertEqual(
            {"AMD", "SNDK"},
            {
                row.object_text
                for row in rows
                if row.status == "active"
                and row.predicate.startswith("shared_market_report_ticker_")
            },
        )

    async def test_retention_gives_durable_and_reinforced_memories_longer_windows(self) -> None:
        now = datetime.now(timezone.utc)
        memories = [
            _row(
                name, category="project", memory_kind=kind, reinforcement_count=reinforcement_count,
                times_retrieved=0, created_at=now - timedelta(days=age_days),
                updated_at=now - timedelta(days=activity_age_days),
                last_confirmed_at=now - timedelta(days=activity_age_days) if activity_age_days != age_days else None,
            )
            for name, kind, reinforcement_count, age_days, activity_age_days in (
                ("durable fact survives", "fact", 1, 300, 300),
                ("old episode expires", "episode", 1, 200, 200),
                ("reinforced episode survives", "episode", 2, 300, 300),
                ("ancient durable fact expires", "fact", 1, 400, 400),
                ("recently reconfirmed fact survives", "fact", 2, 500, 20),
            )
        ]
        async with self.sessions() as session:
            session.add_all(memories)
            await session.commit()
            deleted = await _service().prune_stale_memories(
                session, now=now, never_retrieved_older_than_days=180, stale_retrieved_older_than_days=365,
            )
            await session.commit()
            remaining = {memory.summary for memory in (await session.scalars(select(Memory))).all()}

        self.assertEqual(2, deleted)
        self.assertEqual(
            {"durable fact survives", "reinforced episode survives", "recently reconfirmed fact survives"}, remaining,
        )

    async def test_stale_generated_profile_cannot_overwrite_concurrent_change(self) -> None:
        async with self.sessions() as session:
            settings = UserSettings(user_id=1, memory_enabled=True, personal_profile_md="- Uses Vim")
            session.add(settings)
            await session.flush()
            settings.personal_profile_md = "- Uses Helix"
            await session.flush()
            applied = await _service().apply_personal_profile_update(
                session, user_id=1, profile_md="- Uses Zed", expected_profile="- Uses Vim",
            )
            self.assertFalse(applied)
            self.assertEqual("- Uses Helix", settings.personal_profile_md)

    async def test_stale_consolidation_source_cannot_apply_obsolete_decision(self) -> None:
        service = _service()
        now = datetime.now(timezone.utc)
        async with self.sessions() as session:
            await self._enable(session, 1)
            session.add_all([
                _row(value, category="project", subject_key="user:1", predicate=f"fact_{index}", object_text=value,
                     valid_from=now, last_confirmed_at=now, updated_at=now)
                for index, value in enumerate(("Builds Nycti", "Uses Python", "Prefers modules"))
            ])
            await session.flush()
            plan = await service.consolidation.prepare(session, user_id=1, guild_id=10, now=now)
            assert plan is not None
            selected_ids = tuple(source.id for source in plan.sources)
            changed = await session.get(Memory, selected_ids[0])
            assert changed is not None
            changed.object_text = changed.summary = "Builds something else"
            await session.flush()

            consolidated = await service.consolidation.apply(
                session, plan=plan,
                decision=MemoryConsolidationDecision(summary="Obsolete overview", source_ids=selected_ids, related_entities=()),
            )
            self.assertIsNone(consolidated)
            self.assertEqual([], (await session.scalars(select(Memory).where(Memory.memory_kind == "summary"))).all())

    async def test_embedding_is_discarded_when_summary_changes_during_generation(self) -> None:
        service = _service(embedding_model="fixture")
        async with self.sessions() as session:
            await self._enable(session, 1)
            memory = await self._put(service, session, _candidate("Helix"))
            assert memory is not None
            second = await self._put(service, session, _candidate("Rust", predicate="language"))
            expected = {memory.id: memory.summary, second.id: second.summary}
            targets = await service.embedding_targets(session, user_id=1, expected=expected)
            self.assertEqual(expected, targets)
            memory.summary = "Prefers Zed"
            await session.commit()

        async with self.sessions() as session:
            updated = await service.attach_memory_embeddings(
                session, user_id=1, targets=targets, embeddings=[[float(key)] for key in targets],
            )
            self.assertEqual(1, updated)
            self.assertIsNone((await session.get(Memory, memory.id)).embedding)
            self.assertEqual([float(second.id)], (await session.get(Memory, second.id)).embedding)

    async def test_embedding_batch_rechecks_owner_expiry_and_length(self) -> None:
        service = _service(embedding_model="fixture")
        async with self.sessions() as session:
            await self._enable(session, 1, 2)
            mine = await self._put(service, session, _candidate("Helix"))
            other = await self._put(service, session, _candidate("Helix"), user_id=2)
            assert mine is not None and other is not None
            targets = await service.embedding_targets(
                session, user_id=1, expected={mine.id: mine.summary, other.id: other.summary},
            )
            self.assertEqual({mine.id: mine.summary}, targets)
            self.assertEqual(0, await service.attach_memory_embeddings(
                session, user_id=1, targets=targets, embeddings=[[0.1], [0.2]],
            ))
            mine.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            await session.flush()
            self.assertEqual(0, await service.attach_memory_embeddings(
                session, user_id=1, targets=targets, embeddings=[[0.1]],
            ))

    async def test_same_fact_reinforces_then_changed_value_supersedes(self) -> None:
        service = _service()
        async with self.sessions() as session:
            await self._enable(session, 1)
            first = await self._put(service, session, _candidate("Helix"))
            reinforced = await self._put(service, session, _candidate("Helix"))
            replacement = await self._put(service, session, _candidate("Zed"))

            assert first is not None and reinforced is not None and replacement is not None
            self.assertEqual((first.id, 2), (reinforced.id, reinforced.reinforcement_count))
            self.assertEqual(MemoryStatus.SUPERSEDED.value, first.status)
            self.assertEqual((first.id, "Zed", MemoryStatus.ACTIVE.value),
                             (replacement.supersedes_id, replacement.object_text, replacement.status))

            recall = dict(requester_user_id=1, guild_id=10, owner_user_ids=(1,))
            current_only = await service.retriever.retrieve(session, query="editor", **recall)
            with_history = await service.retriever.retrieve(
                session, query="editor before", include_history=True, **recall,
            )
            self.assertEqual([replacement], current_only)
            self.assertEqual(
                {MemoryStatus.ACTIVE.value, MemoryStatus.SUPERSEDED.value}, {memory.status for memory in with_history},
            )

    async def test_explicit_retraction_deactivates_typed_fact(self) -> None:
        service = _service()
        async with self.sessions() as session:
            await self._enable(session, 1)
            first = await self._put(service, session, _candidate("Acme", predicate="employer"))
            retracted = await self._put(
                service, session, _candidate("", predicate="employer", operation=MemoryOperation.RETRACT),
            )
            assert first is not None and retracted is not None
            self.assertEqual((first.id, MemoryStatus.RETRACTED.value), (retracted.id, retracted.status))
            self.assertIsNotNone(retracted.valid_until)

    async def test_ticker_interests_are_independent_per_ticker_and_user(self) -> None:
        service = _service()
        async with self.sessions() as session:
            await self._enable(session, 1, 2)
            for user_id, symbol in ((1, "NVDA"), (1, "AMD"), (2, "NVDA")):
                candidate = _candidate(
                    symbol, predicate=f"stock_ticker_interest_{symbol.casefold()}", entities=(symbol.casefold(),),
                )
                self.assertIsNotNone(await self._put(service, session, candidate, user_id=user_id))
            retracted = await self._put(
                service, session,
                _candidate("", predicate="stock_ticker_interest_nvda", operation=MemoryOperation.RETRACT),
            )
            assert retracted is not None
            self.assertEqual({(1, "AMD"), (2, "NVDA")}, {(row.user_id, row.object_text) for row in await self._active(session)})
            self.assertEqual(MemoryStatus.RETRACTED.value, retracted.status)

    async def test_working_memory_expires_and_renews_only_while_active(self) -> None:
        service = _service()
        candidate = _candidate("Zed", kind=MemoryKind.WORKING, ttl_days=7)
        now = datetime.now(timezone.utc)
        async with self.sessions() as session, session.begin():
            await self._enable(session, 1)
            with patch("nycti.memory.service._now", return_value=now):
                first = await self._put(service, session, candidate)
            assert first is not None
            self.assertEqual((MemoryKind.WORKING.value, now + timedelta(days=7)), (first.memory_kind, first.expires_at))
            with patch("nycti.memory.service._now", return_value=now + timedelta(days=6)):
                renewed = await self._put(service, session, candidate)
            self.assertIs(first, renewed)
            self.assertEqual(renewed.expires_at, now + timedelta(days=13))
            with patch("nycti.memory.service._now", return_value=now + timedelta(days=14)):
                replacement = await self._put(service, session, candidate)
            self.assertNotEqual(first.id, replacement.id)
            self.assertEqual(replacement.expires_at, now + timedelta(days=21))

    async def test_snapshot_drops_expired_and_opted_out_sources_without_writing(self) -> None:
        service = _service()
        async with self.sessions() as session, session.begin():
            other = UserSettings(user_id=2, memory_enabled=True)
            session.add_all([UserSettings(user_id=1, memory_enabled=True), other])
            for ttl in (None, True, 0, 31):
                self.assertIsNone(await self._put(service, session, _candidate("Bad", kind=MemoryKind.WORKING, ttl_days=ttl)))
            await self._put(service, session, _candidate("Python", predicate="language"))
            temp = await self._put(service, session, _candidate("Zed", kind=MemoryKind.WORKING, ttl_days=1))
            await self._put(service, session, _candidate("Helix"), user_id=2, visibility="guild_shared")
            before = await _snapshot(service, session, user_id=1, guild_id=10)
            self.assertIn("Zed", before.user)
            self.assertIn("Helix", before.guild)
            other.memory_enabled = False
            await session.flush()
            after = await _snapshot(service, session, user_id=1, guild_id=10, now=temp.expires_at)
            self.assertEqual(after.source_count, 1)
            self.assertIn("Python", after.user)
            self.assertNotIn("Zed", after.user)
            self.assertNotIn("Helix", after.rendered)
            self.assertFalse(session.dirty or session.deleted or session.new)

    async def test_forgetting_after_sharing_erases_historical_summaries_and_derived_text(self) -> None:
        service = _service()
        async with self.sessions() as session, session.begin():
            await self._enable(session, 1)
            source = await self._put(service, session, _candidate("Helix"))
            other = await self._put(service, session, _candidate("Python", predicate="language"))
            await self._put(service, session, _candidate("dark mode", predicate="theme"), guild_id=20)
            summary = _row("Edits Python in Helix", category="project", memory_kind="summary", confidence=0.99,
                           source_memory_ids=[source.id, other.id])
            session.add(summary)
            await service.set_memory_visibility(
                session, requester_user_id=1, guild_id=10, memory_id=source.id, visibility="guild_shared",
            )
            self.assertEqual(summary.status, MemoryStatus.RETRACTED)
            await service.delete_memory(session, 1, source.id)
            self.assertIsNone(await session.get(Memory, summary.id))
            view = await _snapshot(service, session, user_id=1, guild_id=10)
            self.assertNotIn("Helix", view.rendered)
            unaffected = await _snapshot(service, session, user_id=1, guild_id=20)
            self.assertIn("dark mode", unaffected.user)

    async def test_derived_text_cannot_outlive_a_source(self) -> None:
        service = _service()
        for operation in ("replace", "retract", "forget", "change_scope"):
            with self.subTest(operation=operation):
                async with self.sessions() as session:
                    await self._enable(session, 1)
                    first = await self._put(service, session, _candidate("Helix"))
                    other = await self._put(service, session, _candidate("Python", predicate="language"))
                    summary = _row("Edits Python in Helix", category="project", memory_kind="summary",
                                   confidence=0.99, source_memory_ids=[first.id, other.id])
                    session.add(summary)
                    before = await _snapshot(service, session, user_id=1, guild_id=10)
                    self.assertIn(summary.summary, before.user)
                    if operation == "replace":
                        await self._put(service, session, _candidate("Zed"))
                    elif operation == "retract":
                        await self._put(service, session, _candidate("", operation=MemoryOperation.RETRACT))
                    elif operation == "forget":
                        await service.delete_memory(session, 1, first.id)
                    else:
                        await service.set_memory_visibility(
                            session, requester_user_id=1, guild_id=10, memory_id=first.id, visibility="guild_shared",
                        )
                    cached = await _snapshot(service, session, user_id=1, guild_id=10)
                    self.assertNotIn(summary.summary, cached.rendered)
                    self.assertNotIn(summary, await self._active(session))
                    if operation == "forget":
                        self.assertIsNone(await session.get(Memory, summary.id))
                    retrieved = await service.retriever.retrieve(
                        session, requester_user_id=1, guild_id=10, query="Edits Python in Helix",
                        owner_user_ids=(1,), include_history=True,
                    )
                    self.assertNotIn(summary, retrieved)
                    await session.rollback()

    async def test_overview_requires_every_source_in_the_current_view(self) -> None:
        service = _service()
        now = datetime.now(timezone.utc)
        async with self.sessions() as session:
            await self._enable(session, 1, 2)
            editor = _row("Prefers Helix")
            language = _row("Uses Python", guild_id=20)
            other = _row("Prefers another editor", user_id=2)
            session.add_all([editor, language, other])
            await session.flush()
            overview = _row("Development overview", memory_kind="summary", tags=["pinned"],
                            source_memory_ids=[editor.id, language.id])
            session.add(overview)

            async def recall(query="", at=now):
                return await service.recall_for_prompt(
                    session, user_id=1, guild_id=10, query=query, now=at, include_history=True,
                )

            # The owner's direct search spans guilds, but the always-on view cannot.
            self.assertNotIn(overview.summary, (await recall())[0].user)
            self.assertEqual([overview], (await recall("overview"))[1])
            language.guild_id = 10
            self.assertIn(overview.summary, (await recall())[0].user)
            snapshot, hits = await recall("Helix")
            self.assertEqual([editor], hits)
            self.assertNotIn(overview.summary, snapshot.user)
            self.assertIn(language.summary, snapshot.user)

            overview.source_memory_ids = [editor.id, other.id]
            self.assertEqual([], (await recall("overview"))[1])
            overview.source_memory_ids = [editor.id, language.id]
            language.expires_at = now + timedelta(seconds=1)
            self.assertEqual([], (await recall("overview", language.expires_at))[1])
            self.assertNotIn(overview.summary, (await recall(at=language.expires_at))[0].user)

            language.expires_at = None
            language.last_confirmed_at = now - timedelta(days=400)
            self.assertEqual([overview], (await recall("overview"))[1])
            await service.prune_stale_memories(
                session, now=now, never_retrieved_older_than_days=180, stale_retrieved_older_than_days=365,
            )
            self.assertIsNone(await session.get(Memory, language.id))
            self.assertEqual([], (await recall("overview"))[1])
            self.assertNotIn(overview.summary, (await recall())[0].user)

    async def test_same_summary_with_new_value_supersedes_instead_of_reviving_current(self) -> None:
        service = _service()
        async with self.sessions() as session:
            await self._enable(session, 1)
            first = await self._put(service, session, _candidate("Helix"))
            assert first is not None
            replacement = await self._put(service, session, replace(_candidate("Zed"), summary=first.summary))
            assert replacement is not None
            self.assertNotEqual(first.id, replacement.id)
            self.assertEqual(MemoryStatus.SUPERSEDED.value, first.status)
            self.assertIsNotNone(first.valid_until)
            self.assertEqual(first.id, replacement.supersedes_id)
            self.assertEqual(["Zed"], [row.object_text for row in await self._active(session)])

    async def test_same_summary_under_another_key_is_rekeyed_not_duplicated(self) -> None:
        service = _service(embedding_model="fixture")
        async with self.sessions() as session:
            await self._enable(session, 1)
            first = await self._put(service, session, _candidate("Helix"), candidate_embedding=[0.1])
            moved = await self._put(
                service, session, _candidate("Helix", predicate="favorite_editor"), candidate_embedding=[0.9],
            )
            assert first is not None
            self.assertIs(first, moved)
            self.assertEqual(("favorite_editor", 2, [0.1]), (first.predicate, first.reinforcement_count, first.embedding))
            self.assertEqual([first], await self._active(session))
            self.assertEqual(1, len((await session.scalars(select(Memory))).all()))

    async def test_writes_never_touch_other_owner_or_guild_scopes(self) -> None:
        service = _service()
        shared = replace(_candidate("Helix"), suggested_visibility=MemoryVisibility.GUILD_SHARED)
        async with self.sessions() as session:
            await self._enable(session, 1, 2)
            other_user = await self._put(service, session, _candidate("Helix", predicate="other"), user_id=2)
            other_guild = await self._put(service, session, shared, guild_id=11)
            mine = await self._put(service, session, shared)

            rows = await self._active(session)
            assert mine is not None and other_user is not None and other_guild is not None
            self.assertEqual(3, len({row.id for row in rows}))
            self.assertEqual([1, 1, 1], [row.reinforcement_count for row in rows])
            self.assertEqual("other", other_user.predicate)
            self.assertEqual((11, "guild:11:user:1"), (other_guild.guild_id, other_guild.subject_key))
            self.assertIsNone(mine.supersedes_id)

    async def test_sensitive_and_opted_out_candidates_write_nothing(self) -> None:
        service = _service()
        async with self.sessions() as session:
            # Sensitivity is gated before the opt-in lookup, so not even a settings row is created.
            self.assertIsNone(await self._put(service, session, _candidate("password hunter2")))
            self.assertEqual([], (await session.scalars(select(UserSettings))).all())
            await self._enable(session, 1, enabled=False)
            # A precomputed candidate re-checks opt-in at write time.
            self.assertIsNone(await self._put(service, session, _candidate("Zed")))
            # Opt-out wins over an invalid explicit scope instead of raising.
            self.assertIsNone(await self._put(service, session, _candidate("Helix"), guild_id=None, visibility="lore"))
            self.assertEqual([], (await session.scalars(select(Memory))).all())

    async def test_retrieval_excludes_inactive_and_uses_related_entities(self) -> None:
        now = datetime.now(timezone.utc)
        async with self.sessions() as session:
            await self._enable(session, 1)
            related = _row(
                "Builds a Discord assistant", category="project", subject_key="user:1", predicate="current_project",
                object_text="Builds a Discord assistant", related_entities=["nycti"], valid_from=now,
                last_confirmed_at=now,
            )
            session.add_all([
                related,
                _row("Old Nycti architecture", category="project", status="superseded", tags=["nycti"], confidence=1.0),
                _row("Temporary Nycti task", category="project", memory_kind="working", tags=["nycti"],
                     confidence=1.0, expires_at=now - timedelta(minutes=1)),
            ])
            await session.flush()
            selected = await MemoryRetriever(cast(Settings, _settings())).retrieve(
                session, requester_user_id=1, guild_id=10, query="Nycti", owner_user_ids=(1,),
            )
            self.assertEqual([related], selected)

    async def test_background_consolidation_creates_bounded_summary_and_cooldown(self) -> None:
        now = datetime.now(timezone.utc)
        client = _ConsolidationLLMClient()
        service = _service(client)
        async with self.sessions() as session:
            await self._enable(session, 1)
            session.add_all([
                _row(summary, category="project", subject_key="user:1", predicate=predicate, object_text=summary,
                     valid_from=now, last_confirmed_at=now, updated_at=now)
                for predicate, summary in (
                    ("current_project", "Builds Nycti"),
                    ("primary_language", "Uses Python"),
                    ("code_style", "Prefers small modules"),
                )
            ])
            guild_lore = _lore(
                "Calls failed deploys moon launches", subject_key="guild:10", predicate="deploy_name",
                object_text="moon launches", valid_from=now, last_confirmed_at=now, updated_at=now,
            )
            session.add(guild_lore)
            await session.flush()

            plan = await service.consolidation.prepare(session, user_id=1, guild_id=10, now=now)
            self.assertIsNotNone(plan)
            decision, result = await service.consolidation.generate(plan)
            consolidated = await service.consolidation.apply(session, plan=plan, decision=decision)
            skipped = await service.consolidation.prepare(session, user_id=1, guild_id=10, now=now + timedelta(minutes=1))

            assert consolidated is not None and result is not None
            self.assertEqual(MemoryKind.SUMMARY.value, consolidated.memory_kind)
            self.assertEqual(3, len(consolidated.source_memory_ids or []))
            self.assertNotIn(guild_lore.id, consolidated.source_memory_ids or [])
            self.assertEqual(["nycti", "python"], consolidated.related_entities)
            self.assertIsNone(skipped)
            self.assertEqual(1, client.calls)

    async def test_consolidation_skips_missing_model_and_keeps_usage_for_invalid_ids(self) -> None:
        response = SimpleNamespace(text='{"should_consolidate": true, "summary": "Prefers tea", "source_ids": null}')
        client = SimpleNamespace(complete_chat=AsyncMock(return_value=response))
        service = _service(client)
        service.consolidation.settings = SimpleNamespace()
        plan = SimpleNamespace(user_id=1, sources=())
        self.assertEqual((None, None), await service.consolidation.generate(plan))
        client.complete_chat.assert_not_awaited()
        service.consolidation.settings = _settings()
        self.assertEqual((None, response), await service.consolidation.generate(plan))
        client.complete_chat.assert_awaited_once()

    async def test_invalid_source_ids_reject_the_entire_consolidation(self) -> None:
        response = SimpleNamespace(text="")
        service = _service(SimpleNamespace(complete_chat=AsyncMock(return_value=response)))
        plan = SimpleNamespace(user_id=1, sources=tuple(
            SimpleNamespace(id=i, summary="Likes tea", predicate="preference", memory_kind="fact") for i in (1, 2)
        ))
        for ids in ([1, 2, 99], [1, 2, 1], [1, 2, True], [1, 2, {}]):
            with self.subTest(ids=ids):
                response.text = json.dumps({"should_consolidate": True, "summary": "Prefers tea", "source_ids": ids})
                self.assertEqual((None, response), await service.consolidation.generate(plan))

    async def test_optional_enrichment_failures_do_not_abort_memory_transaction(self) -> None:
        now = datetime.now(timezone.utc)
        failing = SimpleNamespace(
            is_model_available=lambda _model: True,
            complete_chat=AsyncMock(side_effect=RuntimeError("provider unavailable")),
        )
        service = _service(failing)
        async with self.sessions() as session:
            await self._enable(session, 1)
            session.add_all([
                _row(f"Durable fact {index}", category="project", subject_key="user:1", predicate=f"fact_{index}",
                     valid_from=now, last_confirmed_at=now, updated_at=now)
                for index in range(3)
            ])
            await session.flush()
            plan = await service.consolidation.prepare(session, user_id=1, guild_id=10, now=now)
            self.assertIsNotNone(plan)
            self.assertEqual((None, None), await service.consolidation.generate(plan))
            await session.commit()
            self.assertEqual(3, len((await session.scalars(select(Memory))).all()))


if __name__ == "__main__":
    unittest.main()
