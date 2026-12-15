from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, time, timezone
from time import perf_counter
from zoneinfo import ZoneInfo

from nycti.chat.run_state import ToolExecutionResult, ToolStatus
from nycti.chat.tools.parsing import AnnualPerformanceToolArguments, PriceHistoryToolArguments, QuoteArguments
from nycti.timing import elapsed_ms
from nycti.chat.tools.history import HistoryResult, execute_history
from nycti.market_data import extended_row, fetch_quote_inputs, market_batch, select_quote_row
from nycti.market_models import finite_number
from nycti.twelvedata.formatting import format_market_quote_message, format_symbol_suggestions_message
from nycti.twelvedata.models import TwelveDataAPIKeyMissingError, TwelveDataDataError, TwelveDataHTTPError, TwelveDataQuote
from nycti.yahoo import (
    YahooFinanceDataError, YahooFinanceHTTPError, YahooFinanceNoExtendedHoursError,
    YahooMarketSnapshot, format_annual_performance, format_yahoo_current_session_quote_message,
    format_yahoo_extended_hours_message, format_yahoo_market_snapshot_message,
    yahoo_extended_hours_from_snapshot,
)

YAHOO_PRIMARY_FALLBACK_MARKER = "Primary quote provider was unavailable"


@dataclass(frozen=True)
class MarketResult:
    content: str
    status: str = "ok"
    providers: tuple[str, ...] = ()
    timestamp_count: int = 0
    market_state_count: int = 0
    valuation_count: int = 0
    warning: str = ""

    @property
    def success(self) -> bool:
        return self.status == "ok"


HISTORY_BATCH_TIMEOUT_SECONDS = 30.0


