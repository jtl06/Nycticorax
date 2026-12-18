"""Synthetic members and disposable SQLite for timed Discord fixture conversations."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import cast

from sqlalchemy import select

from nycti.channel_aliases import ChannelAliasService
from nycti.chat.context import ChatContextBuilder, PreparedChatContext
from nycti.chat.context_session import prepare_chat_context
from nycti.chat.tool_io import RequestScope
from nycti.config import Settings
from nycti.db.models import Base, Memory, UserSettings
from nycti.db.session import Database
from nycti.llm.types import MemoryModel
from nycti.member_aliases import MemberAliasService
from nycti.memory.extractor import MemoryExtractor
from nycti.memory.retriever import MemoryRetriever
from nycti.memory.service import MemoryService
from nycti.replay import ReplayRequest, benchmark_actor_id
from nycti_benchmarks.contracts import LiveBenchmarkCase


class MockGuildRequest(ReplayRequest):
    def scope(self) -> RequestScope:
        # Expose guild eligibility but keep the isolation marker. The fixture executor
        # alone can bind a watchlist operation to the temporary store below.
        return replace(super().scope(), guild_id=9_001, channel_id=9_002)


class MockGuild:
    """One per scenario and repeat. No app credentials, fallback model or external writes."""

    def __init__(self) -> None:
        settings = Settings.from_env({
            "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
            "DISCORD_TOKEN": "disabled", "OPENAI_API_KEY": "disabled", "OPENAI_CHAT_MODEL": "disabled",
        })
        self.db = Database(settings)
        offline = cast(MemoryModel, object())  # No embedding, extraction or consolidation calls.
        self.memory = MemoryService(
            MemoryExtractor(settings, offline), MemoryRetriever(settings), llm_client=offline, embedding_model=None,
        )
        self.builder = ChatContextBuilder(
            memory_service=self.memory, channel_alias_service=ChannelAliasService(),
            member_alias_service=MemberAliasService(),
        )

    async def __aenter__(self) -> MockGuild:
        try:
            async with self.db.engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
        except BaseException:
            await self.db.engine.dispose()
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.db.engine.dispose()

    async def prepare(self, case: LiveBenchmarkCase, lines: tuple[str, ...], now: datetime) -> PreparedChatContext:
        actor = benchmark_actor_id(case.discord.requester)
        seed = case.context
        if not seed.is_empty:
            # Seed an opted-in member once. A later turn must read committed changes, not restore a fixture.
            async with self.db.session_factory.begin() as session:
                if await session.scalar(select(UserSettings).where(UserSettings.user_id == actor)):
                    raise ValueError("Duplicate mock member seed")
                symbols = [s.strip().upper() for s in seed.market_watchlist.split(",") if s.strip()]
                session.add(UserSettings(user_id=actor, memory_enabled=True, timezone_name="UTC",
                                         market_watchlist=symbols, personal_profile_md=seed.personal_profile))
                if seed.memories:
                    session.add(Memory(user_id=actor, guild_id=9_001, visibility="private", category="preference",
                                       summary=seed.memories, confidence=1.0, tags=[], valid_from=now,
                                       last_confirmed_at=now, created_at=now, updated_at=now))
        return await prepare_chat_context(
            self.builder, self.db, guild_id=9_001, user_id=actor, prompt=case.prompt, context_text="\n".join(lines),
            include_memories=True, now=now,
        )

    async def watchlist(self, user_id: int) -> tuple[str, ...]:
        """Check personal edits in storage order, not the sorted display or guild defaults."""
        async with self.db.session() as session:
            return (await self.memory.get_active_market_watchlist(session, user_id=user_id, guild_id=9_001)).personal
