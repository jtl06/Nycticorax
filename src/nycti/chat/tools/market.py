"""Quote, price-history and annual-performance tool handlers over the shared market retrieval path."""
from __future__ import annotations

from datetime import datetime, timezone
from time import perf_counter

from nycti.chat.run_state import ToolExecutionResult, ToolStatus
from nycti.chat.tools.history import HistoryResult, execute_history
from nycti.chat.tools.parsing import AnnualPerformanceToolArguments, PriceHistoryToolArguments, QuoteArguments
from nycti.market_data import market_batch, research_quote
from nycti.market_research import MarketResult, format_quote_evidence
from nycti.timing import elapsed_ms
from nycti.yahoo import YahooFinanceDataError, YahooFinanceHTTPError, format_annual_performance

# Each batch deadline sits inside its tool's executor timeout, so one slow symbol
# becomes an unavailable row instead of discarding the symbols that finished.
QUOTE_BATCH_TIMEOUT_SECONDS = 12.0
HISTORY_BATCH_TIMEOUT_SECONDS = 30.0
ANNUAL_BATCH_TIMEOUT_SECONDS = 12.0


async def stock_quote(runtime, payload: QuoteArguments, context) -> ToolExecutionResult:
    started_at = perf_counter()
    symbols = list(payload.symbols)
    results = await quote_results(runtime, symbols=symbols, now=context.as_of or datetime.now(timezone.utc))
    successes = sum(item.success for item in results)
    quote_status = "ok" if successes == len(symbols) else "mixed" if successes else results[0].status
    metrics: dict[str, int | str] = {
        "stock_quote_ms": elapsed_ms(started_at),
        "stock_quote_count": 1,
        "stock_quote_symbol_count": len(symbols),
        "stock_quote_success_symbol_count": successes,
        "stock_quote_timestamp_count": sum(item.success and item.timestamp_count > 0 for item in results),
        "stock_quote_market_state_count": sum(item.market_state_count for item in results),
        "stock_quote_valuation_symbol_count": sum(item.valuation_count for item in results),
        "market_data_provider": "+".join(sorted({provider for item in results for provider in item.providers})) or "unavailable",
        "stock_quote_symbols": ", ".join(symbols),
        "stock_quote_status": quote_status,
        "stock_quote_error": " | ".join(item.warning if item.success else item.content for item in results
                                        if item.warning or not item.success)[:240],
    }
    status = ToolStatus.OK if quote_status in {"ok", "mixed"} else ToolStatus.EMPTY if quote_status == "symbol_suggestions" else ToolStatus.ERROR
    return ToolExecutionResult(content="\n\n".join(item.content for item in results), status=status, metrics=metrics)


async def price_history(runtime, payload: PriceHistoryToolArguments, context) -> ToolExecutionResult:
    started_at = perf_counter()
    symbols = payload.symbols or (payload.symbol,)

    async def one(symbol: str, _feed_timeout: float) -> HistoryResult:
        return await execute_history(
            runtime,
            symbol=symbol, mode=payload.mode, interval=payload.interval, outputsize=payload.outputsize,
            start_date=payload.start_date, end_date=payload.end_date,
        )

    results = await market_batch(
        symbols, one, concurrency=3, timeout=HISTORY_BATCH_TIMEOUT_SECONDS,
        unavailable=lambda symbol, reason: HistoryResult(f"Price history for `{symbol}` unavailable: {reason}."),
    )
    result = "\n\n".join(item.content for item in results)
    successes = sum(item.success for item in results)
    providers = sorted({item.provider for item in results if item.success})
    metrics: dict[str, int | str] = {
        "price_history_ms": elapsed_ms(started_at),
        "price_history_count": 1,
        "price_history_symbol_count": len(symbols),
        "price_history_success_symbol_count": successes,
        "price_history_failed_symbol_count": len(symbols) - successes,
        "price_history_fallback_symbol_count": sum(item.provider in {"yahoo", "stockscan"} for item in results),
        "market_data_provider": ",".join(providers) or "unavailable",
        "price_history_provider": ",".join(providers) or "unavailable",
        "price_history_symbol": payload.symbol,
        "price_history_symbols": ", ".join(symbols),
        "price_history_mode": payload.mode,
        "price_history_interval": "1day" if payload.mode == "extrema" else payload.interval,
        "price_history_status": "ok" if successes == len(symbols) else "partial" if successes else "http_error",
        "price_history_error": " | ".join(item.content for item in results if not item.success)[:500],
    }
    status = ToolStatus.OK if successes else ToolStatus.ERROR
    return ToolExecutionResult(content=result, status=status, metrics=metrics)


async def annual_performance(runtime, payload: AnnualPerformanceToolArguments, context) -> ToolExecutionResult:
    start_year = payload.start_year or (context.as_of or datetime.now(timezone.utc)).year - 6
    started_at = perf_counter()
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
        results: tuple[MarketResult, ...] = (
            MarketResult("Annual performance failed because the Yahoo Finance client is not configured.", "missing_key"),
        )
    else:
        results = await market_batch(
            payload.symbols, one, concurrency=len(payload.symbols), timeout=ANNUAL_BATCH_TIMEOUT_SECONDS,
            unavailable=lambda symbol, reason: MarketResult(
                f"Annual performance for `{symbol}` unavailable: {reason}.", "http_error"),
        )
    return ToolExecutionResult("\n\n".join(item.content for item in results),
        ToolStatus.OK if any(item.success for item in results) else ToolStatus.ERROR, metrics={
        "annual_performance_ms": elapsed_ms(started_at),
        "annual_performance_count": 1,
        "annual_performance_symbol_count": len(payload.symbols),
        "annual_performance_symbols": ", ".join(payload.symbols),
        "market_data_provider": "yahoo",
    })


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
