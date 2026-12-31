from __future__ import annotations

import logging
import tempfile
from collections.abc import AsyncIterator, Callable
from functools import partial
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import httpx

from nycti.agent import Agent
from nycti.channel_aliases import ChannelAliasService
from nycti.chat.context import ChatContextBuilder
from nycti.chat.deep_research import DeepResearchConfig, WebResearchService
from nycti.llm.types import ChatModel, MemoryModel
from nycti.chat.orchestrator import ChatOrchestrator
from nycti.chat.run_telemetry import AgentRunTelemetryWriter
from nycti.chat.tool_runner import ToolRunner
from nycti.chat.tools.actions import ActionService
from nycti.chat.tools.market_page_client import MarketPageClient
from nycti.chat.tools.executor import ChatToolExecutor
from nycti.config import Settings
from nycti.db.session import Database
from nycti.llm.client import OpenAIClient
from nycti.llm.token_quota import DailyTokenQuota
from nycti.llm.transport import LLMTransport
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


def build_web_research_service(
    settings: Settings, llm_client: OpenAIClient, tavily_client: TavilyClient,
    *, exa_client: httpx.AsyncClient | None = None,
) -> WebResearchService | None:
    if not getattr(tavily_client, "api_key", None):
        return None
    fallback = llm_client.fallback_client
    model = fallback.settings.openai_chat_model if fallback is not None else settings.openai_memory_model
    return WebResearchService(
        llm_client=fallback if fallback is not None else llm_client, tavily_client=tavily_client,
        config=DeepResearchConfig(economy_model=model), exa_client=exa_client,
    )


def build_llm_client(
    settings: Settings, database: Database, *, transport: LLMTransport | None = None,
) -> OpenAIClient:
    """Build the default provider with its optional daily quota."""
    token_quota = DailyTokenQuota(
        database,
        budgets=dict(settings.openai_daily_token_budgets),
        fallback_model=settings.openai_daily_token_fallback_model or "",
        fallback_reasoning_effort=settings.openai_daily_token_fallback_reasoning_effort or "high",
    ) if settings.openai_daily_token_budgets else None
    return OpenAIClient(settings, token_quota=token_quota, transport=transport)


@dataclass(frozen=True, slots=True, repr=False)
class Runtime:
    settings: Settings
    database: Database
    llm_client: OpenAIClient
    foreground_factory: Callable[[], ChatModel] | None = None
    memory_client: MemoryModel | None = None
    exa_client: httpx.AsyncClient | None = None


@asynccontextmanager
async def open_runtime(settings: Settings, *, transport: LLMTransport | None = None) -> AsyncIterator[Runtime]:
    """Process resources outlive individual Discord sessions and agent instances."""
    async with AsyncExitStack() as stack:
        database = Database(settings)
        stack.push_async_callback(database.engine.dispose)
        await database.init_models()
        client = build_llm_client(settings, database, transport=transport)
        stack.push_async_callback(client.close)
        foreground = None
        memory_client = None
        exa = None
        if settings.exa_api_key:
            exa = await stack.enter_async_context(httpx.AsyncClient(
                headers={"Authorization": f"Bearer {settings.exa_api_key}"}, follow_redirects=False,
            ))
        LOGGER.info("Web search: primary=%s fallback=%s",
                    "Exa Auto" if exa else "Tavily" if settings.tavily_api_key else "off",
                    "Tavily" if exa and settings.tavily_api_key else "off")
        if settings.anthropic_chat_profile or settings.anthropic_memory_profile:
            from nycti.llm.claude_budget import WINDOW, ClaudeBudget
            from nycti.llm.claude_chat import ClaudeChat, ClaudeMemory

            budget = ClaudeBudget(database, settings.anthropic_credit_usd, cap_usd=settings.anthropic_spend_cap_usd)
            http = await stack.enter_async_context(httpx.AsyncClient())
            if settings.anthropic_chat_profile:
                foreground = partial(ClaudeChat, client, budget=budget, http=http)
            if settings.anthropic_memory_profile:
                memory_client = ClaudeMemory(client, budget, http)
            LOGGER.info(
                "Claude foreground profile=%s memory_profile=%s credit_usd=%d rolling_limit_usd=%.2f "
                "window_days=%d overflow=%s memory_overflow=%s",
                settings.anthropic_chat_profile or "off", settings.anthropic_memory_profile or "off",
                settings.anthropic_credit_usd, budget.limit / 1_000_000, WINDOW // 86400,
                settings.openai_chat_model, settings.openai_memory_model,
            )
        yield Runtime(settings, database, client, foreground, memory_client, exa)


