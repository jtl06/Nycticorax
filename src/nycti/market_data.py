"""The single quote retrieval path: bounded provider reads, recovery and session-aware price selection.

Reports, valuation analysis and research read through `fetch_quote_inputs` and fan out through
`market_batch`. Only a price report can finish early on a complete Yahoo snapshot.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, time, timezone
import re
from typing import TypeVar
from zoneinfo import ZoneInfo

from nycti.market_models import SESSION_LABELS, MarketReport, QuoteRow, finite_number, price_change
from nycti.market_research import QuoteResearch
from nycti.twelvedata.models import (
    TwelveDataAPIKeyMissingError, TwelveDataDataError, TwelveDataHTTPError, TwelveDataQuote,
)
from nycti.yahoo import (
    YahooExtendedHoursQuote, YahooFinanceDataError, YahooFinanceHTTPError, YahooFinanceNoExtendedHoursError,
    YahooMarketSnapshot, yahoo_extended_hours_from_snapshot,
)

FEED_TIMEOUT_SECONDS = 8.0
REPORT_TIMEOUT_SECONDS = 20.0
FAST_QUOTE_MAX_AGE_SECONDS = 15 * 60
_PRIMARY_FAILURES = (TwelveDataAPIKeyMissingError, TwelveDataHTTPError, TwelveDataDataError, TimeoutError)
_YAHOO_FAILURES = (YahooFinanceHTTPError, YahooFinanceDataError, TimeoutError)
# Symbol search spends a primary credit, so only lookup-style errors that are not outages trigger it.
_NOT_A_LOOKUP_ERROR = (
    "api key", "unauthorized", "forbidden", "permission", "quota", "rate limit", "too many requests",
    "limit exceeded", "temporarily unavailable", "internal error", "service unavailable", "timeout",
    "timed out", "connection", "network",
)
_LOOKUP_ERROR = ("symbol", "instrument", "ticker", "not found", "unknown", "no data", "not available", "invalid")


def _currency(value: str | None) -> str:
    return value if value and re.fullmatch(r"[A-Z]{3}", value) else "currency unknown"


def _primary_time(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (ValueError, TypeError):
        return None


def _stamp(value: int | None, now: datetime) -> str:
    if not finite_number(value) or value <= 0:
        return ""
    try:
        instant = datetime.fromtimestamp(value, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return ""
    if (instant - now).total_seconds() > 300:
        return ""
    return instant.strftime("%Y-%m-%d %H:%M UTC")


def select_quote_row(
    symbol: str, primary: TwelveDataQuote | None, yahoo: YahooMarketSnapshot | None,
    *, requested_session: str, now: datetime,
) -> QuoteRow:
    if yahoo is not None and yahoo.symbol.upper() != symbol.upper():
        yahoo = None
    regular = _regular_row(symbol, primary, yahoo, now)
    extended = extended_row(symbol, yahoo, now)
    latest = extended or regular
    if requested_session == "latest":
        selected = latest
    elif requested_session == "regular":
        selected = regular
    elif extended and extended.session == SESSION_LABELS[requested_session]:
        selected = extended
    else:
        reason = f"no fresh {SESSION_LABELS[requested_session]} quote"
        if yahoo is not None and latest.price is not None and latest.session in SESSION_LABELS.values():
            reason += f"; {latest.session} data is available instead"
        selected = QuoteRow(symbol, unavailable=reason)
    return replace(selected, regular_price=regular.price, regular_percent=regular.percent,
                   extended_price=extended.price if extended else None,
                   extended_percent=extended.percent if extended else None,
                   extended_session=extended.session if extended else "")


def extended_row(symbol: str, yahoo: YahooMarketSnapshot | None, now: datetime) -> QuoteRow | None:
    """An extended price must be fresh and use its own provider's regular close."""
    if yahoo is None or yahoo.symbol.upper() != symbol.upper():
        return None
    stamp = _stamp(yahoo.extended_timestamp, now)
    if (
        not stamp or yahoo.extended_timestamp is None
        or (yahoo.regular_timestamp and yahoo.extended_timestamp <= yahoo.regular_timestamp)
        or now.timestamp() - yahoo.extended_timestamp > 18 * 3600
        or yahoo.extended_session not in {"pre", "post", "overnight"}
        or not finite_number(yahoo.extended_price) or yahoo.extended_price <= 0
    ):
        return None
    return QuoteRow(
        symbol, yahoo.extended_price, _currency(yahoo.currency),
        price_change(yahoo.extended_price, yahoo.regular_price),
        SESSION_LABELS[yahoo.extended_session], "vs regular close", stamp, "Yahoo",
        reference_price=yahoo.regular_price,
    )


