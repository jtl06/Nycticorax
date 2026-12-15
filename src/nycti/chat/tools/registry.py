from __future__ import annotations

from collections.abc import Awaitable, Collection, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Callable

from nycti.chat.run_state import ToolExecutionResult
from nycti.chat.tools.handlers import RegisteredToolHandlerMixin as Handlers
from nycti.chat.tools import parsing, stock_workflows
from nycti.market_analysis import PERIODS
from nycti.chat.tools.schemas import (
    Argument, parameters,
    ANNUAL_PERFORMANCE_TOOL_NAME,
    BROWSER_EXTRACT_TOOL_NAME,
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


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, object]
    parse_arguments: Callable[[str], object | None]
    handler: Callable[..., Awaitable[ToolExecutionResult]]
    capability: str
    read_only: bool
    timeout_seconds: float
    budget_cost_units: int = 1
    min_work_seconds_to_start: float = 0.0
    fallback: str = "Explain the failed tool result briefly and answer from available context."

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
        name="watchlist", parse_arguments=stock_workflows.parse_watchlist,
        handler=stock_workflows.StockWorkflowMixin._handle_watchlist, capability="scope", read_only=False,
        timeout_seconds=8,
        description=(
            "Read or explicitly edit the calling user's saved stock watchlist. Use for every requested add/remove/"
            "replace; only a successful result confirms persistence. No other user's identity is accepted. "
            "replace sets the exact list (empty clears); add/remove edit the effective list; reset restores inherited "
            "defaults. Expand named groups into verified symbols before saving; do not store group labels as tickers. "
            "Call market_report after saving if prices were also requested. Returned rows override older prompt state."
        ),
        parameters=parameters(
            action=Argument("string", required=True, choices=stock_workflows.WATCHLIST_ACTIONS),
            symbols=Argument("array",
                "Explicit symbols; empty/null for get/reset. Up to 40, never silently truncate.",
                maximum=stock_workflows.MAX_WATCHLIST_SYMBOLS,
            ),
            finish=Argument("boolean",
                "True only when the receipt completes the ENTIRE request. False if prices, research or other work remains.",
                required=True,
            ),
        ),
    ),
    ToolSpec(
        name="market_report", parse_arguments=stock_workflows.parse_market_report,
        handler=stock_workflows.StockWorkflowMixin._handle_market_report, capability="prices", read_only=True,
        timeout_seconds=25, budget_cost_units=4,
        description=(
            "Produce a complete, server-rendered price update as a shaded watchlist image by default (color caps at +/-15%), "
            "or display=text when requested. Includes session, change basis, "
            "unavailable rows; timestamps stay in tool evidence, not the displayed report. Prefer for simple watchlist/market/overnight quote requests. "
            "Empty symbols loads the caller's saved full watchlist. Explicit symbols select a subset, up to 40; "
            "the server fetches all in bounded parallel groups. Use latest for current updates/retries: "
            "casual 'after hours', 'AH' or 'overnight' wording asks for current extended trading, not a strict "
            "session filter. Show the available session accurately without asking the user to rephrase. "
            "Use a specific session only for explicit session-only comparisons or historical requests; "
            "never relabel overnight prices as AH. "
            "Set view=performance for daily price returns, drawdown for close vs the selected range high "
            "(not an all-time high), or valuation for market caps ranked within the requested basket and currency. "
            "Analysis views are compact text, regular daily data only, up to 20 symbols and one year; "
            "missing coverage stays unavailable. Valuation is NOT a global company ranking. "
            "For questions needing interpretation or catalysts, use quote and research instead. "
            "Successful reports are delivered verbatim; all-unavailable reports return for recovery."
        ),
        parameters=parameters(
            symbols=Argument("array",
                "Empty/null uses the saved watchlist; otherwise quote exactly these symbols.",
                maximum=stock_workflows.MAX_WATCHLIST_SYMBOLS,
            ),
            session=Argument("string", choices=stock_workflows.MARKET_SESSIONS),
            view=Argument("string",
                "Default quotes. Other views calculate and render numeric basket analysis.",
                choices=stock_workflows.MARKET_VIEWS,
            ),
            period=Argument("string",
                "Analysis range, default 1mo. Price returns are not dividend-reinvested returns.",
                choices=PERIODS,
            ),
            display=Argument("string",
                "Default image; choose text only when the user requests a text list.",
                choices=stock_workflows.MARKET_DISPLAYS,
            ),
            finish=Argument("boolean",
                "True for a price-only update: send the report without another model call. False if additional "
                "analysis/work remains.",
                required=True,
            ),
        ),
    ),
    ToolSpec(
        name=DEEP_RESEARCH_TOOL_NAME,
        parse_arguments=parsing.parse_deep_research_arguments,
        description=(
            "Research a complex web question across multiple sources. This is slower than a direct lookup. "
            "Use web for ordinary search, and url_extract for a supplied page. For quotes, calculations, "
            "or transcripts, call the matching tools directly, in parallel when independent. "
            "This tool returns web evidence only; it does not execute other tools."
        ),
        parameters=parameters(
            question=Argument("string", "Complete, self-contained web research question.", required=True),
            focus=Argument("string", "Optional scope or source preference."),
        ),
        handler=Handlers._handle_deep_research, capability="research", read_only=True,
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
        parse_arguments=parsing.parse_memory_search_arguments,
        description=(
            "Search Nycti's stored memories only when the request depends on user-specific, guild-specific, "
            "lore, or prior-conversation facts and background-prefetched context is incomplete. Do not use "
            "memory as a fallback for public facts, product/version knowledge, or web research. "
            "The server enforces private (requester only), guild_shared, and lore visibility; "
            "the model cannot expand access. This is read-only."
        ),
        parameters=parameters(
            query=Argument("string", "A focused semantic and lexical memory query.", required=True),
            owner_user_ids=Argument("array",
                "Optional Discord user IDs to narrow owners, or null for all visible owners.",
                maximum=parsing.MAX_MEMORY_OWNERS,
            ),
            visibility_scopes=Argument("array",
                "Optional visibility scopes to search, or null for all allowed scopes.",
                choices=parsing.MEMORY_SCOPES, maximum=len(parsing.MEMORY_SCOPES),
            ),
        ),
        handler=Handlers._handle_memory_search, capability="memory", read_only=True,
        timeout_seconds=12,
        fallback="Continue from prefetched memory/context and do not infer private memories.",
    ),
    ToolSpec(
        name=WEB_SEARCH_TOOL_NAME,
        parse_arguments=parsing.parse_web_search_arguments,
        description=(
            "Search fresh public web info. Batch up to 4 independent focused queries in one call. "
            "Use for current facts and dated reference facts; set time_range when recency matters."
        ),
        parameters=parameters(
            queries=Argument("array",
                "One to four independent focused searches to run in parallel.",
                required=True, minimum=1, maximum=parsing.MAX_WEB_QUERIES,
            ),
            topic=Argument("string",
                "Search category, or null. Use finance for current market/sector/company catalysts and news for "
                "other changing public events.",
                choices=parsing.WEB_TOPICS,
            ),
            time_range=Argument("string",
                "Freshness window, or null. Use null for historical facts or an explicit past date.",
                choices=parsing.WEB_TIME_RANGES,
            ),
            country=Argument("string",
                "Optional English country name to boost local sources, such as china. Available only with "
                "topic=general. Write the query itself in the requested local language.",
            ),
        ),
        handler=Handlers._handle_web_search, capability="tavily", read_only=True,
        timeout_seconds=15,
        fallback="If search fails, say fresh web lookup failed and avoid guessing current facts.",
    ),
    ToolSpec(
        name=STOCK_QUOTE_TOOL_NAME,
        parse_arguments=parsing.parse_tool_symbol_list_arguments,
        description=(
            "Fetch latest quotes for up to 10 stocks, ETFs, indexes, futures, or FX pairs, including available "
            "pre/post-market data when the regular market is closed. Public-company results also include current "
            "market cap and shares outstanding when Yahoo exposes them, so use one batched call for market-cap "
            "comparisons and price-to-match-valuation calculations instead of searching headlines. "
            "Start with a plausible supplied or discovered symbol. Once search identifies a candidate ticker, "
            "try this lookup before extracting another page solely to reconfirm the listing; a search-result "
            "URL is not a user-supplied page request. Research further only for unresolved identity or missing facts. "
            "This lookup can resolve plausible ticker shorthand in mixed requests; unknown symbols return a "
            "provider result or failure rather than requiring a guess from memory. If the user supplies ticker-form symbols, "
            "call this directly even when a symbol is unfamiliar. Batch every known requested symbol into one "
            "call. Pass currency pairs as BASE/QUOTE, such as USD/JPY; common Yahoo =X aliases are accepted too. "
            "For a current sector or universe screen, use web once when needed to identify symbols, then batch "
            "a representative benchmark plus representative or named constituents here. If more than 10 symbols "
            "are needed, emit disjoint quote calls together in one assistant turn so the server runs them in "
            "parallel. Use that breadth with current news before attributing a group move to one catalyst; deep "
            "research does not replace live quote coverage."
            " Only memory entries explicitly about stocks or tickers define a watchlist; ambiguous prose about "
            "someone being important is not a stock instruction."
        ),
        parameters=parameters(
            symbols=Argument("array",
                "One to ten symbols or FX pairs to quote, such as AAPL, SPY, ES, or USD/JPY. Batch both public "
                "companies for a market-cap comparison.",
                required=True, minimum=1, maximum=parsing.MAX_QUOTE_SYMBOLS,
            ),
        ),
        handler=Handlers._handle_stock_quote, capability="primary", read_only=True,
        timeout_seconds=15,
        fallback="If quote fails, explain the provider/symbol issue and avoid inventing prices.",
    ),
    ToolSpec(
        name=PRICE_HISTORY_TOOL_NAME,
        parse_arguments=parsing.parse_price_history_arguments,
        description=(
            "Fetch recent candles or compact long-range extrema. For multiple stocks use one symbols batch (up to 20), "
            "not separate calls. Provider rate limits trigger automatic fallback; partial failures remain per symbol. Use mode=extrema "
            "for all-time/record highs, highest closes, lows, or drawdowns from a peak; the server pages through "
            "daily history and returns only processed extrema plus explicit coverage, not raw candles. Pair extrema "
            "with quote when calculating a drawdown from the current live price."
            " For an additional reported ATH/history source, use url_extract with market_source=stockscan."
        ),
        parameters=parameters(
            symbol=Argument("string", "One market symbol such as SPY, AAPL, or NVDA."),
            symbols=Argument("array",
                "Batch of market symbols; use instead of symbol for multi-stock requests.",
                maximum=parsing.MAX_HISTORY_SYMBOLS,
            ),
            mode=Argument("string",
                "recent returns bounded candles; extrema returns compact processed long-range highs/lows.",
                choices=parsing.HISTORY_MODES,
            ),
            interval=Argument("string",
                "Candle interval for recent mode; defaults to 1day. Extrema always processes daily bars.",
            ),
            outputsize=Argument("integer",
                "Recent-mode candle count from 1 to 30; defaults to 5. Ignored by extrema mode.",
            ),
            start_date=Argument("string", "Optional inclusive start date or datetime."),
            end_date=Argument("string", "Optional inclusive end date or datetime."),
        ),
        handler=Handlers._handle_price_history, capability="prices", read_only=True,
        timeout_seconds=35,
        fallback="Automatic alternate-provider recovery was attempted; preserve successful symbols and identify remaining gaps. Do not repeat an exhausted provider request.",
    ),
    ToolSpec(
        name=ANNUAL_PERFORMANCE_TOOL_NAME,
        parse_arguments=parsing.parse_annual_performance_arguments,
        description=(
            "Compute exact calendar-year underlying price changes and cash distributions for up to 5 market "
            "symbols from Yahoo Finance daily history. Use for annual return, dividend, or distribution questions. "
            "A successful result is self-contained for the requested years; do not follow it with quote or "
            "price-history calls unless the user also requested current/intraday data or a required field is missing."
        ),
        parameters=parameters(
            symbols=Argument("array",
                "Symbols to compare, such as JEPI and SPX.",
                required=True, minimum=1, maximum=parsing.MAX_ANNUAL_SYMBOLS,
            ),
            start_year=parsing.START_YEAR,
        ),
        handler=Handlers._handle_annual_performance, capability="yahoo", read_only=True,
        timeout_seconds=15,
        fallback="If annual history fails, report the affected symbol and do not estimate missing values.",
    ),
    ToolSpec(
        name=GET_CHANNEL_CONTEXT_TOOL_NAME,
        parse_arguments=parsing.parse_channel_context_arguments,
        description=(
            "Fetch older Discord context when the recent window is insufficient. "
            "Raw is smaller; summary reads a larger window."
        ),
        parameters=parameters(
            mode=Argument("string", required=True, choices=parsing.CONTEXT_MODES),
            multiplier=parsing.CONTEXT_MULTIPLIER,
            expand=Argument("boolean", "Use a wider per-message line cap when exact wording is needed."),
        ),
        handler=Handlers._handle_channel_context, capability="message", read_only=True,
        timeout_seconds=20,
        fallback="If context fetch fails, answer from recent context and mention the gap only if material.",
    ),
    ToolSpec(
        name=IMAGE_SEARCH_TOOL_NAME,
        parse_arguments=parsing.parse_tool_query_argument,
        description="Search for direct image URLs when the user wants to see an example.",
        parameters=parameters(
            query=Argument("string", "The focused image search query.", required=True),
        ),
        handler=Handlers._handle_image_search, capability="tavily", read_only=True,
        timeout_seconds=15,
        fallback="If image search fails, answer text-only.",
    ),
    ToolSpec(
        name=EXTRACT_URL_TOOL_NAME,
        parse_arguments=parsing.parse_extract_url_arguments,
        description=(
            "Extract a specific public URL, or provide market_source plus a simple US stock symbol instead of url. "
            "stockscan looks up reported ATH and history; stockanalysis looks up regular/pre/post-market quotes. "
            "These are on-demand page observations, not guaranteed live feeds. Use an exact URL for ETFs or other listings."
        ),
        parameters=parameters(
            url=Argument("string", "The exact public URL."),
            query=Argument("string", "Optional extraction focus."),
            market_source=Argument("string", choices=("stockscan", "stockanalysis")),
            symbol=Argument("string", "US stock ticker for market_source; mutually exclusive with url."),
        ),
        handler=Handlers._handle_url_extract, capability="extract", read_only=True,
        timeout_seconds=20,
        fallback=(
            "If extraction is empty or the URL may be guessed, use web search to locate the exact source URL. "
            f"If the exact page is still thin or blocked, try {BROWSER_EXTRACT_TOOL_NAME} when configured."
        ),
    ),
    ToolSpec(
        name=BROWSER_EXTRACT_TOOL_NAME,
        parse_arguments=parsing.parse_browser_extract_arguments,
        description="Extract a JavaScript-heavy or blocked page with Chromium after normal extraction fails.",
        parameters=parameters(
            url=Argument("string", "The exact public URL.", required=True),
            query=Argument("string", "Optional extraction focus."),
            headed=Argument("boolean", "Use a headed browser only when explicitly needed and allowed."),
        ),
        handler=Handlers._handle_browser_extract, capability="browser", read_only=True,
        timeout_seconds=40,
        fallback="If browser extraction fails, summarize from available URL/search context.",
    ),
    ToolSpec(
        name=YOUTUBE_TRANSCRIPT_TOOL_NAME,
        parse_arguments=parsing.parse_youtube_transcript_arguments,
        description="Extract and summarize a transcript from a specific YouTube video URL.",
        parameters=parameters(
            url=Argument("string", "The exact YouTube video URL.", required=True),
            query=Argument("string", "Optional transcript focus."),
        ),
        handler=Handlers._handle_youtube_transcript, capability="youtube", read_only=True,
        timeout_seconds=30,
        fallback="If extraction fails, say the transcript was unavailable and do not infer its contents.",
    ),
    ToolSpec(
        name=PYTHON_EXEC_TOOL_NAME,
        parse_arguments=parsing.parse_python_exec_arguments,
        description=(
            "Run a small calculation or graph analysis in a restricted Python sandbox. Imports are limited to "
            "math, statistics, numpy, and networkx; files, network, subprocesses, arbitrary modules, and unsafe "
            "load/save APIs remain unavailable."
        ),
        parameters=parameters(
            code=Argument("string", "Assign the final value to result or print output.", required=True),
        ),
        handler=Handlers._handle_python, capability="python", read_only=True,
        timeout_seconds=8,
        fallback="If Python is disabled or rejected, answer without executing code.",
    ),
    ToolSpec(
        name=REPORT_RESPONSE_ISSUE_TOOL_NAME,
        parse_arguments=partial(parsing.parse_tool_query_argument, field="reason"),
        description=(
            "Archive diagnostics for Nycti's immediately previous response when the user clearly says it was "
            "wrong, stale, misleading, unhelpful, or failed to follow the request. Use this once before correcting "
            "the answer. Do not use it for ordinary follow-up questions, harmless ambiguity, or disagreement where "
            "there is no concrete response-quality problem."
        ),
        parameters=parameters(
            reason=Argument("string",
                "A concise description of what was wrong with the previous response.",
                required=True,
            ),
        ),
        handler=Handlers._handle_report_issue, capability="message", read_only=False,
        timeout_seconds=10,
        fallback="Continue correcting the answer even if diagnostic logging is unavailable.",
    ),
    ToolSpec(
        name=CREATE_REMINDER_TOOL_NAME,
        parse_arguments=parsing.parse_create_reminder_arguments,
        description=(
            "Propose an exact future reminder for the current user. This never creates the reminder directly; "
            "the user must confirm the validated proposal with /confirm."
        ),
        parameters=parameters(
            message=Argument("string", "The short reminder text.", required=True),
            remind_at=Argument("string", "ISO 8601 local date or date-time.", required=True),
        ),
        handler=Handlers._handle_create_reminder, capability="discord", read_only=False,
        timeout_seconds=10,
        fallback="Ask for a clearer future time if the reminder proposal is invalid or ambiguous.",
    ),
    ToolSpec(
        name=SEND_CHANNEL_MESSAGE_TOOL_NAME,
        parse_arguments=parsing.parse_send_channel_message_arguments,
        description=(
            "Propose an exact message to a different channel. Never use this for the current channel; put that "
            "content, including mapped member mentions, directly in the reply. Cross-channel sends never execute "
            "directly; the requesting user must confirm the validated target and content with /confirm."
        ),
        parameters=parameters(
            channel=Argument("string", "Known channel alias or numeric channel ID.", required=True),
            message=Argument("string", "The message to send.", required=True),
        ),
        handler=Handlers._handle_send_message, capability="discord", read_only=False,
        timeout_seconds=10,
        fallback="Do not create a proposal if the target channel or message content is unclear.",
    ),
)
TOOL_SPECS = {spec.name: spec for spec in _SPECS}


def get_tool_spec(name: str) -> ToolSpec | None:
    return TOOL_SPECS.get(name)


def build_registered_tools(
    enabled_names: Collection[str] | None = None,
    *,
    promoted_tool_names: Sequence[str] = (),
) -> list[dict[str, object]]:
    selected = set(enabled_names) if enabled_names is not None else None
    promoted_order = {
        name: index for index, name in enumerate(dict.fromkeys(promoted_tool_names))
    }
    specs = [
        spec for name, spec in TOOL_SPECS.items() if selected is None or name in selected
    ]
    specs.sort(
        key=lambda spec: (
            0 if spec.name in promoted_order else 2 if spec.budget_cost_units > 1 else 1,
            promoted_order.get(spec.name, 0),
        )
    )
    return [spec.openai_schema() for spec in specs]