@dataclass(frozen=True, slots=True, kw_only=True)
class Services:
    """Capabilities shared by Discord commands, scheduled work and the agent."""

    memory: MemoryService
    channels: ChannelAliasService
    members: MemberAliasService
    procedures: ProcedureMemoryService | None
    reminders: ReminderService
    actions: ActionService
    market_pages: MarketPageClient


def build_application(
    runtime: Runtime, *, discord_client: NyctiBot | None = None,
) -> tuple[Agent, Services]:
    """Build the shared production agent graph used by every execution mode."""
    settings, database, llm_client = runtime.settings, runtime.database, runtime.llm_client
    memory_client = runtime.memory_client or llm_client
    memory_service = MemoryService(
        extractor=MemoryExtractor(settings, memory_client), retriever=MemoryRetriever(settings),
        llm_client=memory_client, embedding_model=settings.openai_embedding_model,
    )
    aliases = ChannelAliasService()
    tavily = TavilyClient(settings.tavily_api_key, search_depth=settings.tavily_search_depth)
    executor = ChatToolExecutor(
        bot=discord_client, settings=settings, database=database, llm_client=llm_client,
        market_data_client=TwelveDataClient(settings.twelve_data_api_key, base_url=settings.twelve_data_base_url),
        yahoo_finance_client=YahooFinanceClient(),
        tavily_client=tavily, exa_client=runtime.exa_client,
        deep_research_service=build_web_research_service(settings, llm_client, tavily, exa_client=runtime.exa_client),
        youtube_client=YouTubeTranscriptClient(
            enabled=settings.youtube_transcript_enabled, timeout_seconds=settings.youtube_transcript_timeout_seconds,
        ),
        memory_service=memory_service, channel_alias_service=aliases, reminder_service=ReminderService(),
    )
    procedures = (
        ProcedureMemoryService(settings=settings, llm_client=llm_client) if settings.procedural_memory_enabled else None
    )
    services = Services(
        memory=memory_service, channels=aliases, members=MemberAliasService(), procedures=procedures,
        reminders=executor.reminder_service, actions=executor.actions, market_pages=executor.market_page_client,
    )
    agent = Agent(
        settings=settings, database=database,
        context_builder=ChatContextBuilder(
            memory_service=memory_service, channel_alias_service=aliases,
            member_alias_service=services.members, procedure_memory_service=procedures,
        ),
        vision=VisionContextService(settings, llm_client),
        orchestrator=ChatOrchestrator(
            settings=settings, llm_client=llm_client, tool_runner=ToolRunner(executor),
            telemetry_writer=AgentRunTelemetryWriter(database), foreground_factory=runtime.foreground_factory,
        ),
        emoji_prompt=discord_client.emoji_prompt if discord_client is not None else None,
    )
    return agent, services


@asynccontextmanager
async def isolated_agent(
    *, model: str | None = None, reasoning_effort: str | None = None, service_tier: str | None = None,
    settings: Settings | None = None, transport: LLMTransport | None = None,
) -> AsyncIterator[Agent]:
    """Run a benchmark or smoke request without touching the configured database."""
    with tempfile.TemporaryDirectory(prefix="nycti-test-") as directory:
        # Settings loads .env lazily. Overlay the database without changing process state.
        database_url = f"sqlite+aiosqlite:///{directory}/test.db"
        base = settings or Settings.from_env(overrides={
            "DATABASE_URL": database_url, "ANTHROPIC_CHAT_PROFILE": "", "ANTHROPIC_MEMORY_PROFILE": "",
        })
        settings = replace(
            base, database_url=database_url, error_debug_channel_id=None, persist_bad_bot_diagnostics=False,
            anthropic_chat_profile="", anthropic_memory_profile="",
            openai_daily_token_budgets=(), openai_daily_token_fallback_model=None,
            openai_daily_token_fallback_reasoning_effort=None,
            openai_chat_model=model or base.openai_chat_model,
            openai_reasoning_effort=reasoning_effort or base.openai_reasoning_effort,
            openai_service_tier=service_tier if service_tier is not None else base.openai_service_tier,
        )
        async with open_runtime(settings, transport=transport) as runtime:
            agent, _ = build_application(runtime)
            try:
                yield agent
            finally:
                await agent.close()