def _regular_row(
    symbol: str, primary: TwelveDataQuote | None, yahoo: YahooMarketSnapshot | None, now: datetime,
) -> QuoteRow:
    primary_time = _primary_time(primary.datetime) if primary is not None else None
    if yahoo is not None:
        regular_stamp = _stamp(yahoo.regular_timestamp, now)
        newer_primary_day = bool(
            primary_time and regular_stamp and yahoo.regular_timestamp is not None
            and primary_time.date() > datetime.fromtimestamp(yahoo.regular_timestamp, timezone.utc).date()
        )
        if not newer_primary_day and regular_stamp and finite_number(yahoo.regular_price) and yahoo.regular_price > 0:
            return _session_row(symbol, yahoo.regular_price, yahoo.currency, yahoo.regular_previous_close,
                                yahoo.regular_percent_change, yahoo.market_state == "REGULAR", regular_stamp, "Yahoo")
    if primary is not None and primary.symbol.upper() == symbol.upper() and finite_number(primary.close) and primary.close > 0:
        stamp = primary_time.isoformat(sep=" ") if primary_time else "time unavailable"
        if primary_time and len(primary.datetime or "") <= 10:
            stamp = primary_time.date().isoformat() + " (time unavailable)"
        return _session_row(symbol, primary.close, primary.currency, primary.previous_close,
                            primary.percent_change, bool(primary.is_market_open), stamp, "Twelve Data")
    return QuoteRow(symbol, unavailable="providers returned no matching price")


def _session_row(symbol: str, price: float, currency: str | None, previous: float | None, supplied: float | None,
                 is_open: bool, stamp: str, source: str) -> QuoteRow:
    """Normalize either provider's regular-session values into one display row."""
    return QuoteRow(symbol, price, _currency(currency), price_change(price, previous, supplied),
                    "regular" if is_open else "last regular", "vs prev close", stamp, source, reference_price=previous)


_Row = TypeVar("_Row")


async def market_batch(
    symbols: Iterable[str], fetch: Callable[[str, float], Awaitable[_Row]], *,
    concurrency: int, timeout: float, unavailable: Callable[[str, str], _Row],
) -> tuple[_Row, ...]:
    """Bound the entire batch including queued symbols and any follow-up lookups."""
    slots = asyncio.Semaphore(concurrency)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    async def one(symbol: str) -> _Row:
        try:
            async with asyncio.timeout_at(deadline), slots:
                remaining = deadline - loop.time()
                if remaining > 0:
                    # Time out a stalled feed first, leaving room to use the other feed.
                    return await fetch(symbol, min(FEED_TIMEOUT_SECONDS, remaining * 0.9))
        except TimeoutError:
            pass
        except Exception:
            return unavailable(symbol, "provider recovery failed")
        return unavailable(symbol, "batch deadline reached")

    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(one(symbol)) for symbol in dict.fromkeys(symbols)]
    return tuple(task.result() for task in tasks)


