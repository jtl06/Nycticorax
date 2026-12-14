"""Bounded, numeric basket analysis using the existing quote and history providers."""
from __future__ import annotations

import asyncio
import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import math
import time
from zoneinfo import ZoneInfo

from nycti.chat.tools.history import execute_history
from nycti.market_reports import _finite, fetch_quote_inputs

PERIODS = ("1w", "1mo", "3mo", "6mo", "ytd", "1y")
ANALYSIS_MAX_SYMBOLS = 20
ANALYSIS_TIMEOUT_SECONDS = 20.0


@dataclass(frozen=True)
class AnalysisRow:
    symbol: str
    currency: str = ""
    price: float | None = None
    percent: float | None = None
    reference_price: float | None = None
    start_date: str = ""
    end_date: str = ""
    adjustment: str = ""
    market_cap: float | None = None
    unavailable: str = ""
    reference_date: str = ""
    timestamp: str = ""
    source: str = ""


@dataclass(frozen=True)
class MarketAnalysis:
    rows: tuple[AnalysisRow, ...]
    view: str
    period: str
    requested_session: str = "regular"

    @property
    def success_count(self) -> int:
        return sum(row.market_cap is not None if self.view == "valuation" else row.percent is not None
                   for row in self.rows)

    def render(self, *, include_timestamps: bool = False) -> str:
        if self.view == "valuation":
            # No implicit FX conversion or claim that this basket covers the whole market.
            lines = ["Market caps (requested basket; ranked within each currency):"]
            ranked = sorted(self.rows, key=lambda row: (row.currency, -(row.market_cap or 0)))
            for row in ranked:
                if row.market_cap is None:
                    lines.append(f"- {row.symbol}: unavailable.")
                    continue
                scale, unit = (1e12, "T") if row.market_cap >= 1e12 else (1e9, "B")
                debug = f" | {row.timestamp} ({row.source})" if include_timestamps else ""
                lines.append(f"- {row.symbol}: {row.currency} {row.market_cap / scale:,.2f}{unit}{debug}")
            return "\n".join(lines)
        label = "Price returns" if self.view == "performance" else "Close vs range high"
        lines = [f"{label} ({self.period}; daily candles, not total returns):"]
        for row in self.rows:
            if row.percent is None:
                lines.append(f"- {row.symbol}: unavailable ({row.unavailable}).")
                continue
            basis = "close" if self.view == "performance" else "range high"
            peak_date = f" ({row.reference_date})" if self.view == "drawdown" else ""
            lines.append(f"- {row.symbol}: {row.percent:+.2f}% | {row.currency} {row.price:,.2f} "
                         f"vs {basis} {row.reference_price:,.2f}{peak_date} | {row.start_date} to {row.end_date}"
                         f" | {row.adjustment}" + (f" ({row.source})" if include_timestamps else ""))
        return "\n".join(lines)


def period_start(today: date, period: str) -> date:
    if period == "ytd":
        return date(today.year - 1, 12, 31)
    if period == "1w":
        return today - timedelta(days=7)
    months = {"1mo": 1, "3mo": 3, "6mo": 6, "1y": 12}[period]
    year, month = divmod(today.year * 12 + today.month - 1 - months, 12)
    month += 1
    return date(year, month, min(today.day, calendar.monthrange(year, month)[1]))


def analyze_series(symbol, series, *, view: str, start: date, end: date) -> AnalysisRow:
    if series.symbol.upper() != symbol.upper() or series.interval != "1day":
        return AnalysisRow(symbol, unavailable="provider identity or interval mismatch")
    # A malformed candle invalidates the calculation instead of silently changing its range.
    try:
        points = sorted((date.fromisoformat(point.datetime[:10]), point) for point in series.values)
        points = [(day, point) for day, point in points if start - timedelta(days=10) <= day <= end]
        if len({day for day, _ in points}) != len(points):
            raise ValueError("duplicate dates")
        if any(not _finite(point.close) or point.close <= 0 for _, point in points):
            raise ValueError("invalid closes")
        anchors = [(day, point) for day, point in points if day <= start]
        if not anchors:
            raise ValueError("comparison date missing")
        anchor_day, anchor = anchors[-1]
        day, latest = points[-1]
        if day <= start or (end - day).days > 7:
            raise ValueError("recent close missing")
        if view == "performance":
            reference, reference_day = anchor.close, anchor_day
        else:
            covered = [(day, point) for day, point in points if day >= anchor_day]
            if any(not _finite(point.high) or point.high < point.close for _, point in covered):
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


async def build_market_analysis(symbols: tuple[str, ...], *, view: str, period: str, executor,
                                now: datetime | None = None) -> MarketAnalysis:
    if view not in {"performance", "drawdown", "valuation"} or period not in PERIODS:
        raise ValueError("Unsupported market analysis")
    if not 1 <= len(symbols) <= ANALYSIS_MAX_SYMBOLS:
        raise ValueError("Analysis supports 1-20 symbols")
    today = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York")).date()
    start = period_start(today, period)
    deadline = time.monotonic() + ANALYSIS_TIMEOUT_SECONDS
    slots = asyncio.Semaphore(3)

    async def one(symbol):
        async with slots:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return AnalysisRow(symbol, unavailable="batch deadline reached")
            try:
                async with asyncio.timeout(remaining):
                    if view == "valuation":
                        inputs = await fetch_quote_inputs(symbol, primary=None,
                            yahoo=executor.yahoo_finance_client, timeout=min(8, remaining))
                        snapshot = inputs.yahoo
                        if (snapshot is not None and _finite(snapshot.market_cap) and snapshot.market_cap > 0
                                and snapshot.currency and snapshot.regular_timestamp
                                and -300 <= (now or datetime.now(timezone.utc)).timestamp() - snapshot.regular_timestamp <= 7 * 86400):
                            return AnalysisRow(symbol, snapshot.currency, market_cap=snapshot.market_cap,
                                timestamp=datetime.fromtimestamp(snapshot.regular_timestamp, timezone.utc).isoformat(),
                                source="Yahoo")
                        return AnalysisRow(symbol, unavailable="no recent market cap")
                    result = await execute_history(executor, symbol=symbol, mode="recent", interval="1day",
                        outputsize=400, start_date=(start - timedelta(days=10)).isoformat(), end_date=today.isoformat())
                    if result.series is not None:
                        return analyze_series(symbol, result.series, view=view, start=start, end=today)
                    return AnalysisRow(symbol, unavailable="history unavailable")
            except Exception:
                # One provider/symbol must not discard completed basket rows; cancellation is not swallowed.
                return AnalysisRow(symbol, unavailable="provider recovery failed")

    rows = await asyncio.gather(*(one(symbol) for symbol in dict.fromkeys(symbols)))
    return MarketAnalysis(tuple(rows), view, period)
