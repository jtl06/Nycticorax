"""Typed price-history retrieval with provider recovery; no rendering or tool context."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from nycti.market_models import finite_number

from nycti.twelvedata.models import (
    TwelveDataAPIKeyMissingError, TwelveDataDataError, TwelveDataHTTPError,
    TwelveDataPriceExtrema, TwelveDataTimeSeries,
)
from nycti.twelvedata.processing import process_price_extrema, summarize_price_extrema
from nycti.yahoo.client import YahooFinanceDataError, YahooFinanceHTTPError

ERROR_TEXT_LIMIT = 240


@dataclass(frozen=True)
class HistoryFetch:
    """Validated provider observation. `provider` is empty only when every provider failed."""

    provider: str = ""
    series: TwelveDataTimeSeries | None = None
    extrema: TwelveDataPriceExtrema | None = None
    primary_error: str = ""
    fallback_error: str = ""

    @property
    def success(self) -> bool:
        return bool(self.provider)


def validate_series(series, symbol: str, interval: str) -> TwelveDataTimeSeries:
    if (not isinstance(series, TwelveDataTimeSeries) or series.symbol.upper() != symbol.upper()
            or series.interval != interval):
        raise TwelveDataDataError("History identity or interval mismatch")
    for point in series.values:
        for value in (point.open, point.high, point.low, point.close):
            if value is not None and not finite_number(value):
                raise TwelveDataDataError("Invalid historical prices")
    return series


async def fetch_price_history(symbol: str, *, primary, yahoo, mode: str, interval: str, outputsize: int,
                              start_date: str | None, end_date: str | None, feed_timeout: float | None = None) -> HistoryFetch:
    """Try the primary provider, then Yahoo daily history. Unexpected errors propagate to the batch."""
    fallback = getattr(yahoo, "get_price_history", None)
    daily_interval = "1day" if mode == "extrema" else interval
    # Reserve time for Yahoo only when an alternate daily feed exists. The outer
    # batch still limits the total time for pagination and recovery together.
    timeout = feed_timeout if daily_interval == "1day" and callable(fallback) else None

    async def fetch_page(page_end: str | None) -> TwelveDataTimeSeries:
        async with asyncio.timeout(timeout):
            series = await primary.get_price_history(
                symbol, interval=daily_interval, outputsize=5000 if mode == "extrema" else outputsize,
                start_date=start_date, end_date=page_end,
            )
        return validate_series(series, symbol, daily_interval)

    try:
        if primary is None:
            raise TwelveDataAPIKeyMissingError("Primary history is not configured")
        if mode == "extrema":
            summary = await process_price_extrema(fetch_page, start_date=start_date, end_date=end_date)
            return HistoryFetch("twelvedata", extrema=summary)
        series = await fetch_page(end_date)
        if not series.values:
            raise TwelveDataDataError("No primary history candles in the requested range")
        return HistoryFetch("twelvedata", series=series)
    except TimeoutError:
        primary_error = "Primary history request timed out"
    except (TwelveDataAPIKeyMissingError, TwelveDataHTTPError, TwelveDataDataError) as exc:
        primary_error = str(exc)[:ERROR_TEXT_LIMIT]

    fallback_error = "Yahoo history is not configured"
    if callable(fallback):
        try:
            series = await fallback(symbol, interval=daily_interval,
                outputsize=60000 if mode == "extrema" else outputsize, start_date=start_date,
                end_date=end_date, full_history=mode == "extrema")
            validate_series(series, symbol, daily_interval)
            if not series.values:
                raise YahooFinanceDataError("No alternate history candles in the requested range")
            # A returned series cannot prove complete listing coverage. Do not
            # silently promote its range maximum to a verified all-time high.
            extrema = summarize_price_extrema([series], coverage_complete=False) if mode == "extrema" else None
            return HistoryFetch("yahoo", series=series, extrema=extrema, primary_error=primary_error)
        except (YahooFinanceHTTPError, YahooFinanceDataError, TwelveDataDataError, OSError) as exc:
            fallback_error = str(exc)[:ERROR_TEXT_LIMIT]
    return HistoryFetch(primary_error=primary_error, fallback_error=fallback_error)
