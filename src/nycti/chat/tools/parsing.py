from __future__ import annotations

from dataclasses import dataclass
import re

from nycti.formatting import parse_json_object_payload
from nycti.chat.tools.market_pages import market_page_url
from nycti.chat.tools.schemas import Argument

MAX_MEMORY_OWNERS = 8
MEMORY_SCOPES = ("private", "guild_shared", "lore")
MAX_WEB_QUERIES = 4
WEB_TOPICS = ("general", "news", "finance")
WEB_TIME_RANGES = ("day", "week", "month", "year")
MAX_QUOTE_SYMBOLS = 10
MAX_HISTORY_SYMBOLS = 20
HISTORY_MODES = ("recent", "extrema")
MAX_ANNUAL_SYMBOLS = 5
START_YEAR = Argument(
    "integer", "First calendar year; defaults to six years before the current year.", minimum=1970, maximum=2100,
)
CONTEXT_MULTIPLIER = Argument("integer", minimum=1, maximum=3)
CONTEXT_MODES = ("raw", "summary")


@dataclass(frozen=True, slots=True)
class ReminderToolArguments:
    message: str
    remind_at: str


@dataclass(frozen=True, slots=True)
class ChannelMessageToolArguments:
    channel: str
    message: str


@dataclass(frozen=True, slots=True)
class UrlExtractToolArguments:
    url: str
    query: str | None


@dataclass(frozen=True, slots=True)
class BrowserExtractToolArguments:
    url: str
    query: str | None
    headed: bool


@dataclass(frozen=True, slots=True)
class YouTubeTranscriptToolArguments:
    url: str
    query: str | None


@dataclass(frozen=True, slots=True)
class PriceHistoryToolArguments:
    symbol: str
    mode: str
    interval: str
    outputsize: int
    start_date: str | None
    end_date: str | None
    symbols: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AnnualPerformanceToolArguments:
    symbols: tuple[str, ...]
    start_year: int | None


@dataclass(frozen=True, slots=True)
class ChannelContextToolArguments:
    mode: str
    multiplier: int
    expand: bool


@dataclass(frozen=True, slots=True)
class WebSearchToolArguments:
    queries: tuple[str, ...]
    topic: str | None
    time_range: str | None
    country: str | None


@dataclass(frozen=True, slots=True)
class DeepResearchToolArguments:
    question: str
    focus: str | None

@dataclass(frozen=True, slots=True)
class MemorySearchToolArguments:
    query: str
    owner_user_ids: tuple[int, ...] | None
    visibility_scopes: tuple[str, ...] | None


def parse_tool_query_argument(arguments: str, *, field: str = "query") -> str | None:
    payload = _parse_required_string_fields(arguments, field)
    if payload is None:
        return None
    return payload[field]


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


def parse_web_search_arguments(arguments: str, *, max_items: int = MAX_WEB_QUERIES) -> WebSearchToolArguments | None:
    payload = parse_json_object_payload(arguments)
    queries = _query_list(payload, max_items=max_items) if payload is not None else None
    if payload is None or not queries:
        return None
    topic = (_optional_string(payload, "topic") or "").casefold() or None
    time_range = (_optional_string(payload, "time_range") or "").casefold() or None
    country = (_optional_string(payload, "country") or "").casefold() or None
    if topic is not None and topic not in WEB_TOPICS:
        return None
    if time_range is not None and time_range not in WEB_TIME_RANGES:
        return None
    if country is not None and (len(country) > 80 or topic not in {None, "general"}):
        return None
    return WebSearchToolArguments(
        queries=tuple(queries),
        topic=topic,
        time_range=time_range,
        country=country,
    )


def parse_deep_research_arguments(arguments: str) -> DeepResearchToolArguments | None:
    payload = parse_json_object_payload(arguments)
    if payload is None or set(payload) - {"question", "focus"}:
        return None
    question = _optional_string(payload, "question") or ""
    if not question:
        return None
    focus = _optional_string(payload, "focus")
    return DeepResearchToolArguments(question=question[:4_000], focus=focus[:500] if focus else None)


def parse_memory_search_arguments(arguments: str) -> MemorySearchToolArguments | None:
    payload = parse_json_object_payload(arguments)
    if payload is None:
        return None
    query = _optional_string(payload, "query") or ""
    if not query:
        return None

    raw_owner_ids = payload.get("owner_user_ids")
    owner_user_ids: tuple[int, ...] | None = None
    if raw_owner_ids is not None:
        if not isinstance(raw_owner_ids, list) or len(raw_owner_ids) > MAX_MEMORY_OWNERS:
            return None
        parsed_owner_ids: list[int] = []
        for value in raw_owner_ids:
            try:
                owner_user_id = int(value)
            except (TypeError, ValueError):
                return None
            if owner_user_id <= 0:
                return None
            if owner_user_id not in parsed_owner_ids:
                parsed_owner_ids.append(owner_user_id)
        owner_user_ids = tuple(parsed_owner_ids)

    raw_scopes = payload.get("visibility_scopes")
    visibility_scopes: tuple[str, ...] | None = None
    if raw_scopes is not None:
        if not isinstance(raw_scopes, list) or len(raw_scopes) > len(MEMORY_SCOPES):
            return None
        parsed_scopes: list[str] = []
        for value in raw_scopes:
            if not isinstance(value, str):
                return None
            normalized = value.strip().casefold()
            if normalized not in MEMORY_SCOPES:
                return None
            if normalized not in parsed_scopes:
                parsed_scopes.append(normalized)
        visibility_scopes = tuple(parsed_scopes)

    return MemorySearchToolArguments(
        query=" ".join(query.split())[:2_000],
        owner_user_ids=owner_user_ids,
        visibility_scopes=visibility_scopes,
    )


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


