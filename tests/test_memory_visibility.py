from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import cast
import unittest
from unittest.mock import patch

from sqlalchemy import text, true, update
from db_fakes import DatabaseCase

from nycti.config import Settings
from nycti.db.models import Memory, UserSettings
from nycti.db.session import Database
from nycti.memory.retriever import MemoryRetriever
from nycti.memory.extractor import MemoryCandidate
from nycti.memory.service import MemoryService
from nycti.memory.queries import MemoryAccess, load_candidates
from nycti.memory.visibility import MemoryVisibility
from nycti.memory.maintenance import repair_memory_store
from nycti.memory.watchlists import apply_watchlist_action


class _UnusedExtractor:
    pass


class _UnusedLLMClient:
    pass


class _CandidateExtractor:
    async def extract_many(self, **_kwargs):  # type: ignore[no-untyped-def]
        return (
            [MemoryCandidate(
                summary="Calls broken deploys moon launches",
                category="lore",
                confidence=0.95,
                tags=["deploy"],
                source_excerpt="We always call broken deploys moon launches.",
                suggested_visibility=MemoryVisibility.LORE,
            )],
            None,
        )


def _memory_service(*, limit: int = 10, extractor: object | None = None) -> MemoryService:
    retriever_settings = cast(Settings, SimpleNamespace(memory_retrieval_limit=limit))
    return MemoryService(
        cast(object, extractor or _UnusedExtractor()),  # type: ignore[arg-type]
        MemoryRetriever(retriever_settings),
        llm_client=cast(object, _UnusedLLMClient()),  # type: ignore[arg-type]
        embedding_model=None,
    )


# (case name, visibility, owner, memory guild, requester, requester guild, expected)
READ_POLICY_CASES: tuple[tuple[str, object, int, int, int, int | None, bool], ...] = (
    ("private_owner_any_guild", "private", 1, 10, 1, 20, True),
    ("private_non_owner_same_guild", "private", 1, 10, 2, 10, False),
    ("unknown_scope_fails_closed", "public", 1, 10, 1, 10, False),
    *(
        row
        for visibility in (MemoryVisibility.GUILD_SHARED, MemoryVisibility.LORE)
        for row in (
            (f"{visibility.value}_same_guild", visibility, 1, 10, 2, 10, True),
            (f"{visibility.value}_other_guild", visibility, 1, 10, 2, 20, False),
            (f"{visibility.value}_no_guild", visibility, 1, 10, 2, None, False),
        )
    ),
)


NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def _row(visibility: object, owner: int = 1, guild: int | None = 10, **fields: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "visibility": visibility, "user_id": owner, "guild_id": guild,
        "memory_kind": "fact", "category": "preference",
        "status": "active", "valid_from": None, "valid_until": None, "expires_at": None,
    }
    values.update(fields)
    return SimpleNamespace(**values)


_SNAPSHOT = MemoryAccess(1, 10, frozenset({MemoryVisibility.PRIVATE}), private_guild_bound=True)
# (case name, access, row, include history, expected): rows the SQL pools should never return.
GATE_CASES: tuple[tuple[str, MemoryAccess, SimpleNamespace, bool, bool], ...] = (
    ("other_server_topic", MemoryAccess(1, 11),
     _row("private", memory_kind="working", category="project"), False, False),
    ("dm_topic_in_server", MemoryAccess(1, 10),
     _row("private", guild=None, memory_kind="working", category="plan"), False, False),
    ("personal_style", MemoryAccess(1, 11), _row("private", memory_kind="working"), False, True),
    ("expired_window", MemoryAccess(1, 10), _row("private", expires_at=NOW), False, False),
    ("not_yet_valid", MemoryAccess(1, 10), _row("private", valid_from=NOW + timedelta(seconds=1)), False, False),
    ("superseded_without_history", MemoryAccess(1, 10), _row("private", status="superseded"), False, False),
    ("superseded_as_history", MemoryAccess(1, 10), _row("private", status="superseded"), True, True),
    ("expired_status_is_never_history", MemoryAccess(1, 10), _row("private", status="expired"), True, False),
    ("lapsed_active_row_is_never_history", MemoryAccess(1, 10), _row("private", expires_at=NOW), True, False),
    ("expired_history", MemoryAccess(1, 10), _row("private", status="superseded", expires_at=NOW), True, False),
    ("owner_filter", MemoryAccess(1, 10, owners=(2,)), _row("private"), False, False),
    ("scope_filter", MemoryAccess(1, 10, frozenset({MemoryVisibility.LORE})), _row("guild_shared", owner=2),
     False, False),
    ("guild_view_has_no_private_rows", MemoryAccess(None, 10), _row("private"), False, False),
    ("snapshot_private_is_guild_bound", _SNAPSHOT, _row("private", guild=20), False, False),
    ("snapshot_private_includes_dm_rows", _SNAPSHOT, _row("private", guild=None), False, True),
)


