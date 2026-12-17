"""Render the same recorded market values for chat or source-rich model evidence."""
from dataclasses import dataclass, replace
from functools import cached_property

from nycti.market_models import SESSION_LABELS, MarketAnalysis, MarketReport, QuoteRow, finite_number

DISPLAY_SESSIONS = {"after-hours": "AH", "overnight": "overnight market", "last regular": "close"}


@dataclass(frozen=True)
class MarketReceipt:
    """Authoritative result and requested presentation, never reconstructed from model output."""

    report: MarketReport | MarketAnalysis
    display: str = "text"

    @property
    def symbols(self) -> tuple[str, ...]:
        return tuple(row.symbol for row in self.report.rows)

    def compared_to(self, previous: dict) -> "MarketReceipt":
        """Compare like-for-like prints, never another user's watchlist or a different session."""
        if not isinstance(self.report, MarketReport) or previous.get("view", "quotes") != "quotes":
            return self
        rows = previous.get("rows")
        if not isinstance(rows, list):
            return self
        prior = {r["symbol"]: r for r in rows if isinstance(r, dict) and isinstance(r.get("symbol"), str)}

        def compare(row: QuoteRow) -> QuoteRow:
            old = prior.get(row.symbol, {})
            price = old.get("price")
            if (not finite_number(price) or price <= 0 or not finite_number(row.price) or row.price <= 0
                    or not row.currency or row.currency == "currency unknown" or row.currency != old.get("currency")
                    or not row.session or row.session != old.get("session")):
                return row
            return replace(row, prior_price=price)

        return replace(self, report=replace(self.report, rows=tuple(compare(r) for r in self.report.rows)))

    @cached_property
    def text(self) -> str:
        """One fallback for the CLI, Discord and diagnostics, never model output."""
        return render_market_report(self.report)


def render_quote(row: QuoteRow, *, include_timestamps: bool = False) -> str:
    if row.price is None:
        return f"- {row.symbol}: unavailable ({row.unavailable or 'no usable quote'})."
    move = row.percent or 0
    direction = "\U0001f7e2" if move > 0 else "\U0001f534" if move < 0 else "\u26aa"
    basis = row.basis if include_timestamps else row.basis.replace("regular close", "close")
    if finite_number(row.reference_price) and row.reference_price > 0:
        reference = f"{row.reference_price:,.2f}"
        reference = f"${reference}" if row.currency == "USD" else f"{row.currency} {reference}".strip()
        basis = f"{basis} {reference}"
    change = f"{row.percent:+.2f}% {basis}" if row.percent is not None else "change unavailable"
    price = f"{row.currency} {row.price:,.2f}".strip()
    if include_timestamps:
        return f"- {direction} {row.symbol}: {price} | {change} | {row.session} | {row.timestamp} ({row.source})"
    if row.currency == "USD":
        price = f"${row.price:,.2f}"
    session = DISPLAY_SESSIONS.get(row.session, row.session)
    delta = f" | {row.since_check:+.2f}% since last check" if row.since_check is not None else ""
    return f"- {direction} {row.symbol}: {price} | {change} | {session}{delta}"


def render_market_report(report: MarketReport | MarketAnalysis, *, include_timestamps: bool = False) -> str:
    if isinstance(report, MarketAnalysis):
        return _render_analysis(report, include_timestamps=include_timestamps)
    label = SESSION_LABELS.get(report.requested_session, "latest available")
    header = f"Quotes ({label}):" if include_timestamps else "Quotes:"
    return header + "\n" + "\n".join(render_quote(row, include_timestamps=include_timestamps) for row in report.rows)


def _render_analysis(report: MarketAnalysis, *, include_timestamps: bool = False) -> str:
    if report.view == "valuation":
        # No implicit FX conversion or claim that this basket covers the whole market.
        lines = ["Market caps (requested basket; ranked within each currency):"]
        ranked = sorted(report.rows, key=lambda row: (row.currency, -(row.market_cap or 0)))
        for row in ranked:
            if row.market_cap is None:
                lines.append(f"- {row.symbol}: unavailable.")
                continue
            scale, unit = (1e12, "T") if row.market_cap >= 1e12 else (1e9, "B")
            debug = f" | {row.timestamp} ({row.source})" if include_timestamps else ""
            lines.append(f"- {row.symbol}: {row.currency} {row.market_cap / scale:,.2f}{unit}{debug}")
        return "\n".join(lines)
    label = "Price returns" if report.view == "performance" else "Close vs range high"
    lines = [f"{label} ({report.period}; daily candles, not total returns):"]
    for row in report.rows:
        if row.percent is None:
            lines.append(f"- {row.symbol}: unavailable ({row.unavailable}).")
            continue
        basis = "close" if report.view == "performance" else "range high"
        peak_date = f" ({row.reference_date})" if report.view == "drawdown" else ""
        lines.append(f"- {row.symbol}: {row.percent:+.2f}% | {row.currency} {row.price:,.2f} "
                     f"vs {basis} {row.reference_price:,.2f}{peak_date} | {row.start_date} to {row.end_date}"
                     f" | {row.adjustment}" + (f" ({row.source})" if include_timestamps else ""))
    return "\n".join(lines)
