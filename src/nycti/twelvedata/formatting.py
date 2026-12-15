from __future__ import annotations

from datetime import datetime, time

from nycti.twelvedata.models import (
    TwelveDataPriceExtrema,
    TwelveDataQuote,
    TwelveDataSymbolMatch,
    TwelveDataTimeSeries,
)


def _details(label: str, *parts: str | None) -> list[str]:
    present = [part for part in parts if part]
    return [f"{label}{' | '.join(present)}"] if present else []


def _title(item: TwelveDataQuote | TwelveDataTimeSeries | TwelveDataPriceExtrema, kind: str) -> str:
    return f"{kind} for: {item.name or item.symbol} ({item.symbol})"


def format_market_quote_message(quote: TwelveDataQuote, *, include_price_details: bool = True) -> str:
    lines = [_title(quote, "Twelve Data market quote")]
    if quote.name and quote.exchange:
        lines.append(
            "Current provider identity: "
            f"{quote.symbol} resolves to {quote.name} on {quote.exchange}; "
            "prefer this dated listing metadata over older symbol information."
        )
    lines += _details("Instrument: ", quote.instrument_type, quote.exchange)
    if not include_price_details:
        return "\n".join(lines)
    if quote.close is None:
        return "\n".join([*lines, "No latest price was available."])
    lines.append(f"Last price: {quote.currency + ' ' if quote.currency else ''}{quote.close:.4f}")
    if quote.datetime:
        lines += [f"Quote time: {quote.datetime}", *filter(None, [_format_us_regular_session_timing(quote)])]
    if quote.change is not None:
        change_parts = [f"{quote.change:+.4f}"]
        if quote.percent_change is not None:
            change_parts.append(f"({quote.percent_change:+.2f}%)")
        if quote.previous_close is not None:
            change_parts.append(f"vs prev close {quote.previous_close:.4f}")
        lines.append("Change: " + " ".join(change_parts))
    if quote.open is not None and quote.high is not None and quote.low is not None:
        lines.append(f"Day range: open {quote.open:.4f} | high {quote.high:.4f} | low {quote.low:.4f}")
    if quote.volume is not None:
        lines.append(f"Volume: {quote.volume:,}")
    if quote.is_market_open is not None:
        lines.append(f"Market open: {'yes' if quote.is_market_open else 'no'}")
    return "\n".join(lines)


def format_symbol_suggestions_message(symbol: str, matches: list[TwelveDataSymbolMatch]) -> str:
    lines = [
        f"Twelve Data could not quote `{symbol}` directly. It may need a different exchange-specific or provider-specific symbol."
    ]
    lines += ["Closest matches:"] if matches else []
    lines += [f"- `{match.symbol}`" + "".join(_details(": ", match.instrument_name, match.instrument_type,
                                                      match.exchange, match.country)) for match in matches[:3]]
    return "\n".join(lines)


def format_price_history_message(series: TwelveDataTimeSeries) -> str:
    lines = [_title(series, f"{series.provider} price history"), f"Adjustment basis: {series.adjustment}",
             *_details("Series: ", series.interval, series.instrument_type, series.exchange)]
    if series.currency:
        lines.append(f"Currency: {series.currency}")
    if not series.values:
        lines.append("No historical price data was available.")
        return "\n".join(lines)
    lines += [f"Returned candles: {len(series.values)}",
              f"Time range: {series.values[-1].datetime} -> {series.values[0].datetime}", "Recent candles:"]
    displayed = series.values if len(series.values) <= 6 else [*series.values[:5], series.values[-1]]
    if len(series.values) > 6:
        lines.append("Intermediate candles omitted; includes the oldest returned comparison date.")
    for point in displayed:
        parts = [f"close {point.close:.4f}" if point.close is not None else "close n/a",
                 *_labelled_prices(point, ("open", "high", "low"))]
        if point.volume is not None:
            parts.append(f"volume {point.volume:,}")
        lines.append(f"- {point.datetime}: " + " | ".join(parts))
    return "\n".join(lines)


def format_price_extrema_message(summary: TwelveDataPriceExtrema) -> str:
    currency_prefix = f"{summary.currency} " if summary.currency else ""
    lines = [
        _title(summary, f"{summary.provider} price history"),
        f"Mode: compact extrema | daily | {summary.adjustment}",
        *_details("Instrument: ", summary.instrument_type, summary.exchange),
        f"Coverage: {summary.coverage_start} -> {summary.coverage_end}",
        f"Daily candles processed: {summary.candle_count:,}",
        "Full requested/provider range scanned: " + ("yes" if summary.coverage_complete else "no"),
        *(f"{label}: {currency_prefix}{getattr(point, field):.4f} on {point.datetime}" for label, point, field in (
            ("Highest intraday", summary.highest_intraday, "high"),
            ("Highest daily close", summary.highest_close, "close"),
            ("Lowest intraday", summary.lowest_intraday, "low"),
            ("Latest history close", summary.latest, "close"),
        )),
        f"Processor: {summary.provider_request_count} provider request(s); raw candles were not sent to the model.",
    ]
    if not summary.coverage_complete:
        lines.append("Coverage warning: extrema are exact only for the displayed range; do not call them all-time.")
    return "\n".join(lines)


_US_EXCHANGES = frozenset({
    "AMEX", "BATS", "CBOE", "NASDAQ", "NASDAQCM", "NASDAQGM", "NASDAQGS", "NYSE", "NYSEAMERICAN", "NYSEARCA",
})


def _labelled_prices(point: object, labels: tuple[str, ...]) -> list[str]:
    return [f"{label} {value:.4f}" for label in labels if (value := getattr(point, label)) is not None]


def _format_us_regular_session_timing(quote: TwelveDataQuote) -> str | None:
    """Render provider-clock timing so the model never has to infer session age."""

    exchange = (quote.exchange or "").replace(" ", "").upper()
    if quote.is_market_open is not True or exchange not in _US_EXCHANGES or not quote.datetime:
        return None
    try:
        quote_time = datetime.fromisoformat(quote.datetime).time()
    except ValueError:
        return None
    regular_open = time(9, 30)
    regular_close = time(16, 0)
    if not regular_open <= quote_time < regular_close:
        return None
    elapsed_minutes = quote_time.hour * 60 + quote_time.minute - (9 * 60 + 30)
    hours, minutes = divmod(elapsed_minutes, 60)
    return (
        f"US regular-session timing: {quote_time.strftime('%H:%M')} ET; "
        f"elapsed since 09:30 ET: {hours}h {minutes:02d}m"
    )
