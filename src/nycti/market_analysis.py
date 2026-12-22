"""Bounded, numeric basket analysis over typed provider data; never renders tool evidence."""
from __future__ import annotations

import asyncio
import calendar
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from functools import partial
import math
from zoneinfo import ZoneInfo

from nycti.market_data import fetch_quote_inputs, market_batch
from nycti.market_history import fetch_price_history
from nycti.market_models import AnalysisRow, MarketAnalysis, finite_number

PERIODS = ("1d", "1w", "1mo", "3mo", "6mo", "ytd", "1y")
BENCHMARKS = ("SPY", "QQQ", "SOXX")
ANALYSIS_MAX_SYMBOLS = 20
ANALYSIS_TIMEOUT_SECONDS = 20.0
HISTORY_REFRESH_SECONDS = 2.0


def period_start(today: date, period: str) -> date:
    if period == "1d":
        return today - timedelta(days=1)
    if period == "ytd":
        return date(today.year - 1, 12, 31)
    if period == "1w":
        return today - timedelta(days=7)
    months = {"1mo": 1, "3mo": 3, "6mo": 6, "1y": 12}[period]
    year, month = divmod(today.year * 12 + today.month - 1 - months, 12)
    month += 1
    return date(year, month, min(today.day, calendar.monthrange(year, month)[1]))


def analyze_series(symbol, series, *, view: str, start: date, end: date, daily: bool = False) -> AnalysisRow:
    if series.symbol.upper() != symbol.upper() or series.interval != "1day":
        return AnalysisRow(symbol, unavailable="provider identity or interval mismatch")
    # A malformed candle invalidates the calculation instead of silently changing its range.
    try:
        points = sorted((date.fromisoformat(point.datetime[:10]), point) for point in series.values)
        points = [(day, point) for day, point in points if start - timedelta(days=10) <= day <= end]
        if len({day for day, _ in points}) != len(points):
            raise ValueError("duplicate dates")
        if any(not finite_number(point.close) or point.close <= 0 for _, point in points):
            raise ValueError("invalid closes")
        if daily and len(points) >= 2:
            # The last two trading dates, including on weekends and holidays.
            start = points[-2][0]
        anchors = [(day, point) for day, point in points if day <= start]
        if not anchors:
            raise ValueError("comparison date missing")
        anchor_day, anchor = anchors[-1]
        day, latest = points[-1]
        if day <= start or (end - day).days > 7:
            raise ValueError("recent close missing")
        if view in {"performance", "relative"}:
            reference, reference_day = anchor.close, anchor_day
        else:
            covered = [(day, point) for day, point in points if day >= anchor_day]
            if any(not finite_number(point.high) or point.high < point.close for _, point in covered):
                raise ValueError("invalid highs")
            reference_day, peak = max(covered, key=lambda item: item[1].high)
            reference = peak.high
        percent = (latest.close / reference - 1) * 100
        if not math.isfinite(percent):
            raise ValueError("nonfinite return")
        return AnalysisRow(symbol, series.currency or "currency unknown", latest.close, percent, reference,
                           anchor_day.isoformat(), day.isoformat(), series.adjustment,
                           reference_date=reference_day.isoformat(), source=series.provider)
    except (ValueError, TypeError, IndexError):
        return AnalysisRow(symbol, unavailable="insufficient or invalid daily coverage")


