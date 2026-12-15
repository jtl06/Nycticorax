from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import cast
import unittest

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from nycti.config import Settings
from nycti.db.models import Base, Memory, UserSettings
from nycti.db.session import Database
from nycti.memory.retriever import MemoryRetriever
from nycti.memory.extractor import MemoryCandidate
from nycti.memory.service import MemoryService
from nycti.memory.visibility import MemoryVisibility, can_read_memory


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


class MemoryVisibilityPolicyTests(unittest.TestCase):
    def test_read_policy_is_owner_or_same_guild_and_fails_closed(self) -> None:
        for name, visibility, owner, memory_guild, requester, requester_guild, expected in READ_POLICY_CASES:
            with self.subTest(name):
                self.assertEqual(
                    expected,
                    can_read_memory(
                        visibility=visibility,  # type: ignore[arg-type]
                        owner_user_id=owner,
                        memory_guild_id=memory_guild,
                        requester_user_id=requester,
                        requester_guild_id=requester_guild,
                    ),
                )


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


class MemoryVisibilityDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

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
            with self.subTest("retrieve_relevant"):
                automatic = await service.retrieve_relevant(
                    session, user_id=1, requester_user_id=1, guild_id=10, query="keyboard"
                )
                self.assertEqual(requester_visible, {memory.summary for memory in automatic})
            with self.subTest("retrieve_relevant_for_users"):
                related = await service.retrieve_relevant_for_users(
                    session, user_ids=(2,), requester_user_id=1, guild_id=10, query="keyboard"
                )
                self.assertEqual(shared_visible, {memory.summary for memory in related[2]})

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

            candidates, _ = await service.generate_memory_candidates(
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
