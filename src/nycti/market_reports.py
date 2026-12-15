"""Bounded quote collection and numeric Discord rendering, without model synthesis."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import math
import re
from collections.abc import Awaitable, Callable, Iterable
from typing import TypeGuard, TypeVar

from nycti.twelvedata.models import TwelveDataDataError, TwelveDataQuote
from nycti.yahoo.models import YahooMarketSnapshot

SESSION_LABELS = {"pre": "premarket", "post": "after-hours", "overnight": "overnight", "regular": "regular"}
DISPLAY_SESSIONS = {"after-hours": "AH", "overnight": "overnight market", "last regular": "close"}


@dataclass(frozen=True)
class QuoteRow:
    symbol: str
    price: float | None = None
    currency: str = ""
    percent: float | None = None
    session: str = ""
    basis: str = ""
    timestamp: str = ""
    source: str = ""
    unavailable: str = ""
    reference_price: float | None = None
    regular_price: float | None = None
    regular_percent: float | None = None
    extended_price: float | None = None
    extended_percent: float | None = None
    extended_session: str = ""

    def render(self, *, include_timestamps: bool = False) -> str:
        if self.price is None:
            return f"- {self.symbol}: unavailable ({self.unavailable or 'no usable quote'})."
        move = self.percent or 0
        direction = "\U0001f7e2" if move > 0 else "\U0001f534" if move < 0 else "\u26aa"
        basis = self.basis if include_timestamps else self.basis.replace("regular close", "close")
        if _finite(self.reference_price) and self.reference_price > 0:
            reference = f"{self.reference_price:,.2f}"
            reference = f"${reference}" if self.currency == "USD" else f"{self.currency} {reference}".strip()
            basis = f"{basis} {reference}"
        change = f"{self.percent:+.2f}% {basis}" if self.percent is not None else "change unavailable"
        price = f"{self.currency} {self.price:,.2f}".strip()
        if include_timestamps:
            return f"- {direction} {self.symbol}: {price} | {change} | {self.session} | {self.timestamp} ({self.source})"
        if self.currency == "USD":
            price = f"${self.price:,.2f}"
        session = DISPLAY_SESSIONS.get(self.session, self.session)
        return f"- {direction} {self.symbol}: {price} | {change} | {session}"


@dataclass(frozen=True)
class MarketReport:
    rows: tuple[QuoteRow, ...]
    requested_session: str

    @property
    def success_count(self) -> int:
        return sum(row.price is not None for row in self.rows)

    def render(self, *, include_timestamps: bool = False) -> str:
        label = SESSION_LABELS.get(self.requested_session, "latest available")
        header = f"Quotes ({label}):" if include_timestamps else "Quotes:"
        return header + "\n" + "\n".join(row.render(include_timestamps=include_timestamps) for row in self.rows)


def _finite(value: object) -> TypeGuard[float | int]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _percent(price: float, base: float | None, supplied: float | None = None) -> float | None:
    if _finite(base) and base > 0:
        calculated = (price / base - 1) * 100
        return calculated if _finite(calculated) else None
    return supplied if _finite(supplied) else None


def _currency(value: str | None) -> str:
    return value if value and re.fullmatch(r"[A-Z]{3}", value) else "currency unknown"


def _primary_time(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (ValueError, TypeError):
        return None


def _stamp(value: int | None, now: datetime) -> str:
    if not _finite(value) or value <= 0:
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
        or not _finite(yahoo.extended_price) or yahoo.extended_price <= 0
    ):
        return None
    return QuoteRow(
        symbol, yahoo.extended_price, _currency(yahoo.currency),
        _percent(yahoo.extended_price, yahoo.regular_price),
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
        if not newer_primary_day and regular_stamp and _finite(yahoo.regular_price) and yahoo.regular_price > 0:
            return _session_row(symbol, yahoo.regular_price, yahoo.currency, yahoo.regular_previous_close,
                                yahoo.regular_percent_change, yahoo.market_state == "REGULAR", regular_stamp, "Yahoo")
    if primary is not None and primary.symbol.upper() == symbol.upper() and _finite(primary.close) and primary.close > 0:
        stamp = primary_time.isoformat(sep=" ") if primary_time else "time unavailable"
        if primary_time and len(primary.datetime or "") <= 10:
            stamp = primary_time.date().isoformat() + " (time unavailable)"
        return _session_row(symbol, primary.close, primary.currency, primary.previous_close,
                            primary.percent_change, bool(primary.is_market_open), stamp, "Twelve Data")
    return QuoteRow(symbol, unavailable="providers returned no matching price")


def _session_row(symbol: str, price: float, currency: str | None, previous: float | None, supplied: float | None,
                 is_open: bool, stamp: str, source: str) -> QuoteRow:
    """Normalize either provider's regular-session values into one display row."""
    return QuoteRow(symbol, price, _currency(currency), _percent(price, previous, supplied),
                    "regular" if is_open else "last regular", "vs prev close", stamp, source, reference_price=previous)


REPORT_TIMEOUT_SECONDS = 20.0
_Row = TypeVar("_Row")


async def market_batch(
    symbols: Iterable[str], fetch: Callable[[str, float], Awaitable[_Row]], *,
    concurrency: int, timeout: float, unavailable: Callable[[str, str], _Row],
) -> tuple[_Row, ...]:
    """Pass each lookup its remaining budget so multi-feed reads can time out independently."""
    slots = asyncio.Semaphore(concurrency)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    async def one(symbol: str) -> _Row:
        try:
            async with slots:
                remaining = deadline - loop.time()
                if remaining > 0:
                    return await fetch(symbol, remaining)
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

    async def fetch(symbol: str, remaining: float) -> QuoteRow:
        inputs = await fetch_quote_inputs(symbol, primary=primary, yahoo=yahoo, timeout=min(8, remaining))
        return select_quote_row(symbol, inputs.primary, inputs.yahoo, requested_session=requested_session, now=now)

    rows = await market_batch(symbols, fetch, concurrency=10, timeout=REPORT_TIMEOUT_SECONDS,
                              unavailable=lambda symbol, reason: QuoteRow(symbol, unavailable=reason))
    return MarketReport(rows, requested_session)


@dataclass(frozen=True, slots=True)
class QuoteInputs:
    primary: TwelveDataQuote | None
    yahoo: YahooMarketSnapshot | None
    primary_error: Exception | None = None
    yahoo_error: Exception | None = None


async def fetch_quote_inputs(
    symbol: str, *, primary, yahoo, timeout: float | None = 8.0,
) -> QuoteInputs:
    """Fetch both feeds once. Reports can tolerate failures; research needs their causes."""
    async def call(client, method):
        getter = getattr(client, method, None)
        if not callable(getter) or (timeout is not None and timeout <= 0):
            return None
        try:
            async with asyncio.timeout(timeout):
                return await getter(symbol)
        except Exception as exc:
            return exc

    quote, snapshot = await asyncio.gather(call(primary, "get_market_quote"), call(yahoo, "get_market_snapshot"))
    if isinstance(quote, TwelveDataQuote) and (
        quote.symbol.upper() != symbol.upper() or not _finite(quote.close) or quote.close <= 0
    ):
        quote = TwelveDataDataError("Mismatched symbol or invalid price")
    return QuoteInputs(
        primary=quote if isinstance(quote, TwelveDataQuote) else None,
        yahoo=snapshot if isinstance(snapshot, YahooMarketSnapshot) and snapshot.symbol.upper() == symbol.upper() else None,
        primary_error=quote if isinstance(quote, Exception) else None,
        yahoo_error=snapshot if isinstance(snapshot, Exception) else None,
    )
