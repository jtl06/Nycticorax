from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from nycti.yahoo.models import YahooExtendedHoursQuote, YahooMarketSnapshot


Quote = YahooExtendedHoursQuote | YahooMarketSnapshot
# Identity and regular-session fields shared by snapshots and extended-hours quotes.
_SHARED_FIELDS = (
    "symbol", "currency", "exchange_name", "timezone_name", "market_state", "regular_price",
    "regular_previous_close", "regular_change", "regular_percent_change", "regular_timestamp",
)


def _header(kind: str, quote: Quote) -> str:
    return f"Yahoo Finance {kind} for: " + " | ".join(part for part in (quote.symbol, quote.exchange_name) if part)


def _prefix(quote: Quote) -> str:
    return f"{quote.currency} " if quote.currency else ""


def _regular_parts(quote: Quote) -> str:
    parts = [f"{_prefix(quote)}{quote.regular_price:.4f}"]
    if quote.regular_change is not None:
        parts.append(f"{quote.regular_change:+.4f}")
    if quote.regular_percent_change is not None:
        parts.append(f"({quote.regular_percent_change:+.2f}%)")
    if quote.regular_previous_close is not None:
        parts.append(f"vs prev close {quote.regular_previous_close:.4f}")
    return " ".join(parts)


def format_yahoo_current_session_quote_message(snapshot: YahooMarketSnapshot) -> str:
    if snapshot.regular_price is None:
        return ""
    lines = [_header("current-session fallback", snapshot), "Regular-session price: " + _regular_parts(snapshot)]
    if snapshot.regular_timestamp is not None:
        lines.append(f"Quote time: {_format_timestamp(snapshot.regular_timestamp, snapshot.timezone_name)}")
    if snapshot.market_state:
        lines.append(f"Yahoo market state: {snapshot.market_state}")
    return "\n".join(lines)


def format_yahoo_extended_hours_message(quote: YahooExtendedHoursQuote, *, regular_close: float | None) -> str:
    session_label = {"pre": "Pre-market", "overnight": "Overnight"}.get(quote.session, "After-hours")
    lines = [
        _header("extended-hours fallback", quote),
        f"{session_label} price: {_prefix(quote)}{quote.price:.4f}",
        f"Quote time: {_format_timestamp(quote.timestamp, quote.timezone_name)}",
    ]
    if quote.regular_price is not None:
        lines.append("Regular close (Yahoo): " + _regular_parts(quote))
    effective_regular_close = quote.regular_price or regular_close
    if effective_regular_close is not None:
        change = quote.price - effective_regular_close
        parts = [f"{change:+.4f}"]
        if effective_regular_close:
            parts.append(f"({change / effective_regular_close * 100:+.2f}%)")
        source = "Yahoo regular close" if quote.regular_price is not None else "Twelve Data close"
        parts.append(f"vs {source} {effective_regular_close:.4f}")
        lines.append("Extended-hours change: " + " ".join(parts))
    if quote.regular_price is not None and regular_close is not None and abs(quote.regular_price - regular_close) >= 0.01:
        lines.append(
            f"Provider conflict: Twelve Data close {regular_close:.4f} differs from "
            f"Yahoo regular close {quote.regular_price:.4f}; prefer Yahoo for this session."
        )
    if quote.market_state:
        lines.append(f"Yahoo market state: {quote.market_state}")
    return "\n".join(lines)


def format_yahoo_market_snapshot_message(snapshot: YahooMarketSnapshot) -> str:
    shares, implied = snapshot.shares_outstanding, snapshot.implied_shares_outstanding
    if snapshot.market_cap is None and shares is None and implied is None:
        return ""
    lines = [_header("public-company valuation", snapshot)]
    if snapshot.market_cap is not None:
        lines.append(f"Market cap (regular-price basis): {_prefix(snapshot)}{_format_compact_number(snapshot.market_cap)}")
    if shares is not None:
        lines.append(f"Shares outstanding: {_format_compact_number(shares)}")
    if implied is not None and implied != shares:
        lines.append(f"Implied shares outstanding: {_format_compact_number(implied)}")
    if snapshot.regular_timestamp is not None:
        lines.append(f"Valuation quote time: {_format_timestamp(snapshot.regular_timestamp, snapshot.timezone_name)}")
    return "\n".join(lines)


def yahoo_extended_hours_from_snapshot(snapshot: YahooMarketSnapshot) -> YahooExtendedHoursQuote | None:
    if snapshot.extended_price is None or snapshot.extended_timestamp is None or snapshot.extended_session is None:
        return None
    return YahooExtendedHoursQuote(
        price=snapshot.extended_price, timestamp=snapshot.extended_timestamp, session=snapshot.extended_session,
        **{name: getattr(snapshot, name) for name in _SHARED_FIELDS},
    )


def _format_timestamp(timestamp: int, timezone_name: str | None) -> str:
    tz: timezone | ZoneInfo = timezone.utc
    try:
        tz = ZoneInfo(timezone_name) if timezone_name else tz
    except ZoneInfoNotFoundError:
        pass
    return datetime.fromtimestamp(timestamp, tz=tz).strftime("%Y-%m-%d %H:%M:%S %Z").strip()


def _format_compact_number(value: float) -> str:
    for divisor, suffix in ((1_000_000_000_000, "T"), (1_000_000_000, "B"), (1_000_000, "M")):
        if abs(value) >= divisor:
            return f"{value / divisor:.4f}{suffix}"
    return f"{value:,.0f}"
