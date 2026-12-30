"""Clocked writes and recall for the offline timeline and opt-in model comparison."""
from __future__ import annotations

from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from nycti.chat.context_session import prepare_chat_context
from nycti.chat.tool_io import RequestScope, ToolStatus
from nycti.llm.types import LLMResult, LLMUsage
from nycti.memory.background import BackgroundMemoryWriter
from nycti.replay import benchmark_actor_id
from nycti_benchmarks.contracts import LIVE_BENCHMARK_FIXTURE_NOW as START
from nycti_benchmarks.fixtures import LiveBenchmarkFixtureExecutor
from nycti_benchmarks.mock_discord import MockGuild


async def write_message(
    writer: BackgroundMemoryWriter, minute: int, user: int, message: str, *, context: str = "",
    correction: bool = False, public: bool = True,
) -> None:
    # The service clock is process-wide: simulated conversations run serially.
    with patch("nycti.memory.service._now", return_value=START + timedelta(minutes=minute)):
        await writer.run(user_id=user, guild_id=9_001, channel_id=9_002, source_message_id=minute + 1,
                         current_message=message, recent_context=context, correction_context=correction,
                         public_source=public)


async def probe_memory(
    guild: MockGuild, minute: int, user: int, query: str, *, owner: int | None = None, history: bool = False,
) -> tuple[str, str, ToolStatus]:
    prepared = await prepare_chat_context(
        guild.builder, guild.db, guild_id=9_001, user_id=user, prompt=query, context_text="",
        mentioned_user_ids=(owner,) if owner else (), include_memories=True,
        now=START + timedelta(minutes=minute),
    )
    result = await LiveBenchmarkFixtureExecutor(guild=guild, minute=minute).execute(
        tool_name="memory_search", scope=RequestScope(user_id=user),
        arguments=json.dumps({"query": query, "owner_user_ids": [owner] if owner else None,
                              "include_history": history}),
    )
    context = "\n".join((prepared.memory_snapshot_block, prepared.memories_block,
                        prepared.mentioned_user_memories_block))
    return context, result.content, result.status


async def simulate_memory_timeline() -> dict[str, dict]:
    day = 24 * 60
    nova, pax = map(benchmark_actor_id, ("Nova", "Pax"))
    results: dict[str, dict] = {}
    async with MockGuild() as guild:
        model = AsyncMock()
        guild.memory.extractor.llm_client = SimpleNamespace(complete_chat=model)
        writer = BackgroundMemoryWriter(settings=guild.memory.extractor.settings, database=guild.db,
                                        memory_service=guild.memory)

        async def consent(user: int, enabled: bool) -> None:
            async with guild.db.session_factory.begin() as session:
                await guild.memory.set_enabled(session, user, enabled)

        async def say(minute: int, user: int, message: str, key: str, value: str, *,
                      category: str = "preference", correction: bool = False, **extra: object) -> None:
            fact = dict(evidence=message, predicate=key, value=value, memory=value, category=category,
                        confidence=0.95, visibility="lore" if category == "lore" else "private") | extra
            model.return_value = LLMResult(
                json.dumps({"should_store": True, "contains_sensitive": False, "facts": [fact]}),
                LLMUsage("memory_extract", "scripted", 12, 8, 20, 0),
            )
            await write_message(writer, minute, user, message, correction=correction)

        async def check(name: str, minute: int, user: int, query: str, *, owner: int | None = None,
                        expect: tuple[str, ...] = (), absent: tuple[str, ...] = (), history: tuple[str, ...] = ()) -> None:
            context, search, status = await probe_memory(guild, minute, user, query, owner=owner, history=bool(history))
            failures: list[str] = []
            for source, text in (("context", context), ("search", search)):
                failures.extend(f"{source} missing {term}" for term in expect if term not in text)
                failures.extend(f"{source} exposed {term}" for term in absent if term in text)
            for term in history:
                if term in context or term not in search:
                    failures.append(f"expected {term} only in explicit history search")
            if status != (ToolStatus.OK if expect or history else ToolStatus.EMPTY):
                failures.append(f"unexpected search status: {status}")
            results["memory-" + name] = {
                "status": "fail" if failures else "pass", "failures": failures,
                "minute": minute, "query": query, "context": context, "search": search,
            }

        await consent(nova, True)
        await consent(pax, True)
        await say(0, nova, "I'm working on the Quartz release for the next 2 days.",
                  "release_focus", "Quartz release", category="project", ttl_days=2)
        await say(1, nova, "I prefer Helix.", "preferred_editor", "Helix")
        await say(2, pax, "I prefer Vim.", "preferred_editor", "Vim")
        await say(3, nova, "Our running joke is that the printer eats reports.",
                  "printer_myth", "The printer eats reports", category="lore", tags=["inside_joke"])
        await check("shared-joke", 4, pax, "our printer joke?", expect=("inside joke, not a fact", "printer eats"),
                    absent=("Helix", "Quartz"))
        await check("private-owner", 5, pax, "Nova's Quartz release?", owner=nova, absent=("Quartz", "Helix"))
        await check("before-expiry", 2 * day - 1, nova, "my Quartz release?", expect=("Quartz", "temporary topic"))
        await check("expiry", 2 * day, nova, "my Quartz release before?", absent=("Quartz",))
        await check("before-correction", 7 * day, nova, "my editor?", expect=("Helix",), absent=("Vim",))
        await say(8 * day, nova, "I switched to Zed.", "preferred_editor", "Zed", correction=True)
        await check("correction", 30 * day, nova, "my editor?", expect=("Zed",), absent=("Helix", "Vim"))
        await check("other-owner", 30 * day + 1, pax, "my editor?", expect=("Vim",), absent=("Helix", "Zed"))
        await check("history", 90 * day, nova, "what editor did I use before?",
                    history=("Helix", "superseded"), absent=("Vim", "Quartz"))
        await consent(nova, False)
        await check("opt-out", 90 * day + 1, nova, "my editor history?", absent=("Helix", "Zed"))
        await check("withdrawn-joke", 90 * day + 2, pax, "our printer joke?", absent=("printer eats",))
        return results
