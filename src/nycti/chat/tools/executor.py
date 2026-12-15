from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import time
from typing import TYPE_CHECKING

from nycti.chat.run_state import AgentPermissions, ToolExecutionResult, ToolStatus
from nycti.chat.tools.actions import ActionService
from nycti.chat.tools.market_page_client import MarketPageClient
from nycti.chat.tools.handlers import ToolExecutionContext
from nycti.chat.tools.registry import TOOL_SPECS, get_tool_spec
from nycti.usage import record_standalone_event, tool_event
from nycti.timing import elapsed_ms

if TYPE_CHECKING:
    import discord

    from nycti.browser import BrowserClient
    from nycti.channel_aliases import ChannelAliasService
    from nycti.chat.deep_research import WebResearchService
    from nycti.db.session import Database
    from nycti.llm.client import OpenAIClient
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
    settings: object
    llm_client: OpenAIClient
    market_data_client: TwelveDataClient
    tavily_client: TavilyClient
    memory_service: MemoryService
    channel_alias_service: ChannelAliasService
    reminder_service: ReminderService
    bot: discord.Client | None
    yahoo_finance_client: YahooFinanceClient | None = None
    browser_client: BrowserClient | None = None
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
        )

    def available_tool_names(
        self,
        *,
        guild_id: int | None,
        channel_id: int | None,
        source_message_id: int | None,
    ) -> frozenset[str]:
        """Return tools backed by a configured runtime capability for this request."""

        scoped = guild_id is not None and channel_id is not None
        discord = scoped and self.bot is not None
        tavily = bool(getattr(self.tavily_client, "api_key", True))
        market = bool(getattr(self.market_data_client, "api_key", True))
        yahoo = self.yahoo_finance_client is not None
        browser = self.browser_client is not None and bool(getattr(self.browser_client, "enabled", True))
        capabilities = {
            "scope": scoped,
            "discord": discord,
            "message": discord and source_message_id is not None,
            "memory": self.memory_service is not None,
            "tavily": tavily,
            "primary": market,
            "yahoo": yahoo,
            "prices": market or yahoo,
            "browser": browser,
            "extract": tavily or browser or self.market_page_client is not None,
            "youtube": self.youtube_client is not None and bool(getattr(self.youtube_client, "enabled", True)),
            "research": self.deep_research_service is not None,
            "python": getattr(self.settings, "python_tool_enabled", False),
        }
        return frozenset(spec.name for spec in TOOL_SPECS.values() if capabilities[spec.capability])

    async def execute(
        self,
        *,
        tool_name: str,
        arguments: str,
        guild_id: int | None,
        channel_id: int | None,
        user_id: int,
        source_message_id: int | None,
        permissions: AgentPermissions | None = None,
        run_id: str = "",
        step_index: int = 0,
    ) -> ToolExecutionResult:
        spec = get_tool_spec(tool_name)
        started_at = time.perf_counter()
        if spec is None:
            execution = ToolExecutionResult(content=f"Unknown tool `{tool_name}`.", status=ToolStatus.ERROR)
        elif (parsed := spec.parse_arguments(arguments)) is None:
            execution = ToolExecutionResult(
                content=f"Tool arguments were invalid for `{tool_name}`.",
                status=ToolStatus.ERROR,
                retryable=True,
            )
        else:
            context = ToolExecutionContext(
                guild_id=guild_id, channel_id=channel_id, user_id=user_id,
                source_message_id=source_message_id, permissions=permissions or AgentPermissions(),
                run_id=run_id, step_index=step_index,
            )
            try:
                execution = await asyncio.wait_for(spec.handler(self, parsed, context), timeout=spec.timeout_seconds)
            except TimeoutError:
                execution = ToolExecutionResult(
                    content=f"{tool_name} failed because it exceeded its {spec.timeout_seconds:g}s timeout.",
                    status=ToolStatus.ERROR, metrics={"tool_timeout_count": 1}, retryable=True,
                )
        execution.content = execution.content.strip()
        if not run_id:
            await record_standalone_event(
                self.database, tool_event,
                tool_name=tool_name, status=execution.status, latency_ms=elapsed_ms(started_at),
                guild_id=guild_id, channel_id=channel_id, user_id=user_id,
            )
        return execution
