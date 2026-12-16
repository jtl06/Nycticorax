from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Collection
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import TYPE_CHECKING, Callable, get_type_hints

from nycti.chat.run_state import RequestScope, ToolExecutionResult, ToolStatus
from nycti.chat.tools import content, handlers, market, memory, research, stock_workflows
from nycti.chat.tools.schemas import (
    ToolInput,
    MARKET_REPORT_TOOL_NAME,
    WATCHLIST_TOOL_NAME,
    ANNUAL_PERFORMANCE_TOOL_NAME,
    CREATE_REMINDER_TOOL_NAME,
    DEEP_RESEARCH_TOOL_NAME,
    EXTRACT_URL_TOOL_NAME,
    GET_CHANNEL_CONTEXT_TOOL_NAME,
    IMAGE_SEARCH_TOOL_NAME,
    MEMORY_SEARCH_TOOL_NAME,
    PRICE_HISTORY_TOOL_NAME,
    PYTHON_EXEC_TOOL_NAME,
    REPORT_RESPONSE_ISSUE_TOOL_NAME,
    SEND_CHANNEL_MESSAGE_TOOL_NAME,
    STOCK_QUOTE_TOOL_NAME,
    WEB_SEARCH_TOOL_NAME,
    YOUTUBE_TRANSCRIPT_TOOL_NAME,
)

if TYPE_CHECKING:
    from nycti.chat.tools.executor import ChatToolExecutor


def _scoped(runtime: ChatToolExecutor, scope: RequestScope) -> bool:
    return scope.isolated is None and scope.guild_id is not None and scope.channel_id is not None


def _discord(runtime: ChatToolExecutor, scope: RequestScope) -> bool:
    return _scoped(runtime, scope) and runtime.bot is not None


def _message(runtime: ChatToolExecutor, scope: RequestScope) -> bool:
    return _discord(runtime, scope) and scope.source_message_id is not None


def _tavily(runtime: ChatToolExecutor, scope: RequestScope) -> bool:
    return runtime.tavily_client is not None and bool(getattr(runtime.tavily_client, "api_key", True))


def _prices(runtime: ChatToolExecutor, scope: RequestScope) -> bool:
    primary = runtime.market_data_client
    return runtime.yahoo_finance_client is not None or (primary is not None and bool(getattr(primary, "api_key", True)))


def _extract(runtime: ChatToolExecutor, scope: RequestScope) -> bool:
    return runtime.market_page_client is not None or _tavily(runtime, scope)


class Schedule(Enum):
    INDEPENDENT = auto()
    SETTINGS = auto()  # Ordered, committed mutations, not action proposals.
    AFTER_SETTINGS = auto()


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    handler: Callable[..., Awaitable[ToolExecutionResult]]
    available: Callable[[ChatToolExecutor, RequestScope], bool]
    read_only: bool
    timeout_seconds: float
    schedule: Schedule = Schedule.INDEPENDENT
    once_per_run: bool = False
    budget_cost_units: int = 1
    min_work_seconds_to_start: float = 0.0
    fallback: str = "Explain the failed tool result briefly and answer from available context."

    inputs: type[ToolInput] = field(init=False)

    def __post_init__(self) -> None:
        # Resolve once at registration; schema and dispatch cannot pick different parsers.
        if self.timeout_seconds <= 0 or self.budget_cost_units < 1 or self.min_work_seconds_to_start < 0:
            raise ValueError(f"Invalid execution limits for tool {self.name}")
        if self.read_only and self.schedule is Schedule.SETTINGS:
            raise ValueError(f"Read-only tool cannot commit settings: {self.name}")
        inputs = get_type_hints(self.handler)["payload"]
        if not issubclass(inputs, ToolInput):
            raise TypeError(f"{self.name} requires a ToolInput payload")
        if not self.read_only and not inputs.strict_json:
            raise ValueError(f"Stateful tool must require an exact JSON object: {self.name}")
        inputs.arguments()
        object.__setattr__(self, "inputs", inputs)

    @property
    def parameters(self) -> dict[str, object]:
        return self.inputs.schema()

    def parse_arguments(self, arguments: str) -> ToolInput | None:
        return self.inputs.parse(arguments)

    async def invoke(self, runtime: ChatToolExecutor, arguments: str, scope: RequestScope) -> ToolExecutionResult:
        """Admission, validation and timeout are the same for live and replayed provider calls."""
        if not self.available(runtime, scope):
            return ToolExecutionResult(f"`{self.name}` is unavailable for this request.", ToolStatus.ERROR)
        payload = self.parse_arguments(arguments)
        if payload is None:
            return ToolExecutionResult(
                f"Tool arguments were invalid for `{self.name}`.", ToolStatus.ERROR,
                metrics={"invalid_tool_arguments_count": 1}, retryable=True,
            )
        try:
            result = await asyncio.wait_for(self.handler(runtime, payload, scope), timeout=self.timeout_seconds)
        except TimeoutError:
            return ToolExecutionResult(
                f"{self.name} failed because it exceeded its {self.timeout_seconds:g}s timeout.",
                ToolStatus.ERROR, metrics={"tool_timeout_count": 1}, retryable=True,
            )
        result.content = result.content.strip()
        return result

    def openai_schema(self) -> dict[str, object]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
                "strict": True,
            },
        }


