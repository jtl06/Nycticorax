from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date, timedelta

from nycti.twelvedata.models import (
    TwelveDataDataError,
    TwelveDataPriceExtrema,
    TwelveDataTimeSeries,
    TwelveDataTimeSeriesPoint,
)

MAX_TIME_SERIES_POINTS = 5000
MAX_EXTREMA_PAGES = 4


async def process_price_extrema(
    fetch_page: Callable[[str | None], Awaitable[TwelveDataTimeSeries]],
    *,
    start_date: str | None,
    end_date: str | None,
    page_size: int = MAX_TIME_SERIES_POINTS,
    max_pages: int = MAX_EXTREMA_PAGES,
) -> TwelveDataPriceExtrema:
    """Page through daily history and reduce it to compact exact extrema."""
    pages: list[TwelveDataTimeSeries] = []
    next_end = end_date
    requested_start = _parse_date(start_date)
    seen_oldest_dates: set[date] = set()
    coverage_complete = False

    for _ in range(max(max_pages, 1)):
        page = await fetch_page(next_end)
        pages.append(page)
        oldest = min((_point_date(point) for point in page.values), default=None)
        if oldest is not None and oldest in seen_oldest_dates:
            break
        # Empty, short, or start-reaching pages prove the requested/provider range was covered.
        if oldest is None or (requested_start is not None and oldest <= requested_start) or len(page.values) < page_size:
            coverage_complete = True
            break
        seen_oldest_dates.add(oldest)
        next_end = (oldest - timedelta(days=1)).isoformat()

    return summarize_price_extrema(pages, coverage_complete=coverage_complete)


def summarize_price_extrema(pages: list[TwelveDataTimeSeries], *, coverage_complete: bool) -> TwelveDataPriceExtrema:
    if not pages:
        raise TwelveDataDataError("Price extrema processing received no history pages.")
    first = pages[0]
    points = sorted({point.datetime: point for page in pages for point in page.values}.values(),
                    key=_point_date, reverse=True)
    if not points:
        raise TwelveDataDataError("Price extrema processing received no historical values.")
    highs, lows, closes = ([point for point in points if getattr(point, field) is not None]
                           for field in ("high", "low", "close"))
    if not highs or not lows or not closes:
        raise TwelveDataDataError("Price extrema processing requires high, low, and close values.")
    return TwelveDataPriceExtrema(
        symbol=first.symbol, name=first.name, exchange=first.exchange,
        instrument_type=first.instrument_type, currency=first.currency,
        coverage_start=points[-1].datetime, coverage_end=points[0].datetime, candle_count=len(points),
        highest_intraday=max(highs, key=lambda point: _price(point.high)),
        highest_close=max(closes, key=lambda point: _price(point.close)),
        lowest_intraday=min(lows, key=lambda point: _price(point.low)),
        latest=max(closes, key=_point_date), provider_request_count=len(pages),
        coverage_complete=coverage_complete, provider=first.provider, adjustment=first.adjustment,
    )


def _price(value: float | None) -> float:
    if value is None:  # pragma: no cover - callers filter missing prices
        raise TwelveDataDataError("Historical point did not include a price.")
    return float(value)


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError as exc:
        raise TwelveDataDataError(f"Invalid historical date: {value}") from exc


def _point_date(point: TwelveDataTimeSeriesPoint) -> date:
    parsed = _parse_date(point.datetime)
    if parsed is None:  # pragma: no cover - model requires datetime
        raise TwelveDataDataError("Historical point did not include a date.")
    return parsed
