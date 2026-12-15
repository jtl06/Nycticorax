"""Typed single-symbol quote research and its pure evidence formatting. No provider I/O or clock reads."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from nycti.twelvedata.formatting import format_market_quote_message, format_symbol_suggestions_message
from nycti.twelvedata.models import (
    TwelveDataAPIKeyMissingError, TwelveDataDataError, TwelveDataQuote, TwelveDataSymbolMatch,
)
from nycti.yahoo.formatting import (
    format_yahoo_current_session_quote_message, format_yahoo_extended_hours_message,
    format_yahoo_market_snapshot_message,
)
from nycti.yahoo.models import YahooExtendedHoursQuote, YahooMarketSnapshot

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


@dataclass(frozen=True)
class QuoteResearch:
    """Provider observations for one symbol, already validated for identity and freshness.

    `snapshot` has stale extended-hours fields removed. `extended` is a fresh Yahoo extended-hours
    quote from either the snapshot or a separate lookup. `fallback` records how a failed primary
    quote was replaced: from the Yahoo snapshot (with valuation) or from the extended lookup alone.
    """

    symbol: str
    primary: TwelveDataQuote | None = None
    primary_error: Exception | None = None
    snapshot: YahooMarketSnapshot | None = None
    extended: YahooExtendedHoursQuote | None = None
    fallback: Literal["none", "snapshot", "extended"] = "none"
    suggestions: tuple[TwelveDataSymbolMatch, ...] = ()
    warnings: tuple[str, ...] = ()


def format_quote_evidence(research: QuoteResearch) -> MarketResult:
    if research.suggestions:
        return MarketResult(
            format_symbol_suggestions_message(research.symbol.upper(), list(research.suggestions)), "symbol_suggestions"
        )
    if research.primary is not None:
        return _primary_evidence(research.primary, research)
    if research.fallback == "snapshot" and research.snapshot is not None:
        return _snapshot_fallback_evidence(research.snapshot, research.extended)
    if research.fallback == "extended" and research.extended is not None:
        extended = research.extended
        return MarketResult(format_yahoo_extended_hours_message(extended, regular_close=None) + _fallback_note(),
                            providers=("yahoo",), timestamp_count=1, market_state_count=int(bool(extended.market_state)))
    # A failed Yahoo recovery is not reported here; the primary failure explains the missing quote.
    return _primary_failure(research.symbol.upper(), research.primary_error)


def _primary_evidence(primary: TwelveDataQuote, research: QuoteResearch) -> MarketResult:
    message = format_market_quote_message(primary)
    providers = ["twelvedata"]
    timestamp_count = int(bool(primary.datetime))
    market_state_count = int(bool(research.snapshot and research.snapshot.market_state))
    extended = research.extended
    if extended is not None:
        if (extended.regular_price is not None and primary.close is not None
                and abs(extended.regular_price - primary.close) >= 0.01):
            message = format_market_quote_message(primary, include_price_details=False)
            message += "\nProvider reconciliation: Yahoo's same-page regular and extended-hours prices override the conflicting Twelve Data price fields."
        message = format_yahoo_extended_hours_message(extended, regular_close=primary.close) + "\n\n" + message
        providers.append("yahoo")
        timestamp_count += 1
        market_state_count = max(market_state_count, int(bool(extended.market_state)))
    for warning in research.warnings:
        message += "\n\n" + warning
    valuation = format_yahoo_market_snapshot_message(research.snapshot) if research.snapshot is not None else ""
    if valuation:
        message += "\n\n" + valuation
        providers.append("yahoo")
    return MarketResult(message, providers=tuple(dict.fromkeys(providers)), timestamp_count=timestamp_count,
                        market_state_count=market_state_count, valuation_count=int(bool(valuation)),
                        warning=" | ".join(research.warnings))


def _snapshot_fallback_evidence(snapshot: YahooMarketSnapshot, extended: YahooExtendedHoursQuote | None) -> MarketResult:
    message = (format_yahoo_extended_hours_message(extended, regular_close=snapshot.regular_price)
               if extended is not None else format_yahoo_current_session_quote_message(snapshot))
    valuation = format_yahoo_market_snapshot_message(snapshot)
    return MarketResult(message + _fallback_note() + ("\n\n" + valuation if valuation else ""),
                        providers=("yahoo",),
                        timestamp_count=int(bool(snapshot.regular_timestamp)) + int(extended is not None),
                        market_state_count=int(bool(snapshot.market_state)), valuation_count=int(bool(valuation)))


def _fallback_note() -> str:
    return f"\n{YAHOO_PRIMARY_FALLBACK_MARKER}; using Yahoo's current session data."


def _primary_failure(symbol: str, error: Exception | None) -> MarketResult:
    if isinstance(error, TwelveDataAPIKeyMissingError):
        return MarketResult("Market quote failed because TWELVE_DATA_API_KEY is not configured.", "missing_key")
    if error is None or isinstance(error, TwelveDataDataError):
        return MarketResult(f"Market quote for `{symbol}` failed because the Twelve Data response was malformed.", "data_error")
    detail = str(error).strip()
    message = (f"Market quote for `{symbol}` failed: {detail}" if detail
               else f"Market quote for `{symbol}` failed because the Twelve Data request failed.")
    return MarketResult(message, "http_error")
