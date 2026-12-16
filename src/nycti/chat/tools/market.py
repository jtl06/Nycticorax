"""Quote, price-history and annual-performance tool handlers over the shared market retrieval path."""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from nycti.chat.tools import schemas as spec
from nycti.chat.tools.schemas import ToolInput, argument
from nycti.chat.tool_io import ToolExecutionResult, ToolStatus
from nycti.chat.tools.history import execute_history
from nycti.market_data import market_batch, research_quote
from nycti.market_models import MarketResult
from nycti.market_research import format_quote_evidence
from nycti.yahoo import YahooFinanceDataError, YahooFinanceHTTPError, format_annual_performance

# Each batch deadline sits inside its tool's executor timeout, so one slow symbol
# becomes an unavailable row instead of discarding the symbols that finished.
QUOTE_BATCH_TIMEOUT_SECONDS = 12.0
HISTORY_BATCH_TIMEOUT_SECONDS = 30.0
ANNUAL_BATCH_TIMEOUT_SECONDS = 12.0

MAX_QUOTE_SYMBOLS = 10
MAX_HISTORY_SYMBOLS = 20
HISTORY_MODES = ("recent", "extrema")
MAX_ANNUAL_SYMBOLS = 5


def _symbol_list(payload: dict[str, object], *, max_items: int = MAX_QUOTE_SYMBOLS) -> list[str] | None:
    symbols: dict[str, None] = {}
    for value in spec.argument_values(payload, "symbol", "symbols"):
        for token in _split_symbol_tokens(value):
            symbols[token.upper()] = None
            if len(symbols) >= max_items:
                return list(symbols)
    return list(symbols) or None


def _split_symbol_tokens(value: str) -> list[str]:
    return [token.strip() for token in re.split(r"[\s,]+", value) if token.strip()]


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
        data.update(symbol=symbols[0], symbols=symbols, mode=(spec.optional_string(data, "mode") or "recent").casefold())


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


def _market_result(
    symbols: Sequence[str], rows: Sequence[MarketResult], *, feature: str, **metrics: str | int,
) -> ToolExecutionResult:
    """Both model text and telemetry are projections of the same ordered symbol results."""
    by_symbol = dict(zip(symbols, rows, strict=True))
    successful = any(row.success for row in rows)
    status = ToolStatus.OK if successful else ToolStatus.ERROR
    if not successful and rows[0].status == "symbol_suggestions":
        status = ToolStatus.EMPTY
    return ToolExecutionResult(
        "\n\n".join(row.content for row in rows), status, market=by_symbol, metrics={
            f"{feature}_symbol_count": len(symbols), f"{feature}_symbols": ", ".join(symbols),
            **metrics,
        },
    )


async def stock_quote(runtime, payload: QuoteArguments, context) -> ToolExecutionResult:
    symbols = list(payload.symbols)
    rows = await quote_results(runtime, symbols=symbols, now=context.as_of or datetime.now(timezone.utc))
    successes = sum(row.success for row in rows)
    return _market_result(
        symbols, rows, feature="stock_quote",
        stock_quote_status="ok" if successes == len(symbols) else "mixed" if successes else rows[0].status,
        stock_quote_success_symbol_count=successes,
        stock_quote_timestamp_count=sum(row.success and row.timestamp_count > 0 for row in rows),
        stock_quote_market_state_count=sum(row.market_state_count for row in rows),
        stock_quote_valuation_symbol_count=sum(row.valuation_count for row in rows),
        market_data_provider="+".join(sorted({p for row in rows for p in row.providers})) or "unavailable",
        stock_quote_error=" | ".join(row.warning if row.success else row.content for row in rows
                                     if row.warning or not row.success)[:240],
    )


async def price_history(runtime, payload: PriceHistoryToolArguments, context) -> ToolExecutionResult:
    symbols = payload.symbols or (payload.symbol,)

    async def one(symbol: str, feed_timeout: float) -> MarketResult:
        return await execute_history(
            runtime, feed_timeout=feed_timeout,
            symbol=symbol, mode=payload.mode, interval=payload.interval, outputsize=payload.outputsize,
            start_date=payload.start_date, end_date=payload.end_date,
        )

    results = await market_batch(
        symbols, one, concurrency=3, timeout=HISTORY_BATCH_TIMEOUT_SECONDS,
        unavailable=lambda symbol, reason: MarketResult(f"Price history for `{symbol}` unavailable: {reason}.", "http_error"),
    )
    successes = sum(row.success for row in results)
    providers = ",".join(sorted({p for row in results for p in row.providers})) or "unavailable"
    return _market_result(
        symbols, results, feature="price_history", price_history_symbol=payload.symbol,
        price_history_success_symbol_count=successes, price_history_failed_symbol_count=len(symbols) - successes,
        price_history_fallback_symbol_count=sum(bool({"yahoo", "stockscan"}.intersection(row.providers)) for row in results),
        market_data_provider=providers, price_history_provider=providers, price_history_mode=payload.mode,
        price_history_interval="1day" if payload.mode == "extrema" else payload.interval,
        price_history_status="ok" if successes == len(symbols) else "partial" if successes else "http_error",
        price_history_error=" | ".join(row.content for row in results if not row.success)[:500],
    )


