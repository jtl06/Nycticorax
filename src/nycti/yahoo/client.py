from __future__ import annotations

import asyncio
import html
import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, time, timedelta, timezone
from urllib.parse import quote_plus, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from nycti.market_transport import read_json, read_url
from nycti.market_transport import clean_text as _clean_optional_text, coerce_float as _coerce_float
from nycti.market_transport import coerce_int as _coerce_int, require_symbol
from nycti.yahoo.annual import parse_annual_performance
from nycti.yahoo.formatting import yahoo_extended_hours_from_snapshot
from nycti.yahoo.quote_cache import QuotePageCache
from nycti.yahoo.history import parse_history
from nycti.yahoo.models import (
    YahooAnnualPerformance,
    YahooExtendedHoursQuote,
    YahooMarketSnapshot,
)

YAHOO_FINANCE_BASE_URL = "https://query2.finance.yahoo.com"
YAHOO_FINANCE_PAGE_BASE_URL = "https://finance.yahoo.com"
YAHOO_FINANCE_USER_AGENT = "Mozilla/5.0"
EXTENDED_MARKET_STATES = {"PRE", "PREPRE", "POST", "POSTPOST"}
DEFAULT_EXCHANGE_TIMEZONE = "America/New_York"
# Quote-page keys normalized into a snapshot; the cache retains only these, never page HTML.
_SNAPSHOT_FLOATS = {
    "regular_price": "regularMarketPrice", "regular_previous_close": "regularMarketPreviousClose",
    "regular_change": "regularMarketChange", "regular_percent_change": "regularMarketChangePercent",
    "market_cap": "marketCap", "shares_outstanding": "sharesOutstanding",
    "implied_shares_outstanding": "impliedSharesOutstanding",
}
_EXTENDED_FIELDS = (
    ("overnight", "overnightMarketPrice", "overnightMarketTime"),
    ("pre", "preMarketPrice", "preMarketTime"),
    ("post", "postMarketPrice", "postMarketTime"),
)
_RETAINED_FIELDS = (
    "symbol", "currency", "fullExchangeName", "exchange", "exchangeTimezoneName", "marketState", "regularMarketTime",
    *_SNAPSHOT_FLOATS.values(), *(key for _, *keys in _EXTENDED_FIELDS for key in keys),
)