class MemoryAccessGateTests(unittest.TestCase):
    def test_read_policy_is_owner_or_same_guild_and_fails_closed(self) -> None:
        for name, visibility, owner, memory_guild, requester, requester_guild, expected in READ_POLICY_CASES:
            with self.subTest(name):
                access = MemoryAccess(requester, requester_guild)
                self.assertEqual(expected, access.visible_scope(_row(visibility, owner, memory_guild), NOW) is not None)

    def test_gate_rejects_rows_the_query_should_have_excluded(self) -> None:
        for name, access, row, include_history, expected in GATE_CASES:
            with self.subTest(name):
                self.assertEqual(expected, access.visible_scope(row, NOW, include_history=include_history) is not None)


def _keyboard_memory(guild_id: int, user_id: int, visibility: str, category: str, summary: str) -> Memory:
    return Memory(
        guild_id=guild_id,
        user_id=user_id,
        visibility=visibility,
        category=category,
        summary=summary,
        tags=["keyboard"],
        confidence=0.9,
        created_at=datetime.now(timezone.utc),
    )


class MemoryVisibilityDatabaseTests(DatabaseCase):
    async def test_watchlist_and_correction_hints_use_current_values_after_another_session_commits(self):
        async with self.sessions() as original:
            ticker = _keyboard_memory(10, 1, "private", "preference", "Follows ABC")
            ticker.predicate, ticker.object_text = "stock_ticker_interest_abc", "ABC"
            preference = _keyboard_memory(10, 1, "private", "preference", "Uses a keyboard")
            preference.predicate = "old_keyboard"
            original.add_all([UserSettings(user_id=1, memory_enabled=True), ticker, preference])
            await original.commit()

            async with self.sessions() as other:
                await other.execute(update(Memory).where(Memory.id == ticker.id).values(
                    object_text="DEF", predicate="stock_ticker_interest_def", summary="Follows DEF",
                ))
                await other.execute(update(Memory).where(Memory.id == preference.id).values(predicate="keyboard_layout"))
                await other.commit()

            self.assertEqual(ticker.object_text, "ABC")  # The identity map still holds the original.
            hints = await _memory_service().extraction_keys(original, user_id=1, guild_id=10, message="keyboard")
            self.assertEqual(("private:keyboard_layout",), hints)
            basket = await apply_watchlist_action(original, user_id=1, guild_id=10, action="add", symbols=("XYZ",))
            self.assertEqual(("DEF", "XYZ"), basket.personal)
            await original.commit()
        async with self.sessions() as check:
            self.assertEqual(["DEF", "XYZ"], (await check.get(UserSettings, 1)).market_watchlist)

    async def test_legacy_null_category_survives_repair_and_recall(self):
        async with self.sessions() as session:
            session.add_all([UserSettings(user_id=1, memory_enabled=True), UserSettings(user_id=2, memory_enabled=True),
                             _keyboard_memory(10, 1, "guild_shared", "other", "Uses a keyboard")])
            await session.flush()
            # A legacy table may predate the NOT NULL constraint.
            await session.execute(text("CREATE TEMP TABLE memories AS SELECT * FROM main.memories"))
            await session.execute(text("UPDATE memories SET category = NULL"))
            await repair_memory_store(session, now=datetime.now(timezone.utc))
            blocks, _ = await _memory_service().recall_for_prompt(session, user_id=2, guild_id=10, query="")
            self.assertFalse(blocks.rendered)
            matches = await _memory_service().search_memories(session, requester_user_id=2, guild_id=10, query="keyboard")
            self.assertEqual(["Uses a keyboard"], [m.summary for m in matches])

    async def test_broadened_sql_cannot_leak_hints_watchlists_or_recall(self) -> None:
        service = _memory_service()
        async with self.sessions() as session:
            session.add_all(UserSettings(user_id=owner, memory_enabled=True) for owner in (1, 2))
            for owner, guild, scope, key, value in (
                (1, 10, "private", "editor", "Helix"),
                (2, 10, "private", "language", "Python"),
                (2, 11, "lore", "deploy_name", "Launch"),
                (2, 10, "private", "stock_ticker_interest_nvda", "NVDA"),
                (2, 10, "guild_shared", "shared_market_report_ticker_amd", "AMD"),
                (2, 11, "guild_shared", "shared_market_report_ticker_mu", "MU"),
            ):
                session.add(Memory(
                    user_id=owner, guild_id=guild, visibility=scope, category="preference", predicate=key,
                    object_text=value, summary=f"Preference: {value}", confidence=0.9,
                ))
            await session.flush()
            with patch.object(MemoryAccess, "pools", return_value=[true()]):
                hints = await service.extraction_keys(session, user_id=1, guild_id=10, message="I changed editor")
                basket = await service.get_active_market_watchlist(session, user_id=1, guild_id=10)
                hits = await service.search_memories(session, requester_user_id=1, guild_id=10, query="preference")
            self.assertEqual(("private:editor",), hints)
            self.assertEqual(((), ("AMD",)), (basket.personal, basket.shared))
            self.assertCountEqual(["Helix", "AMD"], [row.object_text for row in hits])

    async def test_closed_rows_obey_expiry_and_snapshot_scope(self) -> None:
        async with self.sessions() as session:
            session.add(UserSettings(user_id=1, memory_enabled=True))
            past = NOW - timedelta(minutes=5)
            for label, guild, expiry in (("here", 10, None), ("dm", None, None), ("elsewhere", 20, None),
                                         ("expired", 10, NOW)):
                session.add(Memory(user_id=1, guild_id=guild, category="plan", summary=label, confidence=0.9,
                                   status="superseded", valid_until=past, expires_at=expiry))
            await session.flush()
            rows = await load_candidates(session, _SNAPSHOT, NOW, include_history=True)
            self.assertEqual({"here", "dm"}, {m.summary for m in rows})

    async def test_fresh_memory_defaults_private(self) -> None:
        async with self.sessions() as session:
            memory = Memory(
                guild_id=10,
                channel_id=20,
                user_id=1,
                category="project",
                summary="Builds a keyboard",
                tags=[],
                confidence=0.9,
            )
            session.add(memory)
            await session.flush()
            self.assertEqual(MemoryVisibility.PRIVATE.value, memory.visibility)

    async def test_lightweight_migration_marks_legacy_rows_private(self) -> None:
        settings = Settings(
            discord_token="discord-token",
            openai_api_key="openai-key",
            database_url="sqlite+aiosqlite:///:memory:",
        )
        database = Database(settings)
        try:
            async with database.engine.begin() as connection:
                await connection.execute(
                    text("CREATE TABLE memories (id INTEGER PRIMARY KEY, summary TEXT NOT NULL)")
                )
                await connection.execute(
                    text("INSERT INTO memories (id, summary) VALUES (1, 'legacy memory')")
                )

            await database.init_models()

            async with database.engine.connect() as connection:
                row = (
                    await connection.execute(
                        text(
                            "SELECT visibility, memory_kind, status, reinforcement_count "
                            "FROM memories WHERE id = 1"
                        )
                    )
                ).one()
            self.assertEqual(MemoryVisibility.PRIVATE.value, row.visibility)
            self.assertEqual("fact", row.memory_kind)
            self.assertEqual("active", row.status)
            self.assertEqual(1, row.reinforcement_count)
        finally:
            await database.engine.dispose()

    async def test_search_api_returns_only_requester_visible_enabled_memories(self) -> None:
        async with self.sessions() as session:
            session.add_all(
                [
                    UserSettings(user_id=1, memory_enabled=True),
                    UserSettings(user_id=2, memory_enabled=True),
                    UserSettings(user_id=3, memory_enabled=False),
                ]
            )
            session.add_all(
                [
                    _keyboard_memory(10, 1, "private", "preference", "Likes mechanical keyboards"),
                    _keyboard_memory(10, 2, "private", "preference", "Owns a private keyboard prototype"),
                    _keyboard_memory(10, 2, "guild_shared", "project", "Building the shared keyboard guide"),
                    _keyboard_memory(10, 2, "lore", "lore", "Won the guild keyboard tournament"),
                    _keyboard_memory(20, 2, "guild_shared", "project", "Other guild keyboard guide"),
                    _keyboard_memory(10, 3, "guild_shared", "project", "Disabled owner's keyboard guide"),
                ]
            )
            await session.flush()

            service = _memory_service()
            shared_visible = {"Building the shared keyboard guide", "Won the guild keyboard tournament"}
            requester_visible = {"Likes mechanical keyboards", *shared_visible}
            with self.subTest("search_memories"):
                selected = await service.search_memories(
                    session, requester_user_id=1, guild_id=10, query="keyboard"
                )
                self.assertEqual(requester_visible, {memory.summary for memory in selected})
            with self.subTest("recall_for_prompt"):
                _, automatic = await service.recall_for_prompt(
                    session, user_id=1, guild_id=10, query="keyboard"
                )
                self.assertEqual(requester_visible, {memory.summary for memory in automatic})
            with self.subTest("mentioned member uses the same visibility filter and result budget"):
                for item in automatic:
                    if item.visibility == "guild_shared":
                        item.subject_key = "guild:10:user:2"
                _, related = await service.recall_for_prompt(
                    session, user_id=1, guild_id=10, query="keyboard", related_user_ids=[2], limit=1,
                )
                self.assertEqual(1, len(related))
                self.assertEqual("Building the shared keyboard guide", related[0].summary)

    async def test_visibility_changes_are_owner_only_and_guild_bound(self) -> None:
        async with self.sessions() as session:
            memory = Memory(
                guild_id=10,
                user_id=1,
                category="lore",
                summary="Keyboard lore",
                tags=["keyboard"],
                confidence=0.9,
            )
            session.add(memory)
            await session.flush()
            service = _memory_service()

            for name, requester, guild in (("non_owner", 2, 10), ("wrong_guild", 1, 20)):
                with self.subTest(name):
                    denied = await service.set_memory_visibility(
                        session,
                        requester_user_id=requester,
                        memory_id=memory.id,
                        visibility="lore",
                        guild_id=guild,
                    )
                    self.assertIsNone(denied)
            updated = await service.set_memory_visibility(
                session,
                requester_user_id=1,
                memory_id=memory.id,
                visibility="lore",
                guild_id=10,
            )

            self.assertIs(memory, updated)
            self.assertEqual("lore", memory.visibility)
            self.assertEqual("lore", memory.memory_kind)
            self.assertEqual("guild:10", memory.subject_key)

    async def test_background_candidate_can_store_explicit_group_lore(self) -> None:
        async with self.sessions() as session:
            session.add(UserSettings(user_id=1, memory_enabled=True))
            await session.flush()
            service = _memory_service(extractor=_CandidateExtractor())

            candidates, _ = await service.extractor.extract_many(
                current_message="We always call broken deploys moon launches.", recent_context="",
            )
            memory = await service.store_memory_candidate(
                session, candidate=candidates[0],
                user_id=1,
                guild_id=10,
                channel_id=20,
                source_message_id=30,
            )

            self.assertIsNotNone(memory)
            assert memory is not None
            self.assertEqual(MemoryVisibility.LORE.value, memory.visibility)


if __name__ == "__main__":
    unittest.main()