async def build_market_report(
    symbols: tuple[str, ...], *, requested_session: str, primary, yahoo,
    now: datetime | None = None,
) -> MarketReport:
    now = now or datetime.now(timezone.utc)

    async def fetch(symbol: str, feed_timeout: float) -> QuoteRow:
        inputs = await fetch_quote_inputs(
            symbol, primary=primary, yahoo=yahoo, timeout=feed_timeout,
            sufficient=lambda snapshot: _complete_report_snapshot(symbol, snapshot, requested_session, now),
        )
        return select_quote_row(symbol, inputs.primary, inputs.yahoo, requested_session=requested_session, now=now)

    rows = await market_batch(symbols, fetch, concurrency=10, timeout=REPORT_TIMEOUT_SECONDS,
                              unavailable=lambda symbol, reason: QuoteRow(symbol, unavailable=reason))
    return MarketReport(rows, requested_session)


def _complete_report_snapshot(symbol: str, snapshot: YahooMarketSnapshot, session: str, now: datetime) -> bool:
    """Only skip the other feed when both the requested print and its comparison are usable."""
    if snapshot.symbol.upper() != symbol.upper() or _currency(snapshot.currency) == "currency unknown":
        return False
    if not all(finite_number(n) and n > 0 for n in (snapshot.regular_price, snapshot.regular_previous_close)):
        return False
    regular = snapshot.regular_timestamp
    if not regular or not _stamp(regular, now):
        return False
    extended = extended_row(symbol, snapshot, now)
    if extended and session in ("latest", snapshot.extended_session):
        stamp = snapshot.extended_timestamp
        if not stamp or stamp - regular > 24 * 3600 or extended.percent is None:
            return False
    elif session in ("latest", "regular") and snapshot.market_state == "REGULAR":
        stamp = regular
    else:
        return False
    return 0 <= now.timestamp() - stamp <= FAST_QUOTE_MAX_AGE_SECONDS


@dataclass(frozen=True, slots=True)
class QuoteInputs:
    primary: TwelveDataQuote | None
    yahoo: YahooMarketSnapshot | None
    primary_error: Exception | None = None
    yahoo_error: Exception | None = None


async def fetch_quote_inputs(
    symbol: str, *, primary, yahoo, timeout: float | None = FEED_TIMEOUT_SECONDS,
    sufficient: Callable[[YahooMarketSnapshot], bool] | None = None,
) -> QuoteInputs:
    """Fetch both feeds once, each under its own timeout. Reports tolerate failures; research needs causes."""
    async def call(client, method):
        getter = getattr(client, method, None)
        if not callable(getter) or (timeout is not None and timeout <= 0):
            return None
        try:
            async with asyncio.timeout(timeout):
                return await getter(symbol)
        except Exception as exc:
            return exc

    async with asyncio.TaskGroup() as group:
        pending = group.create_task(call(primary, "get_market_quote"))
        snapshot = await call(yahoo, "get_market_snapshot")
        if (sufficient is not None and not pending.done() and isinstance(snapshot, YahooMarketSnapshot)
                and sufficient(snapshot)):
            pending.cancel()
            return QuoteInputs(primary=None, yahoo=snapshot)
    quote = pending.result()
    if isinstance(quote, TwelveDataQuote) and (
        quote.symbol.upper() != symbol.upper() or not finite_number(quote.close) or quote.close <= 0
    ):
        quote = TwelveDataDataError("Mismatched symbol or invalid price")
    return QuoteInputs(
        primary=quote if isinstance(quote, TwelveDataQuote) else None,
        yahoo=snapshot if isinstance(snapshot, YahooMarketSnapshot) and snapshot.symbol.upper() == symbol.upper() else None,
        primary_error=quote if isinstance(quote, Exception) else None,
        yahoo_error=snapshot if isinstance(snapshot, Exception) else None,
    )