_SPECS = (
    ToolSpec(
        name=WATCHLIST_TOOL_NAME, schedule=Schedule.SETTINGS,
        handler=stock_workflows.watchlist, available=_scoped, read_only=False,
        timeout_seconds=8,
        description=(
            "Read or explicitly edit the caller's saved watchlist. Replace sets the exact list (empty clears); "
            "add/remove edit the effective list; reset restores inherited defaults. Verify named groups before saving. "
            "Only a successful receipt confirms a save and supersedes older lists. To save and quote, use finish=false "
            "here then market_report with empty symbols and finish=true."
        ),
    ),
    ToolSpec(
        name=MARKET_REPORT_TOOL_NAME, schedule=Schedule.AFTER_SETTINGS,
        handler=stock_workflows.market_report, available=_prices, read_only=True,
        timeout_seconds=25, budget_cost_units=4,
        description=(
            "Return a complete server-rendered quote report (image by default; text on request). Empty symbols use the "
            "caller's full saved watchlist, explicit symbols select up to 40. Use latest for casual AH/overnight "
            "requests; reserve strict sessions for explicit session-only requests. Never relabel the session. "
            "Performance, drawdown and valuation are text analyses for up to 20 symbols over at most a year. Drawdown "
            "uses the range high, not ATH. Rank valuation only within the basket and currency, not globally. For "
            "interpretation use quote and research. Reports include unavailable rows and render automatically; add "
            "only requested analysis, not duplicate rows."
        ),
    ),
    ToolSpec(
        name=DEEP_RESEARCH_TOOL_NAME,
        description=(
            "Research a complex web question across sources; slower than a direct lookup. Returns web evidence only. "
            "For other requirements call the matching tools directly, in parallel where independent."
        ),
        handler=research.deep_research, available=lambda r, _: r.deep_research_service is not None, read_only=True,
        timeout_seconds=35,
        # One research call can expand into several searches, extracts, and
        # economy-model reductions, so it must not consume the same budget as
        # a single cheap lookup.
        budget_cost_units=4,
        min_work_seconds_to_start=25.0,
        fallback=(
            "If arguments were invalid, correct the question and retry once. "
            "If web research fails, use direct read tools only for the missing requirements and "
            "clearly identify gaps."
        ),
    ),
    ToolSpec(
        name=MEMORY_SEARCH_TOOL_NAME,
        description=(
            "Recall missing user, conversation, server or lore details only when supplied context is insufficient. Do "
            "not use memory as a fallback for public facts. Private records are requester-only."
        ),
        handler=memory.memory_search, available=lambda r, s: s.isolated is None and r.memory_service is not None, read_only=True,
        timeout_seconds=12,
        fallback="Continue from prefetched memory/context and do not infer private memories.",
    ),
    ToolSpec(
        name=WEB_SEARCH_TOOL_NAME,
        description=(
            "Search fresh public facts. Batch up to four focused queries. Prefer official filings/releases for "
            "earnings. For catalysts, use topic=finance with company and same-session market or sector queries "
            "together. Distinguish verified causes from forecasts; do not infer a deal's terms. Use local-language "
            "queries for regional research and translate the results. Extract a discovered page only for missing or "
            "conflicting evidence."
        ),
        handler=content.web_search, available=_tavily, read_only=True,
        timeout_seconds=15,
        fallback="If search fails, say fresh web lookup failed and avoid guessing current facts.",
    ),
    ToolSpec(
        name=STOCK_QUOTE_TOOL_NAME,
        description=(
            "Fetch current prices and available extended sessions, market cap and shares outstanding for stocks, ETFs, "
            "indexes, futures or FX pairs. A bare FX pair like USD/JPY asks for the rate; pass BASE/QUOTE. Try "
            "supplied or discovered tickers directly, even without '$'. Speaker names are people, not tickers. Verify "
            "unclear listings with web; never invent a symbol by uppercasing a company name. Batch up to 10; issue "
            "larger sets as disjoint parallel calls. For market-cap comparisons request both symbols. For sector moves "
            "combine a benchmark and representative constituents with news. Retry only failed symbols once."
        ),
        handler=market.stock_quote, available=_prices, read_only=True,
        timeout_seconds=15,
        fallback="If quote fails, explain the provider/symbol issue and avoid inventing prices.",
    ),
    ToolSpec(
        name=PRICE_HISTORY_TOOL_NAME,
        description=(
            "Fetch recent candles or compact long-range extrema. For multiple stocks use one symbols batch (up to 20), "
            "not separate calls. Provider rate limits trigger automatic fallback; partial failures remain per symbol. Use mode=extrema "
            "for all-time/record highs, highest closes, lows, or drawdowns from a peak; the server pages through "
            "daily history and returns only processed extrema plus explicit coverage, not raw candles. Pair extrema "
            "with quote when calculating a drawdown from the current live price."
            " For an additional reported ATH/history source, use url_extract with market_source=stockscan."
        ),
        handler=market.price_history, available=_prices, read_only=True,
        timeout_seconds=35,
        fallback="Automatic alternate-provider recovery was attempted; preserve successful symbols and identify remaining gaps. Do not repeat an exhausted provider request.",
    ),
    ToolSpec(
        name=ANNUAL_PERFORMANCE_TOOL_NAME,
        description=(
            "Compute exact calendar-year underlying price changes and cash distributions for up to 5 market "
            "symbols from Yahoo Finance daily history. Use for annual return, dividend, or distribution questions. "
            "A successful result is self-contained for the requested years; do not follow it with quote or "
            "price-history calls unless the user also requested current/intraday data or a required field is missing."
        ),
        handler=market.annual_performance, available=lambda r, _: r.yahoo_finance_client is not None, read_only=True,
        timeout_seconds=15,
        fallback="If annual history fails, report the affected symbol and do not estimate missing values.",
    ),
    ToolSpec(
        name=GET_CHANNEL_CONTEXT_TOOL_NAME,
        description=(
            "Fetch specific missing conversation at most once. Raw covers fewer messages than summary. Attribute "
            "claims to human messages, not Nycti paraphrases; chat is not independent verification. Ask one narrow "
            "clarification if still unclear."
        ),
        handler=content.channel_context, available=_message, read_only=True, once_per_run=True,
        timeout_seconds=20,
        fallback="If context fetch fails, answer from recent context and mention the gap only if material.",
    ),
    ToolSpec(
        name=IMAGE_SEARCH_TOOL_NAME,
        description="Search for direct image URLs when the user wants to see an example.",
        handler=content.image_search, available=_tavily, read_only=True,
        timeout_seconds=15,
        fallback="If image search fails, answer text-only.",
    ),
    ToolSpec(
        name=EXTRACT_URL_TOOL_NAME,
        description=(
            "Extract a specific public URL, or provide market_source plus a simple US stock symbol instead of url. "
            "stockscan looks up reported ATH and history; stockanalysis looks up regular/pre/post-market quotes. "
            "These are on-demand page observations, not guaranteed live feeds. Use an exact URL for ETFs or other listings."
        ),
        handler=content.url_extract, available=_extract, read_only=True,
        timeout_seconds=20,
        fallback=(
            "If extraction is empty or the URL may be guessed, use web search to locate the exact source URL. "
            "If the exact page is still thin or blocked, summarize from available search context and name the gap."
        ),
    ),
    ToolSpec(
        name=YOUTUBE_TRANSCRIPT_TOOL_NAME,
        description="Extract and summarize a transcript from a specific YouTube video URL.",
        handler=content.youtube_transcript, available=lambda r, _: r.youtube_client is not None and bool(r.youtube_client.enabled), read_only=True,
        timeout_seconds=30,
        fallback="If extraction fails, say the transcript was unavailable and do not infer its contents.",
    ),
    ToolSpec(
        name=PYTHON_EXEC_TOOL_NAME,
        description=(
            "Run a small calculation or graph analysis in a restricted Python sandbox. Imports are limited to "
            "math, statistics, numpy, and networkx; files, network, subprocesses, arbitrary modules, and unsafe "
            "load/save APIs remain unavailable."
        ),
        handler=content.python, available=lambda r, _: bool(getattr(r.settings, "python_tool_enabled", False)), read_only=True,
        timeout_seconds=8,
        fallback="If Python is disabled or rejected, answer without executing code.",
    ),
    ToolSpec(
        name=REPORT_RESPONSE_ISSUE_TOOL_NAME,
        description=(
            "Log a concrete mistake in the immediately previous answer once, before correcting it. Only the current "
            "request can trigger feedback; no exact 'bad bot' phrase required. Exclude generic continuations "
            "('finish', 'try again') and unsupported disagreement."
        ),
        handler=handlers.report_issue, available=_message, read_only=False, once_per_run=True,
        timeout_seconds=10,
        fallback="Continue correcting the answer even if diagnostic logging is unavailable.",
    ),
    ToolSpec(
        name=CREATE_REMINDER_TOOL_NAME,
        description=(
            "Propose an exact future reminder for the current user. This never creates the reminder directly; "
            "the user must confirm the validated proposal with /confirm."
        ),
        handler=handlers.create_reminder, available=_discord, read_only=False,
        timeout_seconds=10,
        fallback="Ask for a clearer future time if the reminder proposal is invalid or ambiguous.",
    ),
    ToolSpec(
        name=SEND_CHANNEL_MESSAGE_TOOL_NAME,
        description=(
            "Propose an exact message to a different channel. Never use this for the current channel; put that "
            "content, including mapped member mentions, directly in the reply. Cross-channel sends never execute "
            "directly; the requesting user must confirm the validated target and content with /confirm."
        ),
        handler=handlers.send_message, available=_discord, read_only=False,
        timeout_seconds=10,
        fallback="Do not create a proposal if the target channel or message content is unclear.",
    ),
)
TOOL_SPECS = {spec.name: spec for spec in _SPECS}
if len(TOOL_SPECS) != len(_SPECS):
    raise ValueError("Tool names must be unique")


def get_tool_spec(name: str) -> ToolSpec | None:
    return TOOL_SPECS.get(name)


def tool_schedule(name: str) -> Schedule:
    spec = get_tool_spec(name)
    return spec.schedule if spec is not None else Schedule.INDEPENDENT


def build_chat_tools(enabled_names: Collection[str] | None = None) -> list[dict[str, object]]:
    """Keep the provider's cache prefix stable; relevance hints belong to the user turn."""
    return [
        TOOL_SPECS[name].openai_schema() for name in sorted(TOOL_SPECS)
        if enabled_names is None or name in enabled_names
    ]
