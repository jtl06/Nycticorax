from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, time
from zoneinfo import ZoneInfo

from nycti.chat.tools.history import HistoryResult, execute_history
from nycti.market_reports import _finite, select_quote_row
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


class MarketToolMixin:
    async def _execute_annual_performance_tool(self, *, symbols: list[str], start_year: int) -> list[MarketResult]:
        if self.yahoo_finance_client is None:
            return [MarketResult("Annual performance failed because the Yahoo Finance client is not configured.", "missing_key")]

        async def fetch_one(symbol):
            try:
                performance = await self.yahoo_finance_client.get_annual_performance(symbol, start_year=start_year)
                return MarketResult(format_annual_performance(performance), providers=("yahoo",))
            except YahooFinanceHTTPError as exc:
                return MarketResult(f"Annual performance for `{symbol}` failed: {str(exc).strip() or 'Yahoo request failed.'}", "http_error")
            except YahooFinanceDataError:
                return MarketResult(f"Annual performance for `{symbol}` failed because Yahoo returned malformed history.", "data_error")
        return await asyncio.gather(*(fetch_one(symbol) for symbol in symbols))

    async def _execute_stock_quote_tool(self, *, symbols: list[str]) -> list[MarketResult]:
        return await asyncio.gather(*(self._execute_single_stock_quote_tool(symbol=symbol) for symbol in symbols))

    async def _execute_single_stock_quote_tool(self, *, symbol: str) -> MarketResult:
        primary, snapshot = await asyncio.gather(
            self.market_data_client.get_market_quote(symbol), self._get_yahoo_market_snapshot(symbol),
            return_exceptions=True,
        )
        if isinstance(primary, BaseException) and not isinstance(primary, Exception):
            raise primary
        if isinstance(snapshot, BaseException):
            raise snapshot
        if isinstance(primary, TwelveDataHTTPError) and self._should_search_symbol_matches(str(primary)):
            try:
                matches = await self.market_data_client.search_symbols(symbol)
            except (TwelveDataAPIKeyMissingError, TwelveDataHTTPError, TwelveDataDataError):
                matches = []
            if matches:
                return MarketResult(format_symbol_suggestions_message(symbol.upper(), matches), "symbol_suggestions")
        if not isinstance(primary, (TwelveDataQuote, TwelveDataAPIKeyMissingError, TwelveDataHTTPError, TwelveDataDataError)):
            if isinstance(primary, Exception):
                raise primary
            primary = TwelveDataDataError("Malformed primary quote")
        if isinstance(primary, TwelveDataQuote) and (
            primary.symbol.upper() != symbol.upper() or not _finite(primary.close) or primary.close <= 0
        ):
            primary = TwelveDataDataError("Mismatched symbol or invalid price")
        if not isinstance(primary, TwelveDataQuote):
            fallback = await self._yahoo_quote_after_primary_failure(symbol, snapshot)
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
                extra, regular_close = await self._execute_yahoo_extended_hours_quote_tool(symbol=symbol, regular_close=primary.close)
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

    async def _get_yahoo_market_snapshot(self, symbol: str) -> YahooMarketSnapshot | None:
        getter = getattr(self.yahoo_finance_client, "get_market_snapshot", None)
        if not callable(getter):
            return None
        try:
            snapshot = await getter(symbol)
            if not isinstance(snapshot, YahooMarketSnapshot) or snapshot.symbol.upper() != symbol.upper():
                return None
            # Share the report layer's freshness and same-provider extended-price checks.
            row = select_quote_row(symbol, None, snapshot, requested_session="latest", now=datetime.now().astimezone())
            if row.session not in {"premarket", "after-hours", "overnight"}:
                snapshot = replace(snapshot, extended_price=None, extended_timestamp=None, extended_session=None)
            return snapshot
        except (YahooFinanceHTTPError, YahooFinanceDataError):
            return None

    async def _yahoo_quote_after_primary_failure(self, symbol: str, snapshot) -> MarketResult | None:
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
        result, _ = await self._execute_yahoo_extended_hours_quote_tool(symbol=symbol, regular_close=None)
        if result is not None and result.success:
            return MarketResult(result.content + f"\n{YAHOO_PRIMARY_FALLBACK_MARKER}; using Yahoo's current session data.",
                               providers=("yahoo",), timestamp_count=result.timestamp_count,
                               market_state_count=result.market_state_count)
        return result

    async def _execute_yahoo_extended_hours_quote_tool(self, *, symbol: str, regular_close: float | None):
        if self.yahoo_finance_client is None:
            return None, None
        try:
            quote = await self.yahoo_finance_client.get_extended_hours_quote(symbol)
            if quote.symbol.upper() != symbol.upper() or not _finite(quote.price) or quote.price <= 0:
                raise YahooFinanceDataError("Invalid extended-hours quote")
            snapshot = YahooMarketSnapshot(
                symbol=quote.symbol, currency=quote.currency, regular_price=quote.regular_price,
                regular_timestamp=quote.regular_timestamp, extended_price=quote.price,
                extended_timestamp=quote.timestamp, extended_session=quote.session,
            )
            selected = select_quote_row(symbol, None, snapshot, requested_session="latest",
                                        now=datetime.now().astimezone())
            if selected.session not in {"premarket", "after-hours", "overnight"}:
                raise YahooFinanceNoExtendedHoursError("No fresh extended quote")
            return MarketResult(format_yahoo_extended_hours_message(quote, regular_close=regular_close),
                               providers=("yahoo",), timestamp_count=1,
                               market_state_count=int(bool(quote.market_state))), quote.regular_price
        except YahooFinanceNoExtendedHoursError:
            return None, None
        except (YahooFinanceHTTPError, YahooFinanceDataError) as exc:
            return MarketResult(f"Yahoo Finance extended-hours fallback for `{symbol.upper()}` failed: {exc}",
                               "http_error"), None

    async def _execute_price_history_tool(self, *, symbol: str, mode: str, interval: str, outputsize: int,
                                         start_date: str | None, end_date: str | None) -> HistoryResult:
        return await execute_history(self, symbol=symbol, mode=mode, interval=interval,
                                     outputsize=outputsize, start_date=start_date, end_date=end_date)

    @staticmethod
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