async def stock_quote(runtime, payload: QuoteArguments, context) -> ToolExecutionResult:
    started_at = perf_counter()
    symbols = list(payload.symbols)
    results = await quote_results(runtime, symbols=symbols)
    successes = sum(item.success for item in results)
    quote_status = "ok" if successes == len(symbols) else "mixed" if successes else results[0].status
    metrics = {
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

    async def one(symbol: str, remaining: float) -> HistoryResult:
        async with asyncio.timeout(remaining):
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
    metrics = {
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
    start_year = payload.start_year or datetime.now(timezone.utc).year - 6
    started_at = perf_counter()
    results = await _annual_results(
        runtime,
        symbols=list(payload.symbols),
        start_year=start_year,
    )
    return ToolExecutionResult("\n\n".join(item.content for item in results),
        ToolStatus.OK if any(item.success for item in results) else ToolStatus.ERROR, metrics={
        "annual_performance_ms": elapsed_ms(started_at),
        "annual_performance_count": 1,
        "annual_performance_symbol_count": len(payload.symbols),
        "annual_performance_symbols": ", ".join(payload.symbols),
        "market_data_provider": "yahoo",
    })

async def _annual_results(runtime, *, symbols: list[str], start_year: int) -> list[MarketResult]:
    if runtime.yahoo_finance_client is None:
        return [MarketResult("Annual performance failed because the Yahoo Finance client is not configured.", "missing_key")]

    async def fetch_one(symbol):
        try:
            performance = await runtime.yahoo_finance_client.get_annual_performance(symbol, start_year=start_year)
            return MarketResult(format_annual_performance(performance), providers=("yahoo",))
        except YahooFinanceHTTPError as exc:
            return MarketResult(f"Annual performance for `{symbol}` failed: {str(exc).strip() or 'Yahoo request failed.'}", "http_error")
        except YahooFinanceDataError:
            return MarketResult(f"Annual performance for `{symbol}` failed because Yahoo returned malformed history.", "data_error")
    return await asyncio.gather(*(fetch_one(symbol) for symbol in symbols))


async def quote_results(runtime, *, symbols: list[str]) -> list[MarketResult]:
    return await asyncio.gather(*(single_quote(runtime, symbol=symbol) for symbol in symbols))


async def single_quote(runtime, *, symbol: str) -> MarketResult:
    # The executor bounds this whole operation, including any symbol lookup.
    inputs = await fetch_quote_inputs(
        symbol, primary=runtime.market_data_client, yahoo=runtime.yahoo_finance_client, timeout=None,
    )
    if inputs.yahoo_error and not isinstance(inputs.yahoo_error, (YahooFinanceHTTPError, YahooFinanceDataError)):
        raise inputs.yahoo_error
    snapshot = inputs.yahoo
    if snapshot and extended_row(symbol, snapshot, datetime.now().astimezone()) is None:
        snapshot = replace(snapshot, extended_price=None, extended_timestamp=None, extended_session=None)
    primary = inputs.primary or inputs.primary_error or TwelveDataDataError("Malformed primary quote")
    if isinstance(primary, TwelveDataHTTPError) and _should_search_symbol_matches(str(primary)):
        try:
            matches = await runtime.market_data_client.search_symbols(symbol)
        except (TwelveDataAPIKeyMissingError, TwelveDataHTTPError, TwelveDataDataError):
            matches = []
        if matches:
            return MarketResult(format_symbol_suggestions_message(symbol.upper(), matches), "symbol_suggestions")
    if isinstance(primary, Exception) and not isinstance(
        primary, (TwelveDataAPIKeyMissingError, TwelveDataHTTPError, TwelveDataDataError)
    ):
        raise primary
    if not isinstance(primary, TwelveDataQuote):
        fallback = await _yahoo_quote_after_primary_failure(runtime, symbol, snapshot)
        if fallback is not None and fallback.success:
            return fallback
        if isinstance(primary, TwelveDataAPIKeyMissingError):
            return MarketResult("Market quote failed because TWELVE_DATA_API_KEY is not configured.", "missing_key")
        if isinstance(primary, TwelveDataDataError):
            return MarketResult(f"Market quote for `{symbol.upper()}` failed because the Twelve Data response was malformed.", "data_error")
        detail = str(primary).strip()
        message = f"Market quote for `{symbol.upper()}` failed: {detail}" if detail else f"Market quote for `{symbol.upper()}` failed because the Twelve Data request failed."
        return MarketResult(message, "http_error")
    message = format_market_quote_message(primary)
    providers = ["twelvedata"]
    timestamp_count = int(bool(primary.datetime))
    market_state_count = int(bool(snapshot and snapshot.market_state))
    warning = ""
    if _should_try_extended_hours(primary.is_market_open):
        extended = yahoo_extended_hours_from_snapshot(snapshot) if snapshot is not None else None
        if extended is not None:
            extra = MarketResult(format_yahoo_extended_hours_message(extended, regular_close=primary.close),
                                providers=("yahoo",), timestamp_count=1, market_state_count=int(bool(extended.market_state)))
            regular_close = extended.regular_price
        else:
            extra, regular_close = await _extended_quote(runtime, symbol=symbol, regular_close=primary.close)
        if extra is not None:
            if extra.success:
                if regular_close is not None and abs(regular_close - primary.close) >= 0.01:
                    message = format_market_quote_message(primary, include_price_details=False)
                    message += "\nProvider reconciliation: Yahoo's same-page regular and extended-hours prices override the conflicting Twelve Data price fields."
                message = extra.content + "\n\n" + message
                providers.append("yahoo")
                timestamp_count += extra.timestamp_count
                market_state_count = max(market_state_count, extra.market_state_count)
            else:
                message += "\n\n" + extra.content
                warning = extra.content
    valuation = format_yahoo_market_snapshot_message(snapshot) if snapshot is not None else ""
    if valuation:
        message += "\n\n" + valuation
        providers.append("yahoo")
    return MarketResult(message, providers=tuple(dict.fromkeys(providers)), timestamp_count=timestamp_count,
                       market_state_count=market_state_count,
                       valuation_count=int(bool(valuation)), warning=warning)


async def _yahoo_quote_after_primary_failure(runtime, symbol: str, snapshot) -> MarketResult | None:
    if snapshot is not None and select_quote_row(
        symbol, None, snapshot, requested_session="latest", now=datetime.now().astimezone()
    ).price is not None:
        extended = yahoo_extended_hours_from_snapshot(snapshot)
        message = (format_yahoo_extended_hours_message(extended, regular_close=snapshot.regular_price)
                   if extended is not None else format_yahoo_current_session_quote_message(snapshot))
        if message:
            message += f"\n{YAHOO_PRIMARY_FALLBACK_MARKER}; using Yahoo's current session data."
            valuation = format_yahoo_market_snapshot_message(snapshot)
            return MarketResult(message + ("\n\n" + valuation if valuation else ""),
                providers=("yahoo",), timestamp_count=int(bool(snapshot.regular_timestamp)) + int(bool(extended)),
                market_state_count=int(bool(snapshot.market_state)), valuation_count=int(bool(valuation)))
    result, _ = await _extended_quote(runtime, symbol=symbol, regular_close=None)
    if result is not None and result.success:
        return MarketResult(result.content + f"\n{YAHOO_PRIMARY_FALLBACK_MARKER}; using Yahoo's current session data.",
                           providers=("yahoo",), timestamp_count=result.timestamp_count,
                           market_state_count=result.market_state_count)
    return result


async def _extended_quote(runtime, *, symbol: str, regular_close: float | None):
    if runtime.yahoo_finance_client is None:
        return None, None
    try:
        quote = await runtime.yahoo_finance_client.get_extended_hours_quote(symbol)
        if quote.symbol.upper() != symbol.upper() or not finite_number(quote.price) or quote.price <= 0:
            raise YahooFinanceDataError("Invalid extended-hours quote")
        snapshot = YahooMarketSnapshot(
            symbol=quote.symbol, currency=quote.currency, regular_price=quote.regular_price,
            regular_timestamp=quote.regular_timestamp, extended_price=quote.price,
            extended_timestamp=quote.timestamp, extended_session=quote.session,
        )
        if extended_row(symbol, snapshot, datetime.now().astimezone()) is None:
            raise YahooFinanceNoExtendedHoursError("No fresh extended quote")
        return MarketResult(format_yahoo_extended_hours_message(quote, regular_close=regular_close),
                           providers=("yahoo",), timestamp_count=1,
                           market_state_count=int(bool(quote.market_state))), quote.regular_price
    except YahooFinanceNoExtendedHoursError:
        return None, None
    except (YahooFinanceHTTPError, YahooFinanceDataError) as exc:
        return MarketResult(f"Yahoo Finance extended-hours fallback for `{symbol.upper()}` failed: {exc}",
                           "http_error"), None

def _should_search_symbol_matches(error_text: str) -> bool:
    normalized = error_text.strip().casefold()
    if not normalized:
        return False
    if any(
        marker in normalized
        for marker in (
            "api key",
            "unauthorized",
            "forbidden",
            "permission",
            "quota",
            "rate limit",
            "too many requests",
            "limit exceeded",
            "temporarily unavailable",
            "internal error",
            "service unavailable",
            "timeout",
            "timed out",
            "connection",
            "network",
        )
    ):
        return False
    return any(
        marker in normalized
        for marker in (
            "symbol",
            "instrument",
            "ticker",
            "not found",
            "unknown",
            "no data",
            "not available",
            "invalid",
        )
    )


def _should_try_extended_hours(is_market_open: bool | None) -> bool:
    if is_market_open is True:
        return False
    if is_market_open is False:
        return True
    now = datetime.now(ZoneInfo("America/New_York"))
    if now.weekday() >= 5:
        return True
    regular_open = time(9, 30)
    regular_close = time(16, 0)
    current_time = now.time()
    return not (regular_open <= current_time < regular_close)
