from __future__ import annotations

import logging
import os
import tempfile
from collections import ChainMap
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

from nycti.agent import Agent
from nycti.browser import BrowserClient
from nycti.channel_aliases import ChannelAliasService
from nycti.chat.context import ChatContextBuilder
from nycti.chat.deep_research_integration import build_web_research_service
from nycti.chat.orchestrator import ChatOrchestrator
from nycti.chat.run_telemetry import AgentRunTelemetryWriter
from nycti.chat.tool_runner import ToolRunner
from nycti.chat.tools.executor import ChatToolExecutor
from nycti.config import Settings
from nycti.db.session import Database
from nycti.llm.client import OpenAIClient
from nycti.llm.token_quota import DailyTokenQuota
from nycti.member_aliases import MemberAliasService
from nycti.memory.extractor import MemoryExtractor
from nycti.memory.retriever import MemoryRetriever
from nycti.memory.service import MemoryService
from nycti.procedures import ProcedureMemoryService
from nycti.reminders.service import ReminderService
from nycti.tavily.client import TavilyClient
from nycti.twelvedata.client import TwelveDataClient
from nycti.vision import VisionContextService
from nycti.yahoo import YahooFinanceClient
from nycti.youtube import YouTubeTranscriptClient

if TYPE_CHECKING:
    from nycti.bot import NyctiBot

LOGGER = logging.getLogger(__name__)


def build_llm_client(settings: Settings, database: Database) -> OpenAIClient:
    """Build the production LLM client with its optional daily quota and Claude budget."""
    token_quota = DailyTokenQuota(
        database,
        budgets=dict(settings.openai_daily_token_budgets),
        fallback_model=settings.openai_daily_token_fallback_model or "",
        fallback_reasoning_effort=settings.openai_daily_token_fallback_reasoning_effort or "high",
    ) if settings.openai_daily_token_budgets else None
    llm_client = OpenAIClient(settings, token_quota=token_quota)
    if settings.anthropic_chat_profile:
        from nycti.llm.claude_budget import WINDOW, ClaudeBudget

        llm_client.claude_budget = ClaudeBudget(database, settings.anthropic_credit_usd)
        LOGGER.info(
            "Claude foreground profile=%s credit_usd=%d rolling_limit_usd=%.2f window_days=%d overflow=%s",
            settings.anthropic_chat_profile, settings.anthropic_credit_usd,
            llm_client.claude_budget.limit / 1_000_000, WINDOW // 86400, settings.openai_chat_model,
        )
    return llm_client


def build_nycti_bot(*, settings: Settings, database: Database, llm_client: OpenAIClient) -> NyctiBot:
    from nycti.bot import NyctiBot

    return NyctiBot(settings=settings, database=database, llm_client=llm_client)


def build_agent(
    *, settings: Settings, database: Database, llm_client: OpenAIClient, discord_client: NyctiBot | None = None,
) -> Agent:
    """Build the shared production agent graph used by every execution mode."""
    memory_service = MemoryService(
        extractor=MemoryExtractor(settings, llm_client), retriever=MemoryRetriever(settings),
        llm_client=llm_client, embedding_model=settings.openai_embedding_model,
    )
    aliases = ChannelAliasService()
    tavily = TavilyClient(settings.tavily_api_key, search_depth=settings.tavily_search_depth)
    executor = ChatToolExecutor(
        bot=discord_client, settings=settings, database=database, llm_client=llm_client,
        market_data_client=TwelveDataClient(settings.twelve_data_api_key, base_url=settings.twelve_data_base_url),
        yahoo_finance_client=YahooFinanceClient(),
        tavily_client=tavily,
        deep_research_service=build_web_research_service(settings, llm_client, tavily),
        browser_client=BrowserClient(
            enabled=settings.browser_tool_enabled, timeout_seconds=settings.browser_tool_timeout_seconds,
            headless=settings.browser_tool_headless, allow_headed=settings.browser_tool_allow_headed,
        ),
        youtube_client=YouTubeTranscriptClient(
            enabled=settings.youtube_transcript_enabled, timeout_seconds=settings.youtube_transcript_timeout_seconds,
        ),
        memory_service=memory_service, channel_alias_service=aliases, reminder_service=ReminderService(),
    )
    procedures = (
        ProcedureMemoryService(settings=settings, llm_client=llm_client) if settings.procedural_memory_enabled else None
    )
    return Agent(
        settings=settings, database=database,
        context_builder=ChatContextBuilder(
            memory_service=memory_service, channel_alias_service=aliases,
            member_alias_service=MemberAliasService(), procedure_memory_service=procedures,
        ),
        vision=VisionContextService(settings, llm_client),
        orchestrator=ChatOrchestrator(
            settings=settings, llm_client=llm_client, tool_runner=ToolRunner(executor),
            telemetry_writer=AgentRunTelemetryWriter(database),
        ),
        emoji_prompt=discord_client.emoji_prompt if discord_client is not None else None,
    )


@asynccontextmanager
async def isolated_agent(
    *, model: str | None = None, reasoning_effort: str | None = None, service_tier: str | None = None,
) -> AsyncIterator[Agent]:
    """Run a benchmark or smoke request without touching the configured database."""
    async with AsyncExitStack() as stack:
        directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="nycti-test-"))
        # Settings loads .env lazily. Overlay the database without changing process state.
        base = Settings.from_env(ChainMap({"DATABASE_URL": f"sqlite+aiosqlite:///{directory}/test.db"}, os.environ))
        settings = replace(
            base, error_debug_channel_id=None, persist_bad_bot_diagnostics=False,
            openai_daily_token_budgets=(), openai_daily_token_fallback_model=None,
            openai_daily_token_fallback_reasoning_effort=None,
            openai_chat_model=model or base.openai_chat_model,
            openai_reasoning_effort=reasoning_effort or base.openai_reasoning_effort,
            openai_service_tier=service_tier if service_tier is not None else base.openai_service_tier,
        )
        database = Database(settings)
        stack.push_async_callback(database.engine.dispose)
        await database.init_models()
        client = OpenAIClient(settings)
        current: OpenAIClient | None = client
        while current is not None:
            stack.push_async_callback(current.client.close)
            if current.embedding_client is not current.client:
                stack.push_async_callback(current.embedding_client.close)
            current = current.fallback_client
        agent = build_agent(settings=settings, database=database, llm_client=client)
        stack.push_async_callback(agent.close)
        yield agent
