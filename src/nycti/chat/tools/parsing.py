from __future__ import annotations

from dataclasses import dataclass
import re

from nycti.formatting import parse_json_object_payload
from nycti.chat.tools.market_pages import market_page_url
from nycti.chat.tools.schemas import ToolInput, argument

MAX_MEMORY_OWNERS = 8
MEMORY_SCOPES = ("private", "guild_shared", "lore")
MAX_WEB_QUERIES = 4
WEB_TOPICS = ("general", "news", "finance")
WEB_TIME_RANGES = ("day", "week", "month", "year")
MAX_QUOTE_SYMBOLS = 10
MAX_HISTORY_SYMBOLS = 20
HISTORY_MODES = ("recent", "extrema")
MAX_ANNUAL_SYMBOLS = 5
CONTEXT_MODES = ("raw", "summary")


def parse_tool_query_list_arguments(
    arguments: str,
    *,
    field: str = "query",
    alternate_field: str = "queries",
    max_items: int = MAX_WEB_QUERIES,
) -> list[str] | None:
    payload = parse_json_object_payload(arguments)
    if payload is None:
        return None
    return _query_list(payload, field=field, alternate_field=alternate_field, max_items=max_items)


def _query_list(payload: dict[str, object], *, field: str = "query",
                alternate_field: str = "queries", max_items: int = MAX_WEB_QUERIES) -> list[str] | None:
    queries = _argument_values(payload, field, alternate_field)
    normalized: list[str] = []
    seen: set[str] = set()
    for query in queries:
        cleaned = " ".join(query.split())
        key = cleaned.casefold()
        if not cleaned or key in seen:
            continue
        seen.add(key)
        normalized.append(cleaned)
        if len(normalized) >= max_items:
            break
    return normalized or None


def parse_tool_symbol_list_arguments(
    arguments: str,
    *,
    field: str = "symbol",
    alternate_field: str = "symbols",
    max_items: int = MAX_QUOTE_SYMBOLS,
) -> list[str] | None:
    payload = parse_json_object_payload(arguments)
    if payload is None:
        return None
    return _symbol_list(payload, field=field, alternate_field=alternate_field, max_items=max_items)


def _symbol_list(payload: dict[str, object], *, field: str = "symbol",
                 alternate_field: str = "symbols", max_items: int = MAX_QUOTE_SYMBOLS) -> list[str] | None:
    symbols: dict[str, None] = {}
    for value in _argument_values(payload, field, alternate_field):
        for token in _split_symbol_tokens(value):
            symbols[token.upper()] = None
            if len(symbols) >= max_items:
                return list(symbols)
    return list(symbols) or None


def _argument_values(payload: dict[str, object], field: str, plural: str) -> list[str]:
    # Accept older calls with the singular argument, after any batched values.
    batch = payload.get(plural)
    values = [str(item).strip() for item in batch if item is not None] if isinstance(batch, list) else []
    if single := _optional_string(payload, field):
        values.append(single)
    return values


def _optional_string(payload: dict[str, object], field: str) -> str | None:
    value = payload.get(field)
    if value is None:
        return None
    return str(value).strip() or None