async def research_quote(
    symbol: str, *, primary, yahoo, now: datetime, timeout: float | None = None,
) -> QuoteResearch:
    """Observations for quote evidence, recovering a failed primary quote from Yahoo.

    Expected provider failures, including feed timeouts, become research fields; anything else propagates.
    """
    inputs = await fetch_quote_inputs(symbol, primary=primary, yahoo=yahoo, timeout=timeout)
    if inputs.yahoo_error is not None and not isinstance(inputs.yahoo_error, _YAHOO_FAILURES):
        raise inputs.yahoo_error
    if inputs.primary_error is not None and not isinstance(inputs.primary_error, _PRIMARY_FAILURES):
        raise inputs.primary_error
    snapshot = inputs.yahoo
    extended: YahooExtendedHoursQuote | None = None
    if snapshot is not None:
        if extended_row(symbol, snapshot, now):
            extended = yahoo_extended_hours_from_snapshot(snapshot)
        else:
            snapshot = replace(snapshot, extended_price=None, extended_timestamp=None, extended_session=None)

    if inputs.primary is not None:
        research = QuoteResearch(symbol, primary=inputs.primary, snapshot=snapshot)
        if not _regular_session_closed(inputs.primary.is_market_open, now):
            return research
        if extended is not None:
            return replace(research, extended=extended)
        looked_up, warnings = await _extended_quote(symbol, yahoo, now)
        return replace(research, extended=looked_up, warnings=warnings)

    error = inputs.primary_error or TwelveDataDataError("Malformed primary quote")
    if isinstance(error, TwelveDataHTTPError) and _looks_like_symbol_lookup(str(error)):
        try:
            matches = tuple(await primary.search_symbols(symbol))
        except _PRIMARY_FAILURES:
            matches = ()
        if matches:
            return QuoteResearch(symbol, primary_error=error, snapshot=snapshot, suggestions=matches)
    research = QuoteResearch(symbol, primary_error=error, snapshot=snapshot)
    if snapshot is not None and select_quote_row(
        symbol, None, snapshot, requested_session="latest", now=now,
    ).price is not None:
        return replace(research, extended=extended, fallback="snapshot")
    looked_up, warnings = await _extended_quote(symbol, yahoo, now)
    if looked_up is not None:
        return replace(research, extended=looked_up, fallback="extended")
    return replace(research, warnings=warnings)


async def _extended_quote(
    symbol: str, yahoo, now: datetime,
) -> tuple[YahooExtendedHoursQuote | None, tuple[str, ...]]:
    """A separately fetched extended-hours quote, held to the same freshness rules as a snapshot's."""
    lookup = getattr(yahoo, "get_extended_hours_quote", None)
    if not callable(lookup):
        return None, ()
    try:
        quote = await lookup(symbol)
        if (not isinstance(quote, YahooExtendedHoursQuote) or quote.symbol.upper() != symbol.upper()
                or not finite_number(quote.price) or quote.price <= 0):
            raise YahooFinanceDataError("Invalid extended-hours quote")
    except YahooFinanceNoExtendedHoursError:
        return None, ()
    except _YAHOO_FAILURES as exc:
        return None, (f"Yahoo Finance extended-hours fallback for `{symbol.upper()}` failed: {exc}",)
    as_snapshot = YahooMarketSnapshot(
        symbol=quote.symbol, currency=quote.currency, regular_price=quote.regular_price,
        regular_timestamp=quote.regular_timestamp, extended_price=quote.price,
        extended_timestamp=quote.timestamp, extended_session=quote.session,
    )
    return (quote if extended_row(symbol, as_snapshot, now) else None), ()


def _looks_like_symbol_lookup(error_text: str) -> bool:
    normalized = error_text.strip().casefold()
    return (not any(marker in normalized for marker in _NOT_A_LOOKUP_ERROR)
            and any(marker in normalized for marker in _LOOKUP_ERROR))


def _regular_session_closed(is_market_open: bool | None, now: datetime) -> bool:
    """Trust the provider flag; without one, assume New York regular hours on weekdays."""
    if is_market_open is not None:
        return not is_market_open
    local = now.astimezone(ZoneInfo("America/New_York"))
    return local.weekday() >= 5 or not time(9, 30) <= local.time() < time(16)