async def build_market_analysis(symbols: tuple[str, ...], *, view: str, period: str, primary, yahoo,
                                now: datetime | None = None) -> MarketAnalysis:
    """`primary` serves history only; valuation deliberately reads Yahoo snapshots alone."""
    if view not in {"performance", "relative", "drawdown", "valuation"} or period not in PERIODS:
        raise ValueError("Unsupported market analysis")
    if not 1 <= len(symbols) <= ANALYSIS_MAX_SYMBOLS:
        raise ValueError("Analysis supports 1-20 symbols")
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(ZoneInfo("America/New_York"))
    today = local.date()
    start = period_start(today, period)
    # This is only a hint to check the other feed, never a date assigned to a price.
    expected = today - timedelta(days=int(local.time() < time(9, 30)))
    expected -= timedelta(days=max(0, expected.weekday() - 4))
    lagging: dict[str, AnalysisRow] = {}

    async def one(symbol: str, feed_timeout: float, *, history_client=primary) -> AnalysisRow:
        if view == "valuation":
            inputs = await fetch_quote_inputs(symbol, primary=None, yahoo=yahoo, timeout=feed_timeout)
            snapshot = inputs.yahoo
            if (snapshot is not None and finite_number(snapshot.market_cap) and snapshot.market_cap > 0
                    and snapshot.currency and snapshot.regular_timestamp
                    and -300 <= now.timestamp() - snapshot.regular_timestamp <= 7 * 86400):
                return AnalysisRow(symbol, snapshot.currency, market_cap=snapshot.market_cap,
                    timestamp=datetime.fromtimestamp(snapshot.regular_timestamp, timezone.utc).isoformat(),
                    source="Yahoo")
            return AnalysisRow(symbol, unavailable="no recent market cap")
        result = await fetch_price_history(
            symbol, primary=history_client, yahoo=yahoo, mode="recent", interval="1day", outputsize=400, feed_timeout=feed_timeout,
            start_date=(start - timedelta(days=10)).isoformat(), end_date=today.isoformat(),
        )
        if result.series is None:
            return AnalysisRow(symbol, unavailable="history unavailable")
        row = analyze_series(symbol, result.series, view=view, start=start, end=today, daily=period == "1d")
        if result.provider == "twelvedata" and row.end_date < expected.isoformat():
            lagging[symbol] = row  # Includes a series missing the comparison close.
        return row

    deadline = asyncio.get_running_loop().time() + ANALYSIS_TIMEOUT_SECONDS
    requests = (*BENCHMARKS, *symbols) if view == "relative" else symbols
    rows = await market_batch(requests, one, concurrency=3, timeout=ANALYSIS_TIMEOUT_SECONDS,
                              unavailable=lambda symbol, reason: AnalysisRow(symbol, unavailable=reason))
    # Optional refreshes never take a slot from a first read. Replace a whole
    # series, not just its last price: feeds can have different adjustment bases.
    remaining = deadline - asyncio.get_running_loop().time()
    if lagging and remaining > 0 and callable(getattr(yahoo, "get_price_history", None)):
        alternates = await market_batch(
            lagging, partial(one, history_client=None), concurrency=3, timeout=min(remaining, HISTORY_REFRESH_SECONDS),
            unavailable=lambda symbol, reason: lagging[symbol],
        )
        newer = {}
        for candidate in alternates:
            prior = lagging[candidate.symbol]
            if prior.currency not in ("", "currency unknown", candidate.currency):
                continue
            if candidate.percent is not None and candidate.end_date > prior.end_date:
                newer[candidate.symbol] = candidate
        rows = tuple(newer.get(row.symbol, row) for row in rows)
    if view == "relative":
        # References belong to columns, not to the user's refresh / copy basket.
        indexed = {row.symbol: row for row in rows}
        rows = tuple(_relative(indexed[symbol], indexed) for symbol in symbols)
    return MarketAnalysis(rows, view, period)


def _relative(row: AnalysisRow, indexed: dict[str, AnalysisRow]) -> AnalysisRow:
    differences: dict[str, float | None] = {}
    for name in BENCHMARKS:
        ref = indexed[name]
        comparable = (row.currency == ref.currency == "USD" and row.start_date == ref.start_date
                      and row.end_date == ref.end_date)
        differences[name] = (row.percent - ref.percent if comparable and row.percent is not None
                             and ref.percent is not None else None)
    return replace(row, relative_pp=differences)
