from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from nycti.chat.tool_io import RequestScope, ToolExecutionResult, ToolStatus
from nycti.chat.tools.actions import ActionService
from nycti.chat.tools.market_page_client import MarketPageClient
from nycti.chat.tools.registry import TOOL_SPECS, get_tool_spec

if TYPE_CHECKING:
    import discord
    import httpx

    from nycti.channel_aliases import ChannelAliasService
    from nycti.chat.deep_research import WebResearchService
    from nycti.config import Settings
    from nycti.db.session import Database
    from nycti.llm.types import TextModel
    from nycti.memory.service import MemoryService
    from nycti.reminders.service import ReminderService
    from nycti.tavily.client import TavilyClient
    from nycti.twelvedata.client import TwelveDataClient
    from nycti.yahoo import YahooFinanceClient
    from nycti.youtube import YouTubeTranscriptClient

MAX_CONCURRENT_DEEP_RESEARCH_CALLS = 2


@dataclass(kw_only=True, eq=False, repr=False)
class ChatToolExecutor:
    """Long-lived services and admission state, never caller-specific arguments."""

    database: Database
    settings: Settings
    llm_client: TextModel
    market_data_client: TwelveDataClient
    tavily_client: TavilyClient
    memory_service: MemoryService
    channel_alias_service: ChannelAliasService
    reminder_service: ReminderService
    bot: discord.Client | None
    exa_client: httpx.AsyncClient | None = None
    yahoo_finance_client: YahooFinanceClient | None = None
    youtube_client: YouTubeTranscriptClient | None = None
    deep_research_service: WebResearchService | None = None
    market_page_client: MarketPageClient = field(init=False, default_factory=MarketPageClient)
    actions: ActionService = field(init=False)
    deep_research_semaphore: asyncio.Semaphore = field(
        init=False, default_factory=lambda: asyncio.Semaphore(MAX_CONCURRENT_DEEP_RESEARCH_CALLS)
    )

    def __post_init__(self) -> None:
        self.actions = ActionService(
            self.bot, self.channel_alias_service, self.database, self.memory_service, self.reminder_service,
            yahoo=self.yahoo_finance_client, tavily=self.tavily_client,
        )

    def available_tool_names(self, scope: RequestScope) -> frozenset[str]:
        """Return tools backed by a configured runtime capability for this request."""

        return frozenset(spec.name for spec in TOOL_SPECS.values() if spec.available(self, scope))

    async def execute(self, *, tool_name: str, arguments: str, scope: RequestScope) -> ToolExecutionResult:
        if spec := get_tool_spec(tool_name):
            return await spec.invoke(self, arguments, scope)
        return ToolExecutionResult(f"Unknown tool `{tool_name}`.", ToolStatus.ERROR)