class YahooFinanceClient:
    def __init__(
        self,
        *,
        base_url: str = YAHOO_FINANCE_BASE_URL,
        page_base_url: str = YAHOO_FINANCE_PAGE_BASE_URL,
        timeout_seconds: float = 8.0,
        fetch_json: Callable[[str], object] | None = None,
        fetch_text: Callable[[str], str] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.page_base_url = page_base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._fetch_json = fetch_json or self._fetch_json_sync
        self._fetch_text = fetch_text or (self._fetch_text_sync if fetch_json is None else None)
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._quote_cache = QuotePageCache()
        self._history_cache = QuotePageCache(ttl_seconds=300)
        self._history_slots = asyncio.Semaphore(3)

    async def get_price_history(self, symbol: str, *, interval: str = "1day", outputsize: int = 5,
                                start_date: str | None = None, end_date: str | None = None,
                                full_history: bool = False):
        normalized = _chart_symbol(_normalize_symbol(symbol))
        intervals = {"1day": "1d", "1min": "1m", "5min": "5m", "15min": "15m", "30min": "30m", "1h": "1h"}
        # Basket returns need the comparison close plus up to a year of daily bars.
        # The ordinary recent-candles tool remains limited to 30.
        limit = 400 if interval == "1day" and start_date and end_date else 30
        if interval not in intervals or not 1 <= outputsize <= (60000 if full_history else limit):
            raise YahooFinanceDataError("Unsupported Yahoo history interval or candle count")
        if full_history and interval != "1day":
            raise YahooFinanceDataError("Full Yahoo history requires daily candles")
        now = self._now()
        try:
            start = datetime.fromisoformat(start_date) if start_date else (
                datetime(1970, 1, 1, tzinfo=timezone.utc) if full_history else
                now - timedelta(days=outputsize * 3 + 7 if interval == "1day" else 6))
            end = datetime.fromisoformat(end_date) if end_date else now
            if end_date and len(end_date) == 10:
                end += timedelta(days=1)
            start = start.replace(tzinfo=start.tzinfo or timezone.utc)
            end = end.replace(tzinfo=end.tzinfo or timezone.utc)
            if not end_date and interval == "1day":
                end = now + timedelta(days=1)
            if start >= end:
                raise ValueError("History start must precede end")
            if not full_history and outputsize > 30 and end - start > timedelta(days=400):
                raise ValueError("Daily basket history is limited to 400 days")
        except ValueError as exc:
            raise YahooFinanceDataError(str(exc)) from exc
        # Cache by exact request bounds, not wall-clock microseconds.
        key = repr((normalized, interval, outputsize, start_date, end_date, full_history))

        async def load():
            # Fetch one extra UTC day around daily bounds, then filter by the
            # exchange-local dates. This also covers Asian/Pacific trading days.
            padding = timedelta(days=1) if interval == "1day" else timedelta(0)
            params = {"period1": max(0, int((start - padding).timestamp())), "period2": int((end + padding).timestamp()),
                      "interval": intervals[interval], "includePrePost": "false"}
            async with self._history_slots:
                payload = await self._chart(normalized, params)
            try:
                series = parse_history(normalized, payload, interval=interval, start=start, end=end, outputsize=outputsize)
            except (ValueError, KeyError, OverflowError, OSError) as exc:
                raise YahooFinanceDataError(str(exc)) from exc
            return {"series": series}

        # Full series are reduced immediately by the extrema processor, not held
        # in the idle cache. Only bounded recent candle lists are cached.
        return (await load())["series"] if full_history else (await self._history_cache.get(key, load))["series"]

    async def get_extended_hours_quote(self, symbol: str) -> YahooExtendedHoursQuote:
        normalized_symbol = _normalize_symbol(symbol)
        if self._fetch_text is not None:
            try:
                snapshot = await self.get_market_snapshot(normalized_symbol)
                return _extended_hours_from_snapshot(snapshot)
            except (YahooFinanceDataError, YahooFinanceHTTPError, YahooFinanceNoExtendedHoursError):
                pass
        params = {"range": "1d", "interval": "1m", "includePrePost": "true", "events": "div,splits"}
        return _parse_extended_hours_quote(normalized_symbol, await self._chart(normalized_symbol, params))

    async def get_market_snapshot(self, symbol: str) -> YahooMarketSnapshot:
        normalized_symbol = _normalize_symbol(symbol)
        fetch_text = self._fetch_text
        if fetch_text is None:
            raise YahooFinanceDataError("Yahoo Finance page fetching is not configured.")
        async def load() -> Mapping[str, object]:
            page_text = await asyncio.to_thread(fetch_text, self._quote_page_url(normalized_symbol))
            result = _quote_page_result(normalized_symbol, page_text)
            if str(result.get("symbol", "")).strip().upper() != normalized_symbol:
                raise YahooFinanceDataError("Yahoo Finance returned a different quote symbol.")
            return {key: result[key] for key in _RETAINED_FIELDS if key in result}

        result = await self._quote_cache.get(normalized_symbol, load)
        return _snapshot_from_quote_result(normalized_symbol, result, now=self._now())

    async def get_annual_performance(self, symbol: str, *, start_year: int) -> YahooAnnualPerformance:
        requested_symbol = _normalize_symbol(symbol)
        now = self._now()
        params = {
            "period1": int(datetime(start_year - 1, 12, 1, tzinfo=timezone.utc).timestamp()),
            "period2": int((now + timedelta(days=1)).timestamp()),
            "interval": "1d", "events": "div", "includeAdjustedClose": "true",
        }
        payload = await self._chart(_chart_symbol(requested_symbol), params)
        try:
            return parse_annual_performance(requested_symbol, payload, start_year=start_year, now=now)
        except ValueError as exc:
            raise YahooFinanceDataError(str(exc)) from exc

    async def _chart(self, symbol: str, params: Mapping[str, object]) -> Mapping[str, object]:
        url = f"{self.base_url}/v8/finance/chart/{quote_plus(symbol)}?{urlencode(params)}"
        payload = await asyncio.to_thread(self._fetch_json, url)
        if not isinstance(payload, Mapping):
            raise YahooFinanceDataError("Yahoo Finance chart response had an unexpected shape.")
        return payload

    def _quote_page_url(self, symbol: str) -> str:
        return f"{self.page_base_url}/quote/{quote_plus(symbol)}/"

    def _fetch_json_sync(self, url: str) -> object:
        return read_json(url, {"Accept": "application/json", "User-Agent": YAHOO_FINANCE_USER_AGENT},
                         **self._read_options("Yahoo Finance"))

    def _fetch_text_sync(self, url: str) -> str:
        headers = {"Accept": "text/html,application/xhtml+xml", "Accept-Encoding": "gzip",
                   "User-Agent": YAHOO_FINANCE_USER_AGENT}
        return read_url(url, headers, gzip_ok=True, **self._read_options("Yahoo Finance page"))

    def _read_options(self, label: str) -> dict:
        def http_error(code: int | None, detail: str) -> Exception:
            return YahooFinanceHTTPError(detail or f"{label} request failed with HTTP {code}.")
        return {"timeout": self.timeout_seconds, "label": label, "http_error": http_error,
                "data_error": YahooFinanceDataError}


def _chart_symbol(symbol: str) -> str:
    return {"SPX": "^GSPC"}.get(symbol, symbol)


def _extended_hours_from_snapshot(snapshot: YahooMarketSnapshot) -> YahooExtendedHoursQuote:
    quote = yahoo_extended_hours_from_snapshot(snapshot)
    if quote is None:
        raise YahooFinanceNoExtendedHoursError("Yahoo Finance page did not return a current 24h/pre/post-market price.")
    return quote


def _parse_quote_page_market_snapshot(symbol: str, page_text: str, *, now: datetime | None = None) -> YahooMarketSnapshot:
    return _snapshot_from_quote_result(symbol, _quote_page_result(symbol, page_text), now=now)


def _snapshot_from_quote_result(
    symbol: str, result: Mapping[str, object], *, now: datetime | None = None,
) -> YahooMarketSnapshot:
    market_state = _clean_optional_text(result.get("marketState"))
    candidates = [
        (session, price, stamp) for session, price_key, time_key in _EXTENDED_FIELDS
        if (price := _coerce_float(result.get(price_key))) is not None
        and (stamp := _coerce_int(result.get(time_key))) is not None
    ]
    preferred_sessions = _preferred_quote_page_sessions_for_time(result, now)
    if preferred_sessions is None and (state_session := _state_session(market_state)) is not None:
        preferred_sessions = {state_session}
    if preferred_sessions is not None:
        candidates = [candidate for candidate in candidates if candidate[0] in preferred_sessions]
    selected = max(candidates, key=lambda candidate: candidate[2]) if candidates else None
    return YahooMarketSnapshot(
        symbol=str(result.get("symbol", "")).strip() or symbol,
        currency=_clean_optional_text(result.get("currency")),
        exchange_name=_clean_optional_text(result.get("fullExchangeName") or result.get("exchange")),
        timezone_name=_clean_optional_text(result.get("exchangeTimezoneName")),
        market_state=market_state,
        regular_timestamp=_coerce_int(result.get("regularMarketTime")),
        regular_price=_snapshot_float(result, "regular_price"),
        regular_previous_close=_snapshot_float(result, "regular_previous_close"),
        regular_change=_snapshot_float(result, "regular_change"),
        regular_percent_change=_snapshot_float(result, "regular_percent_change"),
        market_cap=_snapshot_float(result, "market_cap"),
        shares_outstanding=_snapshot_float(result, "shares_outstanding"),
        implied_shares_outstanding=_snapshot_float(result, "implied_shares_outstanding"),
        extended_session=selected[0] if selected is not None else None,
        extended_price=selected[1] if selected is not None else None,
        extended_timestamp=selected[2] if selected is not None else None,
    )


def _snapshot_float(result: Mapping[str, object], name: str) -> float | None:
    return _coerce_float(result.get(_SNAPSHOT_FLOATS[name]))


def _preferred_quote_page_sessions_for_time(result: Mapping[str, object], now: datetime | None) -> set[str] | None:
    if now is None:
        return None
    timezone_name = _clean_optional_text(result.get("exchangeTimezoneName")) or DEFAULT_EXCHANGE_TIMEZONE
    try:
        exchange_timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        exchange_timezone = ZoneInfo(DEFAULT_EXCHANGE_TIMEZONE)
    local_now = now.astimezone(exchange_timezone) if now.tzinfo else now.replace(tzinfo=exchange_timezone)
    clock, weekday = local_now.time(), local_now.weekday()
    # US-listed session clock: overnight runs Sunday 20:00 through Friday 04:00 exchange time.
    if clock >= time(20, 0):
        return {"overnight"} if weekday in {0, 1, 2, 3, 6} else set()
    if clock < time(4, 0):
        return {"overnight"} if weekday < 5 else set()
    if weekday >= 5:
        return set()
    return {"pre"} if clock < time(9, 30) else set() if clock < time(16, 0) else {"post"}


def _state_session(market_state: str | None) -> str | None:
    normalized = (market_state or "").upper()
    if normalized == "OVERNIGHT":
        return "overnight"
    return "pre" if normalized.startswith("PRE") else "post" if normalized.startswith("POST") else None


def _first_mapping(value: object, missing: str) -> Mapping[str, object]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or not value:
        raise YahooFinanceDataError(f"Yahoo Finance {missing} did not include a result.")
    if not isinstance(value[0], Mapping):
        raise YahooFinanceDataError(f"Yahoo Finance {missing} result had an unexpected shape.")
    return value[0]


def _quote_page_result(symbol: str, page_text: str) -> Mapping[str, object]:
    symbol_variants = {symbol, quote_plus(symbol)}
    pattern = r'<script type="application/json"[^>]*data-url="(?P<url>[^"]*)"[^>]*>(?P<body>.*?)</script>'
    for match in re.finditer(pattern, page_text, flags=re.DOTALL):
        data_url = html.unescape(match.group("url"))
        if "/v7/finance/quote" not in data_url or not any(f"symbols={variant}" in data_url for variant in symbol_variants):
            continue
        try:
            body = json.loads(html.unescape(match.group("body"))).get("body")
            payload = json.loads(body) if isinstance(body, str) else body
            if not isinstance(payload, Mapping) or not isinstance(payload.get("quoteResponse"), Mapping):
                raise YahooFinanceDataError("Yahoo Finance page quote data did not include quoteResponse.")
            return _first_mapping(payload["quoteResponse"].get("result"), "page quote data")
        except (YahooFinanceDataError, json.JSONDecodeError, TypeError):
            continue
    raise YahooFinanceDataError("Yahoo Finance page did not include usable quote data.")


def _parse_extended_hours_quote(symbol: str, payload: Mapping[str, object]) -> YahooExtendedHoursQuote:
    chart = payload.get("chart")
    if not isinstance(chart, Mapping):
        raise YahooFinanceDataError("Yahoo Finance chart response did not include chart data.")
    if chart.get("error"):
        raise YahooFinanceHTTPError(str(chart["error"]))
    result = _first_mapping(chart.get("result"), "chart response")
    meta = result.get("meta")
    if not isinstance(meta, Mapping):
        raise YahooFinanceDataError("Yahoo Finance chart result did not include metadata.")

    market_state = _clean_optional_text(meta.get("marketState"))
    timestamp, price = _latest_timestamped_close(result)
    session = _state_session(market_state) if _state_session(market_state) != "overnight" else None
    if session is None and market_state and market_state.upper() not in EXTENDED_MARKET_STATES:
        raise YahooFinanceNoExtendedHoursError(
            f"Yahoo Finance market state is {market_state}, not an active extended-hours session."
        )
    session = session or _extended_session_for_trading_period(timestamp=timestamp, meta=meta)
    if session is None:
        raise YahooFinanceNoExtendedHoursError("Yahoo Finance did not return a current pre/post-market price.")
    return YahooExtendedHoursQuote(
        symbol=str(meta.get("symbol", "")).strip() or symbol, price=price, timestamp=timestamp, session=session,
        currency=_clean_optional_text(meta.get("currency")),
        exchange_name=_clean_optional_text(meta.get("exchangeName") or meta.get("fullExchangeName")),
        timezone_name=_clean_optional_text(meta.get("exchangeTimezoneName")), market_state=market_state,
        regular_price=_coerce_float(meta.get("regularMarketPrice")),
        regular_previous_close=_coerce_float(meta.get("previousClose") or meta.get("chartPreviousClose")),
        regular_timestamp=_coerce_int(meta.get("regularMarketTime")),
    )


def _trading_period_bounds(meta: Mapping[str, object], name: str) -> tuple[int | None, int | None]:
    period = meta.get("currentTradingPeriod")
    segment = period.get(name) if isinstance(period, Mapping) else None
    if not isinstance(segment, Mapping):
        return None, None
    return _coerce_int(segment.get("start")), _coerce_int(segment.get("end"))


def _latest_timestamped_close(result: Mapping[str, object]) -> tuple[int, float]:
    timestamps = result.get("timestamp")
    if not isinstance(timestamps, Sequence) or isinstance(timestamps, (str, bytes)):
        raise YahooFinanceDataError("Yahoo Finance chart result did not include timestamps.")
    indicators = result.get("indicators")
    if not isinstance(indicators, Mapping):
        raise YahooFinanceDataError("Yahoo Finance chart result did not include indicators.")
    closes = _first_mapping(indicators.get("quote"), "chart quote values").get("close")
    if not isinstance(closes, Sequence) or isinstance(closes, (str, bytes)):
        raise YahooFinanceDataError("Yahoo Finance quote values did not include closes.")
    for raw_timestamp, raw_close in reversed(list(zip(timestamps, closes))):
        timestamp = _coerce_int(raw_timestamp)
        close = _coerce_float(raw_close)
        if timestamp is not None and close is not None:
            return timestamp, close
    raise YahooFinanceNoExtendedHoursError("Yahoo Finance did not return a usable latest price.")


def _extended_session_for_trading_period(*, timestamp: int, meta: Mapping[str, object]) -> str | None:
    (pre_start, pre_end), (post_start, post_end), (regular_start, regular_end) = (
        _trading_period_bounds(meta, name) for name in ("pre", "post", "regular"))
    for name, start, end in (("pre", pre_start, pre_end), ("post", post_start, post_end)):
        if start is not None and end is not None and start <= timestamp <= end:
            return name
    if pre_start is None and regular_start is not None and timestamp < regular_start:
        return "pre"
    if post_end is None and regular_end is not None and timestamp > regular_end:
        return "post"
    return None


def _normalize_symbol(symbol: str) -> str:
    return require_symbol(symbol, YahooFinanceDataError)


class YahooFinanceError(Exception):
    pass


class YahooFinanceHTTPError(YahooFinanceError):
    pass


class YahooFinanceDataError(YahooFinanceError):
    pass


class YahooFinanceNoExtendedHoursError(YahooFinanceError):
    pass