async def annual_performance(runtime, payload: AnnualPerformanceToolArguments, context) -> ToolExecutionResult:
    start_year = payload.start_year or (context.as_of or datetime.now(timezone.utc)).year - 6
    yahoo = runtime.yahoo_finance_client

    async def one(symbol: str, _feed_timeout: float) -> MarketResult:
        try:
            performance = await yahoo.get_annual_performance(symbol, start_year=start_year)
        except YahooFinanceHTTPError as exc:
            return MarketResult(f"Annual performance for `{symbol}` failed: {str(exc).strip() or 'Yahoo request failed.'}", "http_error")
        except YahooFinanceDataError:
            return MarketResult(f"Annual performance for `{symbol}` failed because Yahoo returned malformed history.", "data_error")
        return MarketResult(format_annual_performance(performance), providers=("yahoo",))

    if yahoo is None:
        return ToolExecutionResult(
            "Annual performance failed because the Yahoo Finance client is not configured.", ToolStatus.ERROR,
            metrics={"annual_performance_symbol_count": len(payload.symbols),
                     "annual_performance_symbols": ", ".join(payload.symbols), "market_data_provider": "yahoo"},
        )
    results = await market_batch(
        payload.symbols, one, concurrency=len(payload.symbols), timeout=ANNUAL_BATCH_TIMEOUT_SECONDS,
        unavailable=lambda symbol, reason: MarketResult(
            f"Annual performance for `{symbol}` unavailable: {reason}.", "http_error"),
    )
    return _market_result(payload.symbols, results, feature="annual_performance",
                          market_data_provider="yahoo")


async def quote_results(runtime, *, symbols: list[str], now: datetime) -> list[MarketResult]:
    async def one(symbol: str, feed_timeout: float) -> MarketResult:
        return await single_quote(runtime, symbol=symbol, now=now, timeout=feed_timeout)

    return list(await market_batch(
        symbols, one, concurrency=max(1, len(symbols)), timeout=QUOTE_BATCH_TIMEOUT_SECONDS,
        unavailable=lambda symbol, reason: MarketResult(
            f"Market quote for `{symbol.upper()}` unavailable: {reason}.", "http_error"),
    ))


async def single_quote(runtime, *, symbol: str, now: datetime | None = None, timeout: float | None = None) -> MarketResult:
    """Research one symbol; `timeout` bounds each feed, and the caller bounds any follow-up lookup."""
    research = await research_quote(
        symbol, primary=runtime.market_data_client, yahoo=runtime.yahoo_finance_client,
        now=now or datetime.now(timezone.utc), timeout=timeout,
    )
    return format_quote_evidence(research)


TOOLS = (
    spec.ToolSpec(
        name=spec.STOCK_QUOTE_TOOL_NAME, evidence=spec.Evidence.SOURCE,
        description=(
            "Fetch current prices and available extended sessions, market cap and shares outstanding for stocks, ETFs, "
            "indexes, futures or FX pairs. A bare FX pair like USD/JPY asks for the rate; pass BASE/QUOTE. Try "
            "supplied or discovered tickers directly, even without '$'. Speaker names are people, not tickers. Verify "
            "unclear listings with web; never invent a symbol by uppercasing a company name. Batch up to 10; issue "
            "larger sets as disjoint parallel calls. For market-cap comparisons request both symbols. For sector moves "
            "combine a benchmark and representative constituents with news. Retry only failed symbols once."
        ),
        handler=stock_quote, metric="stock_quote", available=spec.prices, read_only=True,
        timeout_seconds=15,
        fallback="If quote fails, explain the provider/symbol issue and avoid inventing prices.",
    ),
    spec.ToolSpec(
        name=spec.PRICE_HISTORY_TOOL_NAME, evidence=spec.Evidence.SOURCE,
        description=(
            "Fetch recent candles or compact long-range extrema. For multiple stocks use one symbols batch (up to 20), "
            "not separate calls. Provider rate limits trigger automatic fallback; partial failures remain per symbol. Use mode=extrema "
            "for all-time/record highs, highest closes, lows, or drawdowns from a peak; the server pages through "
            "daily history and returns only processed extrema plus explicit coverage, not raw candles. Pair extrema "
            "with quote when calculating a drawdown from the current live price."
            " For an additional reported ATH/history source, use url_extract with market_source=stockscan."
        ),
        handler=price_history, metric="price_history", available=spec.prices, read_only=True,
        timeout_seconds=35,
        fallback="Automatic alternate-provider recovery was attempted; preserve successful symbols and identify remaining gaps. Do not repeat an exhausted provider request.",
    ),
    spec.ToolSpec(
        name=spec.ANNUAL_PERFORMANCE_TOOL_NAME, evidence=spec.Evidence.SOURCE,
        description=(
            "Compute exact calendar-year underlying price changes and cash distributions for up to 5 market "
            "symbols from Yahoo Finance daily history. Use for annual return, dividend, or distribution questions. "
            "A successful result is self-contained for the requested years; do not follow it with quote or "
            "price-history calls unless the user also requested current/intraday data or a required field is missing."
        ),
        handler=annual_performance, metric="annual_performance", available=lambda r, _: r.yahoo_finance_client is not None, read_only=True,
        timeout_seconds=15,
        fallback="If annual history fails, report the affected symbol and do not estimate missing values.",
    ),
)
