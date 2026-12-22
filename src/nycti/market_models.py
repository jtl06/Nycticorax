"""Immutable market values shared by research, reports, receipts and images."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import ClassVar, TypeGuard

SESSION_LABELS = {"pre": "premarket", "post": "after-hours", "overnight": "overnight", "regular": "regular"}


def finite_number(value: object) -> TypeGuard[float | int]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def price_change(price: float, base: float | None, supplied: float | None = None) -> float | None:
    if finite_number(base) and base > 0:
        calculated = (price / base - 1) * 100
        return calculated if finite_number(calculated) else None
    return supplied if finite_number(supplied) else None


@dataclass(frozen=True)
class MarketResult:
    """One symbol's evidence and verified coverage, including failed lookups."""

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
class QuoteRow:
    symbol: str
    price: float | None = None
    currency: str = ""
    percent: float | None = None
    session: str = ""
    basis: str = ""
    timestamp: str = ""
    source: str = ""
    unavailable: str = ""
    reference_price: float | None = None
    regular_price: float | None = None
    regular_percent: float | None = None
    extended_price: float | None = None
    extended_percent: float | None = None
    extended_session: str = ""
    prior_price: float | None = None  # Selected session in the report that was refreshed.

    @property
    def since_check(self) -> float | None:
        return price_change(self.price, self.prior_price) if self.price is not None else None


@dataclass(frozen=True)
class MarketReport:
    view: ClassVar[str] = "quotes"
    period: ClassVar[str] = ""
    rows: tuple[QuoteRow, ...]
    requested_session: str

    @property
    def success_count(self) -> int:
        return sum(row.price is not None for row in self.rows)


@dataclass(frozen=True)
class EarningsRow:
    symbol: str
    period: str
    basis: str
    eps: str
    revenue: str
    expected_eps: str
    expected_revenue: str
    guidance: str
    released: str
    ah_percent: float | None
    source: str


@dataclass(frozen=True)
class EarningsReport:
    view: ClassVar[str] = "earnings"
    requested_session: ClassVar[str] = "post"
    period: ClassVar[str] = ""
    rows: tuple[EarningsRow]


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
    relative_pp: dict[str, float | None] | None = None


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