def _boolean(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes"}:
            return True
        if normalized in {"false", "0", "no", ""}:
            return False
    raise ValueError("invalid boolean")


def _split_symbol_tokens(value: str) -> list[str]:
    return [token.strip() for token in re.split(r"[\s,]+", value) if token.strip()]


@dataclass(frozen=True, slots=True, kw_only=True)
class DeepResearchToolArguments(ToolInput):
    question: str = argument("Complete, self-contained web research question.")
    focus: str | None = argument("Optional scope or source preference.", default=None)

    strict_json = True

    @classmethod
    def normalize(cls, data):
        data["question"] = (_optional_string(data, "question") or "")[:4000]
        data["focus"] = (_optional_string(data, "focus") or "")[:500] or None


@dataclass(frozen=True, slots=True, kw_only=True)
class MemorySearchToolArguments(ToolInput):
    query: str = argument("A focused semantic and lexical memory query.")
    owner_user_ids: tuple[int, ...] | None = argument(
        "Optional Discord user IDs to narrow owners, or null for all visible owners.",
        maximum=MAX_MEMORY_OWNERS, default=None,
    )
    visibility_scopes: tuple[str, ...] | None = argument(
        "Optional visibility scopes to search, or null for all allowed scopes.",
        choices=MEMORY_SCOPES, maximum=len(MEMORY_SCOPES), default=None,
    )

    @classmethod
    def normalize(cls, data):
        data["query"] = " ".join((_optional_string(data, "query") or "").split())[:2000]
        owners = data.get("owner_user_ids")
        if owners is not None:
            if not isinstance(owners, list) or len(owners) > MAX_MEMORY_OWNERS:
                raise ValueError("owner_user_ids")
            ids = tuple(dict.fromkeys(int(str(owner)) for owner in owners))
            if any(owner <= 0 for owner in ids):
                raise ValueError("owner_user_ids")
            data["owner_user_ids"] = ids
        scopes = data.get("visibility_scopes")
        if scopes is not None:
            if not isinstance(scopes, list) or len(scopes) > len(MEMORY_SCOPES):
                raise ValueError("visibility_scopes")
            data["visibility_scopes"] = tuple(dict.fromkeys(str(scope).strip().casefold() for scope in scopes))


@dataclass(frozen=True, slots=True, kw_only=True)
class WebSearchToolArguments(ToolInput):
    queries: tuple[str, ...] = argument(
        "One to four independent focused searches to run in parallel.",
        minimum=1, maximum=MAX_WEB_QUERIES,
    )
    topic: str | None = argument(
        "Search category, or null. Use finance for current market/sector/company catalysts and news for "
        "other changing public events.",
        choices=WEB_TOPICS, default=None,
    )
    time_range: str | None = argument(
        "Freshness window, or null. Use null for historical facts or an explicit past date.",
        choices=WEB_TIME_RANGES, default=None,
    )
    country: str | None = argument(
        "Optional English country name to boost local sources, such as china. Available only with "
        "topic=general. Write the query itself in the requested local language.", default=None,
    )

    @classmethod
    def normalize(cls, data):
        data["queries"] = _query_list(data)
        for key in ("topic", "time_range", "country"):
            data[key] = (_optional_string(data, key) or "").casefold() or None
        if data["country"] and (len(data["country"]) > 80 or data["topic"] not in (None, "general")):
            raise ValueError("country")


@dataclass(frozen=True, slots=True, kw_only=True)
class QuoteArguments(ToolInput):
    symbols: tuple[str, ...] = argument(
        "One to ten symbols or FX pairs to quote, such as AAPL, SPY, ES, or USD/JPY. Batch both public "
        "companies for a market-cap comparison.",
        minimum=1, maximum=MAX_QUOTE_SYMBOLS,
    )

    @classmethod
    def normalize(cls, data):
        data["symbols"] = _symbol_list(data)


@dataclass(frozen=True, slots=True, kw_only=True)
class PriceHistoryToolArguments(ToolInput):
    symbol: str = argument("One market symbol such as SPY, AAPL, or NVDA.", default=None)
    symbols: tuple[str, ...] = argument(
        "Batch of market symbols; use instead of symbol for multi-stock requests.",
        maximum=MAX_HISTORY_SYMBOLS, default=None,
    )
    mode: str = argument(
        "recent returns bounded candles; extrema returns compact processed long-range highs/lows.",
        choices=HISTORY_MODES, default="recent",
    )
    interval: str = argument(
        "Candle interval for recent mode; defaults to 1day. Extrema always processes daily bars.", default="1day",
    )
    outputsize: int = argument(
        "Recent-mode candle count from 1 to 30; defaults to 5. Ignored by extrema mode.", default=5, minimum=1, maximum=30,
    )
    start_date: str | None = argument("Optional inclusive start date or datetime.", default=None)
    end_date: str | None = argument("Optional inclusive end date or datetime.", default=None)

    @classmethod
    def normalize(cls, data):
        batch, single = data.get("symbols"), data.get("symbol")
        if single is not None and not isinstance(single, str):
            raise ValueError("symbol")
        if batch is not None and (not isinstance(batch, list) or (batch and single)
                                  or any(not isinstance(item, str) or not item.strip() for item in batch)):
            raise ValueError("symbols")
        symbols = _symbol_list(data, max_items=MAX_HISTORY_SYMBOLS + 1)
        if not symbols:
            raise ValueError("symbols")
        data.update(symbol=symbols[0], symbols=symbols, mode=(_optional_string(data, "mode") or "recent").casefold())


@dataclass(frozen=True, slots=True, kw_only=True)
class AnnualPerformanceToolArguments(ToolInput):
    symbols: tuple[str, ...] = argument(
        "Symbols to compare, such as JEPI and SPX.",
        minimum=1, maximum=MAX_ANNUAL_SYMBOLS,
    )
    start_year: int | None = argument(
        "First calendar year; defaults to six years before the current year.", minimum=1970, maximum=2100, default=None,
    )

    @classmethod
    def normalize(cls, data):
        data["symbols"] = _symbol_list(data, max_items=MAX_ANNUAL_SYMBOLS)


@dataclass(frozen=True, slots=True, kw_only=True)
class ChannelContextToolArguments(ToolInput):
    mode: str = argument(choices=CONTEXT_MODES)
    multiplier: int = argument(minimum=1, maximum=3, default=1)
    expand: bool = argument("Use a wider per-message line cap when exact wording is needed.", default=False)

    @classmethod
    def normalize(cls, data):
        data["mode"] = (_optional_string(data, "mode") or "").casefold()
        data["expand"] = _boolean(data.get("expand"))


@dataclass(frozen=True, slots=True, kw_only=True)
class ImageSearchArguments(ToolInput):
    query: str = argument("The focused image search query.")


@dataclass(frozen=True, slots=True, kw_only=True)
class UrlExtractToolArguments(ToolInput):
    url: str = argument("The exact public URL.", default=None)
    query: str | None = argument("Optional extraction focus.", default=None)
    market_source: str | None = argument(choices=("stockscan", "stockanalysis"), default=None)
    symbol: str | None = argument("US stock ticker for market_source; mutually exclusive with url.", default=None)

    @classmethod
    def normalize(cls, data):
        source, symbol = data.get("market_source"), data.get("symbol")
        url = _optional_string(data, "url")
        if source is not None:
            if url or not isinstance(source, str) or not isinstance(symbol, str):
                raise ValueError("market_source")
            data["market_source"] = source.strip().casefold()
            data["url"] = market_page_url(source, symbol)
        elif symbol is not None:
            raise ValueError("symbol")
        if not _optional_string(data, "url"):
            raise ValueError("url")


@dataclass(frozen=True, slots=True, kw_only=True)
class BrowserExtractToolArguments(ToolInput):
    url: str = argument("The exact public URL.")
    query: str | None = argument("Optional extraction focus.", default=None)
    headed: bool = argument("Use a headed browser only when explicitly needed and allowed.", default=False)

    @classmethod
    def normalize(cls, data):
        data["headed"] = _boolean(data.get("headed"))


@dataclass(frozen=True, slots=True, kw_only=True)
class YouTubeTranscriptToolArguments(ToolInput):
    url: str = argument("The exact YouTube video URL.")
    query: str | None = argument("Optional transcript focus.", default=None)


@dataclass(frozen=True, slots=True, kw_only=True)
class PythonArguments(ToolInput):
    code: str = argument("Assign the final value to result or print output.")

    @classmethod
    def normalize(cls, data):
        if isinstance(data.get("code"), str):
            data["code"] = data["code"].strip()[:6000]


@dataclass(frozen=True, slots=True, kw_only=True)
class IssueArguments(ToolInput):
    reason: str = argument("A concise description of what was wrong with the previous response.")


@dataclass(frozen=True, slots=True, kw_only=True)
class ReminderToolArguments(ToolInput):
    message: str = argument("The short reminder text.")
    remind_at: str = argument("ISO 8601 local date or date-time.")


@dataclass(frozen=True, slots=True, kw_only=True)
class ChannelMessageToolArguments(ToolInput):
    channel: str = argument("Known channel alias or numeric channel ID.")
    message: str = argument("The message to send.")


# Existing replay and analysis callers use the same decoders as the runtime.
parse_web_search_arguments = WebSearchToolArguments.parse
parse_deep_research_arguments = DeepResearchToolArguments.parse
parse_memory_search_arguments = MemorySearchToolArguments.parse
parse_price_history_arguments = PriceHistoryToolArguments.parse
parse_annual_performance_arguments = AnnualPerformanceToolArguments.parse
parse_channel_context_arguments = ChannelContextToolArguments.parse
parse_create_reminder_arguments = ReminderToolArguments.parse
parse_send_channel_message_arguments = ChannelMessageToolArguments.parse
parse_extract_url_arguments = UrlExtractToolArguments.parse
parse_browser_extract_arguments = BrowserExtractToolArguments.parse
parse_youtube_transcript_arguments = YouTubeTranscriptToolArguments.parse


def parse_python_exec_arguments(arguments: str) -> str | None:
    payload = PythonArguments.parse(arguments)
    return payload.code if payload else None


def parse_tool_query_argument(arguments: str) -> str | None:
    payload = ImageSearchArguments.parse(arguments)
    return payload.query if payload else None