def parse_price_history_arguments(arguments: str) -> PriceHistoryToolArguments | None:
    payload = parse_json_object_payload(arguments)
    if payload is None:
        return None
    raw_symbols = payload.get("symbols")
    if payload.get("symbol") is not None and not isinstance(payload["symbol"], str):
        return None
    if raw_symbols is not None and (not isinstance(raw_symbols, list)
            or any(not isinstance(item, str) or not item.strip() for item in raw_symbols)):
        return None
    if raw_symbols and payload.get("symbol"):
        return None
    symbols = _symbol_list(payload, max_items=MAX_HISTORY_SYMBOLS + 1)
    if not symbols or len(symbols) > MAX_HISTORY_SYMBOLS:
        return None
    mode = (_optional_string(payload, "mode") or "recent").casefold()
    if mode not in HISTORY_MODES:
        return None
    interval = _optional_string(payload, "interval") or "1day"
    outputsize_raw = _optional_string(payload, "outputsize") or ""
    if outputsize_raw:
        try:
            outputsize = int(outputsize_raw)
        except ValueError:
            return None
        if outputsize < 1 or outputsize > 30:
            return None
    else:
        outputsize = 5
    start_date = _optional_string(payload, "start_date")
    end_date = _optional_string(payload, "end_date")
    return PriceHistoryToolArguments(
        symbol=symbols[0],
        mode=mode,
        interval=interval,
        outputsize=outputsize,
        start_date=start_date,
        end_date=end_date,
        symbols=tuple(symbols),
    )


def parse_annual_performance_arguments(arguments: str) -> AnnualPerformanceToolArguments | None:
    payload = parse_json_object_payload(arguments)
    symbols = _symbol_list(payload, max_items=MAX_ANNUAL_SYMBOLS) if payload is not None else None
    if payload is None or not symbols:
        return None
    raw_start_year = _optional_string(payload, "start_year")
    start_year = START_YEAR.parse_integer(raw_start_year) if raw_start_year else None
    if raw_start_year and start_year is None:
        return None
    return AnnualPerformanceToolArguments(symbols=tuple(symbols), start_year=start_year)


def parse_channel_context_arguments(arguments: str) -> ChannelContextToolArguments | None:
    payload = parse_json_object_payload(arguments)
    if payload is None:
        return None
    mode = (_optional_string(payload, "mode") or "").lower()
    if mode not in CONTEXT_MODES:
        return None
    multiplier = CONTEXT_MULTIPLIER.parse_integer(_optional_string(payload, "multiplier") or "1")
    if multiplier is None:
        return None
    expand = _optional_bool(payload.get("expand"))
    if expand is None:
        return None
    return ChannelContextToolArguments(mode=mode, multiplier=multiplier, expand=expand)


def parse_python_exec_arguments(arguments: str) -> str | None:
    payload = parse_json_object_payload(arguments)
    if payload is None:
        return None
    code = payload.get("code")
    if not isinstance(code, str):
        return None
    cleaned = code.strip()
    if not cleaned:
        return None
    return cleaned[:6000]


def parse_create_reminder_arguments(arguments: str) -> ReminderToolArguments | None:
    payload = _parse_required_string_fields(arguments, "message", "remind_at")
    if payload is None:
        return None
    return ReminderToolArguments(
        message=payload["message"],
        remind_at=payload["remind_at"],
    )


def parse_send_channel_message_arguments(arguments: str) -> ChannelMessageToolArguments | None:
    payload = _parse_required_string_fields(arguments, "channel", "message")
    if payload is None:
        return None
    return ChannelMessageToolArguments(
        channel=payload["channel"],
        message=payload["message"],
    )


def parse_extract_url_arguments(arguments: str) -> UrlExtractToolArguments | None:
    payload = parse_json_object_payload(arguments)
    if payload is None:
        return None
    url = _optional_string(payload, "url") or ""
    source = payload.get("market_source")
    symbol = payload.get("symbol")
    if source is not None:
        if url or not isinstance(source, str) or not isinstance(symbol, str):
            return None
        url = market_page_url(source, symbol) or ""
    elif symbol is not None:
        return None
    if not url:
        return None
    query = _optional_string(payload, "query")
    return UrlExtractToolArguments(url=url, query=query)


def parse_browser_extract_arguments(arguments: str) -> BrowserExtractToolArguments | None:
    payload = parse_json_object_payload(arguments)
    if payload is None:
        return None
    url = _optional_string(payload, "url") or ""
    if not url:
        return None
    query = _optional_string(payload, "query")
    headed = _optional_bool(payload.get("headed"))
    if headed is None:
        return None
    return BrowserExtractToolArguments(url=url, query=query, headed=headed)


def parse_youtube_transcript_arguments(arguments: str) -> YouTubeTranscriptToolArguments | None:
    payload = parse_json_object_payload(arguments)
    if payload is None:
        return None
    url = _optional_string(payload, "url") or ""
    if not url:
        return None
    query = _optional_string(payload, "query")
    return YouTubeTranscriptToolArguments(url=url, query=query)


def _parse_required_string_fields(arguments: str, *fields: str) -> dict[str, str] | None:
    payload = parse_json_object_payload(arguments)
    if payload is None:
        return None

    parsed: dict[str, str] = {}
    for field in fields:
        value = _optional_string(payload, field)
        if not value:
            return None
        parsed[field] = value
    return parsed


def _optional_string(payload: dict[str, object], field: str) -> str | None:
    value = payload.get(field)
    if value is None:
        return None
    return str(value).strip() or None


def _optional_bool(value: object) -> bool | None:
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
    return None


def _split_symbol_tokens(value: str) -> list[str]:
    return [token.strip() for token in re.split(r"[\s,]+", value) if token.strip()]
