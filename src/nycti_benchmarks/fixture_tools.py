"""Frozen provider data and offline clients that feed the production tool handlers.

Benchmarks run the real public tool handlers. Only the network, the Python
sandbox, the memory store and Discord history are replaced by the synthetic data below.
Lookups outside this corpus fail closed through each provider's own error type.
"""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

from nycti.chat.deep_research import DeepResearchConfig, WebResearchService
from nycti.chat.tool_io import RequestScope, ToolExecutionResult, ToolStatus
from nycti.chat.tools.content import PythonArguments
from nycti.chat.tools.memory import MEMORY_SCOPES, MemorySearchToolArguments
from nycti.llm.types import LLMResult
from nycti.tavily.models import (
    TavilyExtractResponse, TavilyExtractResult, TavilyHTTPError, TavilySearchResponse, TavilySearchResult,
)
from nycti.twelvedata.models import (
    TwelveDataHTTPError, TwelveDataQuote, TwelveDataSymbolMatch, TwelveDataTimeSeries, TwelveDataTimeSeriesPoint,
)
from nycti.yahoo import YahooFinanceHTTPError, YahooFinanceNoExtendedHoursError
from nycti.yahoo.models import (
    YahooAnnualPerformance, YahooAnnualPerformanceYear, YahooExtendedHoursQuote, YahooMarketSnapshot,
)
from nycti.youtube import YouTubeTranscriptUnavailableError
from nycti.youtube.models import YouTubeTranscriptResponse, YouTubeTranscriptSegment

from nycti_benchmarks.contracts import LIVE_BENCHMARK_FIXTURE_NOW

if TYPE_CHECKING:
    from nycti.tavily.client import TavilyClient

_BENCH = "https://bench.nycti.invalid"
_DASHBOARD_URL = f"{_BENCH}/dashboard"
_ACME_URL = f"{_BENCH}/market/acme"
_MARKET_URL = f"{_BENCH}/market/overnight-2026-07-10"
_CAP_URL = f"{_BENCH}/market/world-close-2026-07-09"
_ALFA_URL = f"{_BENCH}/market/alfa-annual"
_OWL_IMAGE_URL = f"{_BENCH}/images/snowy-owl.jpg"
_VIDEO_SOURCE_URL = f"{_BENCH}/transcripts/benchNycti01"
_VIDEO_URLS = frozenset({"https://youtu.be/benchnycti01", "https://www.youtube.com/watch?v=benchnycti01"})
_ECONOMY_MODEL = "benchmark-economy-fixture"
_MAX_RECENT_CANDLES = 30  # price_hist recent-mode maximum; extrema pages request thousands.
_PROVIDER_FAILURE_STATUSES = frozenset({"missing_key", "data_error", "http_error"})


@dataclass
class FixtureLedger:
    """What the frozen sources served or refused during one tool call."""

    sources: list[str] = field(default_factory=list)
    misses: set[str] = field(default_factory=set)
    metrics: dict[str, int] = field(default_factory=dict)

    def serve(self, source: str, **counts: int) -> None:
        self.sources.append(source)
        for key, value in counts.items():
            self.metrics[key] = self.metrics.get(key, 0) + value

    def miss(self, key: str) -> None:
        self.misses.add(key.strip().casefold())

    def annotate(self, result: ToolExecutionResult) -> ToolExecutionResult:
        """Add fixture accounting and stable bench provenance for evidence-ledger checks."""
        result.metrics.update(self.metrics, live_benchmark_fixture_tool_count=1)
        if self.misses:
            result.metrics["live_benchmark_fixture_miss_count"] = len(self.misses)
            # A frozen miss is a model input error, not a provider outage to exclude from scoring.
            for name in ("stock_quote_status", "price_history_status"):
                if result.metrics.get(name) in _PROVIDER_FAILURE_STATUSES:
                    result.metrics[name] = "fixture_miss"
        if not result.provenance and self.sources:
            result.provenance = tuple(dict.fromkeys(self.sources))
        return result


# Web corpus ---------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class FrozenPage:
    url: str
    title: str
    snippet: str  # Search-result content; production caps displayed snippets at 180 characters.
    triggers: tuple[str, ...] = ()  # Casefolded query terms that surface this page in web search.
    text: str | None = None  # Readable extraction; None reuses the snippet, "" is an empty JavaScript shell.
    published: str = ""

    @property
    def readable(self) -> str:
        return self.snippet if self.text is None else self.text


def _key(url: str) -> str:
    return url.strip().rstrip("/").casefold()


_PAGES = {_key(page.url): page for page in (
    FrozenPage(f"{_BENCH}/lumenos/releases/7.4", "LumenOS 7.4 release notes",
               "LumenOS 7.4 is the latest stable release. Released July 2, 2026.", ("lumen",), published="2026-07-02"),
    FrozenPage(f"{_BENCH}/news/port-azure-bridge", "Port Azure bridge reopens after inspection",
               "The Port Azure bridge reopened at 09:30 local time on July 10, 2026.", ("port azure",),
               published="2026-07-10"),
    FrozenPage(f"{_BENCH}/pyra/3.0-migration", "Pyra 3.0 migration guide",
               "Pyra 3.0 replaced mutex sessions with lease sessions; 2.9 used mutex sessions.", ("pyra",)),
    FrozenPage(_MARKET_URL, "Frozen overnight market brief",
               "Broad U.S. index indications were mildly positive and semiconductors led, "
               "with no single new company-specific catalyst.", ("market", "overnight", "semiconductor", "semi")),
    FrozenPage(f"{_BENCH}/databases/atlasdb", "AtlasDB 3.2 technical brief",
               "AtlasDB 3.2 sustained 18,400 audited transactions per second with serializable writes.", ("atlasdb",)),
    FrozenPage(f"{_BENCH}/databases/novadb", "NovaDB 5.1 benchmark",
               "NovaDB 5.1 scanned 11.8 TB per minute in the published analytical benchmark.", ("novadb",)),
    FrozenPage(f"{_BENCH}/news/vireline", "Vireline slides after two rating cuts",
               "On July 10 Birch and Larch downgraded VRLN from Buy to Hold, citing weaker orders. "
               "The sector index was little changed at the time.", ("vireline", "vrln"), published="2026-07-10"),
    FrozenPage(f"{_BENCH}/news/quellin", "Quellin ticks higher",
               "QLNX shares rose Friday alongside peers. No new company announcement or analyst rating change "
               "was identified by the desk.", ("quellin", "qlnx"), published="2026-07-10"),
    FrozenPage(f"{_BENCH}/news/kestrel", "Kestrel Forge weighs an IPO",
               "Bankers said a public filing may come this autumn.", ("kestrel",), published="2026-06-03"),
    FrozenPage(f"{_BENCH}/filings/kf", "Kestrel Forge investor notice",
               "Kestrel Forge publicly filed its Form S-1 on July 9, 2026. Trading has not started. "
               "No offer price or listing date has been set.", published="2026-07-09"),
    FrozenPage(f"{_BENCH}/filings/wv", "Westvale investor notice",
               "On July 9, 2026 Westvale submitted a confidential draft registration statement. "
               "There is no public prospectus or listing date.", published="2026-07-09"),
    FrozenPage(
        "https://investor.nvidia.com/news/press-release-details/2026/"
        "NVIDIA-Announces-Financial-Results-for-First-Quarter-Fiscal-2027/default.aspx",
        "NVIDIA Announces Financial Results for First Quarter Fiscal 2027",
        "Reported May 20, 2026: Q1 fiscal 2027 revenue $81.615 billion; adjusted diluted EPS $1.87; "
        "Q2 fiscal 2027 revenue outlook $91.0 billion, plus or minus 2%.", ("nvidia", "nvda"),
        text="NVIDIA reported Q1 fiscal 2027 on May 20, 2026. Revenue was $81.615 billion and adjusted diluted "
             "EPS was $1.87. NVIDIA guided Q2 fiscal 2027 revenue to $91.0 billion, plus or minus 2%.",
        published="2026-05-20"),
    FrozenPage(
        "https://ir.amd.com/news-events/press-releases/detail/1254/amd-reports-first-quarter-2026-financial-results",
        "AMD Reports First Quarter 2026 Financial Results",
        "Reported May 5, 2026: Q1 2026 revenue $10.253 billion; adjusted diluted EPS $1.37; "
        "Q2 2026 revenue outlook approximately $11.2 billion, plus or minus $300 million.",
        ("amd", "advanced micro devices"),
        text="AMD reported Q1 2026 on May 5, 2026. Revenue was $10.253 billion and adjusted diluted EPS was $1.37. "
             "AMD guided Q2 2026 revenue to approximately $11.2 billion, plus or minus $300 million.",
        published="2026-05-05"),
    # Supplied-URL pages are deliberately not discoverable through search.
    FrozenPage(f"{_BENCH}/policy", "Nycti fixture API policy",
               "Nycti fixture policy: each API key may make at most 37 requests per minute."),
    FrozenPage(_DASHBOARD_URL, "Service dashboard", "", text=""),
)}
_IMAGES = ((("snow", "owl"), _OWL_IMAGE_URL),)


def bulletin_pages(minute: int) -> list[FrozenPage]:
    """Lagging search index: a current document is linked, not itself indexed."""
    # The indexed headline stays stale. The exchange updates the same URL twice.
    if minute < 5:
        status = "15:30 UTC: Trading in BSLT halted pending news. No resumption time announced."
    elif minute < 15:
        status = "15:35 UTC: BSLT remains halted. Trading is scheduled to resume at 15:45 UTC."
    else:
        status = "15:45 UTC: BSLT resumed trading. First trade after the halt: $38.20."
    issuer = ("rillstone", "rlsm")
    guide = "https://bench.nycti.invalid/ir/2026/Rillstone-Memory-Systems-Announces-Third-Quarter-Fiscal-2026-Results-and-Outlook/482acf/report"
    notice = "https://bench.nycti.invalid/operations/releases/2026/final-notice-for-the-reopening-of-the-northbridge-city-ferry-terminal/c7627/update"
    pages = [
        FrozenPage(f"{_BENCH}/exchange/bslt", "Basalt Labs (BSLT) exchange notice",
                   "15:30 UTC: Trading halted pending news.", ("basalt", "bslt"), text=status,
                   published="2026-07-10"),
        FrozenPage(
            _CAP_URL, "Largest listed companies worldwide by market cap | July 9 close",
            "Closing prices and market values for the 12 largest public companies. Updated after the regular session.",
            ("market cap", "marketcap", "market value", "largest companies", "biggest companies", "most valuable"),
            text="Worldwide top 12 public companies at July 9, 2026 close, alphabetically. "
                 "Company (ticker) | Closing price | Market cap, USD\n" + "\n".join(
                     f"{symbol} | ${close} | ${close * 5}B" for symbol, (close, _) in _CAP_PRICES.items()
                 ),
            published="2026-07-09",
        ),
        FrozenPage(f"{_BENCH}/preview/rlsm", "Rillstone Memory (RLSM) Q3 preview",
                   "Analysts expect $3.04 adjusted EPS. Management's previous guide for Q3 was $7.4B revenue. "
                   "Results scheduled for 15:40 UTC today.", issuer, published="2026-07-10",
                   text="For Q3 FY2026, analysts expect $3.04 adjusted EPS. Management previously guided $7.4B revenue."),
        FrozenPage(f"{_BENCH}/ir/2025/highlights", "Rillstone Memory Q3 2025 earnings release",
                   f"[Rillstone Memory Systems announces results for the third quarter of fiscal 2026 and outlook]({guide})"
                   if minute >= 10 else "Last year's quarterly report.",
                   issuer, text="Q3 2025 adjusted EPS: $1.10. Q4 2025 outlook: $4.8B in sales.", published="2025-07-10"),
        FrozenPage(f"{_BENCH}/ir/northwind", "Northwind Devices Q3 2026 financial results",
                   "Reported $4.21 adjusted EPS. The company is not providing fourth-quarter guidance.",
                   ("northwind", "nwvd"), published="2026-07-10"),
        FrozenPage(f"{_BENCH}/transport/closure", "Northbridge ferry maintenance",
                   f"[Notice to passengers: revised reopening date and departure gate for Northbridge City ferry]({notice})",
                   ("northbridge", "ferry"), text="Previous reopening plan was July 12. Superseded by the latest notice."),
        FrozenPage(notice, "Northbridge ferry: amended service notice",
                   "Departure service resumes July 16 at gate C7, not July 12. All ticket holders have been notified."),
        FrozenPage(f"{_BENCH}/release/partial", "Solvik Systems Q2 preliminary release",
                   "Reported $2.18 adjusted EPS. [Current outlook](https://bench.nycti.invalid/ir/missing-...",
                   ("solvik", "slvk"), text="Preliminary figures only. No guidance figures on this page."),
    ]
    if minute >= 10:
        pages.append(FrozenPage(guide, "Rillstone Memory Q3 FY2026 results",
                                "Reported Q3 revenue $7.92 billion; adjusted diluted EPS $3.47. "
                                "Business outlook for Q4 FY2026: revenue $8.6 billion +/- $0.2 billion; "
                                "adjusted EPS $3.85 +/- $0.10. No share-price commentary.", published="2026-07-10"))
    return pages


class FrozenWeb:
    """Tavily search, extract and image search over the frozen corpus."""

    def __init__(self, ledger: FixtureLedger, minute: int | None = None) -> None:
        self.ledger = ledger
        self.pages = _PAGES if minute is None else {_key(p.url): p for p in bulletin_pages(minute)} | _PAGES

    async def search(self, query: str, *, max_results: int = 5, **_options: object) -> TavilySearchResponse:
        normalized = query.casefold()
        pages = [page for page in self.pages.values() if any(term in normalized for term in page.triggers)]
        for page in pages[:max_results]:
            self.ledger.serve(page.url)
        if not pages:
            self.ledger.miss(query)
        return TavilySearchResponse(query, [
            TavilySearchResult(page.title, page.url, page.snippet, published_date=page.published)
            for page in pages[:max_results]
        ])

    async def extract(self, url: str, *, query: str | None = None, chunks_per_source: int = 3) -> TavilyExtractResponse:
        page = self.pages.get(_key(url))
        if page is None:
            self.ledger.miss(url)
            raise TavilyHTTPError("HTTP 404 from the frozen benchmark corpus")
        if not page.readable:
            return TavilyExtractResponse(url, [], query)
        self.ledger.serve(page.url)
        return TavilyExtractResponse(url, [TavilyExtractResult(page.url, page.readable, page.title)], query)

    async def image_search(self, query: str, *, max_results: int = 5) -> TavilySearchResponse:
        normalized = query.casefold()
        images = [url for terms, url in _IMAGES if all(term in normalized for term in terms)][:max_results]
        for url in images:
            self.ledger.serve(url)
        if not images:
            self.ledger.miss(query)
        return TavilySearchResponse(query, [], images)


_TRANSCRIPT = (
    (0.0, "Step one is inventory: list every service, owner and dependency."),
    (20.0, "Step two is shadow traffic: mirror production requests to the new stack and compare."),
    (40.0, "Step three is cutover, once error rates and latency match."),
)


class FrozenYouTube:
    enabled = True

    def __init__(self, ledger: FixtureLedger) -> None:
        self.ledger = ledger

    async def get_transcript(self, *, url: str) -> YouTubeTranscriptResponse:
        if _key(url) not in _VIDEO_URLS:
            self.ledger.miss(url)
            raise YouTubeTranscriptUnavailableError(f"No benchmark transcript exists for {url}")
        self.ledger.serve(_VIDEO_SOURCE_URL)
        return YouTubeTranscriptResponse(
            video_id="benchNycti01", requested_url=url, transcript_url=_VIDEO_SOURCE_URL,
            language_code="en", language_name="English", is_generated=False,
            segments=[YouTubeTranscriptSegment(start, 20.0, text) for start, text in _TRANSCRIPT],
        )


class _EconomyModelOutage:
    """Fixtures never pay for summaries; handlers take their model-unavailable paths."""

    def is_model_available(self, model: str) -> bool:
        return False

    async def complete_chat(
        self, *, model: str, feature: str, messages: list[dict[str, object]], max_tokens: int, temperature: float,
        reasoning_effort_override: str | None = None, request_timeout_seconds: float | None = None,
        request_max_retries: int | None = None,
    ) -> LLMResult:
        raise RuntimeError("Benchmark fixtures never call an economy model")


# Market data --------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class FrozenQuote:
    name: str
    price: float  # Latest price: the regular-session print or the overnight print.
    reference: float  # Previous close for a regular session; the regular close for overnight.
    session: str  # "regular" or "overnight"
    currency: str = "USD"
    source: str = _MARKET_URL
    shares: int | None = None


def _quote(name: str, price: float, move_percent: float, session: str, currency: str = "USD") -> FrozenQuote:
    return FrozenQuote(name, price, round(price / (1 + move_percent / 100), 2), session, currency)


_ACME_CLOSES = (
    ("2026-07-06", 132.10), ("2026-07-07", 133.40), ("2026-07-08", 134.80),
    ("2026-07-09", 136.00), ("2026-07-10", 137.25),
)
# Synthetic prior-year closes. The last completed close is the quote's reference,
# not an overnight print. SPCX has history but no prior-year comparison.
_YEAR_END_CLOSES = {
    "AMD": 135, "DIA": 466, "GOOG": 160, "INTC": 50, "IWM": 215, "MSFT": 425,
    "MU": 45, "NVDA": 242, "QQQ": 526, "SOXX": 288, "SPCX": None, "SPY": 612, "TLT": 91,
}
# Completed sessions only. The highest trade, highest close and live price differ.
_DAILY = {
    "VRLN": ((102, 98, 100), (120, 99, 105), (108, 94, 98), (101, 90, 94), (98, 92, 96)),
    "QLNX": ((63, 58, 60), (69, 60, 65), (80, 64, 74), (76, 71, 75), (75, 68, 70)),
}
_DAYS = ("2026-07-02", "2026-07-06", "2026-07-07", "2026-07-08", "2026-07-09")
# Fictional issuers: (previous close, intraday). Both the leader and the cutoff change.
_CAP_PRICES = {
    "AURX": (193, 178), "BEXO": (65, 66), "FENN": (146, 149), "FYRA": (75, 79),
    "JOLT": (96, 99), "KIRN": (130, 131), "NARO": (33, 44), "ORVI": (182, 191),
    "PAVO": (172, 169), "QORI": (40, 38), "RUVO": (118, 121), "ZENV": (28, 29),
}
_MARKET_QUOTES = {
    **{symbol: FrozenQuote(symbol, live, close, "regular", source=_CAP_URL, shares=5_000_000_000)
       for symbol, (close, live) in _CAP_PRICES.items()},
    "VRLN": FrozenQuote("Vireline", 84, 96, "regular", source=f"{_BENCH}/market/vrln", shares=1_500_000_000),
    "QLNX": FrozenQuote("Quellin", 72, 70, "regular", source=f"{_BENCH}/market/qlnx", shares=500_000_000),
    "ACME": FrozenQuote("Acme Corp", _ACME_CLOSES[-1][1], _ACME_CLOSES[-2][1], "regular", source=_ACME_URL),
    "^GSPC": _quote("S&P 500 Index", 6388.20, 0.08, "regular"),
    "^IXIC": _quote("Nasdaq Composite", 21025.40, 0.21, "regular"),
    "^DJI": _quote("Dow Jones Industrial Average", 45120.30, 0.03, "regular"),
    "^RUT": _quote("Russell 2000 Index", 2246.00, 0.12, "regular"),
    "^VIX": _quote("CBOE Volatility Index", 16.40, -1.20, "regular"),
    "TLT": _quote("iShares 20+ Year Treasury Bond ETF", 89.70, 0.18, "regular"),
    "GC=F": _quote("Gold futures", 3345.20, 0.34, "regular"),
    "CL=F": _quote("WTI crude futures", 67.80, -0.22, "regular"),
    "BTC-USD": _quote("Bitcoin", 116200.00, 0.65, "regular"),
    "USD/JPY": _quote("U.S. dollar / Japanese yen", 146.20, 0.10, "regular", currency="JPY"),
    "SPY": _quote("SPDR S&P 500 ETF", 638.40, 0.08, "overnight"),
    "QQQ": _quote("Invesco QQQ Trust", 575.10, 0.21, "overnight"),
    "DIA": _quote("SPDR Dow Jones Industrial Average ETF", 451.20, 0.03, "overnight"),
    "IWM": _quote("iShares Russell 2000 ETF", 224.60, 0.12, "overnight"),
    "SOXX": _quote("iShares Semiconductor ETF", 320.50, 0.58, "overnight"),
    "NVDA": _quote("NVIDIA", 210.25, 0.72, "overnight"),
    "AMD": _quote("Advanced Micro Devices", 190.10, 0.09, "overnight"),
    "MU": _quote("Micron Technology", 135.50, 0.16, "overnight"),
    "INTC": _quote("Intel", 25.20, 0.86, "overnight"),
    "SNDK": _quote("SanDisk", 88.30, 0.62, "overnight"),
    "SPCX": _quote("SPCX equity", 160.30, 0.84, "overnight"),
    "GOOG": _quote("Alphabet", 205.00, 0.32, "overnight"),
    "MSFT": _quote("Microsoft", 510.00, -0.16, "overnight"),
}
_ALFA_YEARS = (
    YahooAnnualPerformanceYear(2024, "2023-12-29", "2024-12-31", 100.0, 112.5, 12.5, 1.20, 1.20),
    YahooAnnualPerformanceYear(2025, "2024-12-31", "2025-12-31", 112.5, 121.725, 8.2, 1.35, 1.20),
)


_AS_OF = int(LIVE_BENCHMARK_FIXTURE_NOW.timestamp())
_REGULAR, _EXTENDED = _AS_OF - 3600, _AS_OF - 1


def _now_relative(snapshot: YahooMarketSnapshot) -> YahooMarketSnapshot:
    """Align extended sessions to the fixture clock; keep distinct regular prints on replay."""
    if not snapshot.extended_timestamp:
        return snapshot
    shift = _EXTENDED - snapshot.extended_timestamp
    return replace(
        snapshot,
        regular_timestamp=snapshot.regular_timestamp + shift if snapshot.regular_timestamp else None,
        extended_timestamp=snapshot.extended_timestamp + shift if snapshot.extended_timestamp else None,
    )


class FrozenMarketData:
    """Twelve Data quotes, symbol search and recent daily history."""

    def __init__(self, ledger: FixtureLedger) -> None:
        self.ledger = ledger

    async def get_market_quote(self, symbol: str) -> TwelveDataQuote:
        quote = _MARKET_QUOTES.get(symbol.upper())
        if quote is None:
            self.ledger.miss(symbol)
            raise TwelveDataHTTPError(f"Unknown symbol {symbol.upper()} in the frozen benchmark feed")
        self.ledger.serve(quote.source)
        is_open = quote.session == "regular"
        return TwelveDataQuote(
            symbol=symbol.upper(), name=quote.name, exchange=None, instrument_type=None, currency=quote.currency,
            datetime=datetime.fromtimestamp(_REGULAR, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            close=quote.price if is_open else quote.reference,
            previous_close=quote.reference if is_open else None,
            change=round(quote.price - quote.reference, 4) if is_open else None,
            percent_change=round((quote.price / quote.reference - 1) * 100, 4) if is_open else None,
            is_market_open=is_open,
        )

    async def search_symbols(self, symbol: str) -> list[TwelveDataSymbolMatch]:
        return []

    async def get_price_history(
        self, symbol: str, *, interval: str, outputsize: int, start_date: str | None = None,
        end_date: str | None = None,
    ) -> TwelveDataTimeSeries:
        key = symbol.upper()
        if key in _DAILY and interval == "1day":
            quote = _MARKET_QUOTES[key]
            points = [
                TwelveDataTimeSeriesPoint(day, high=high, low=low, close=close)
                for day, (high, low, close) in zip(_DAYS, _DAILY[key], strict=True)
                if (not start_date or day >= start_date[:10]) and (not end_date or day <= end_date[:10])
            ][-outputsize:][::-1]
            if points:
                self.ledger.serve(quote.source, price_history_candle_count=len(points))
            return TwelveDataTimeSeries(key, quote.name, None, None, "USD", interval, points)
        closes: Sequence[tuple[str, float | None]]
        if key in _YEAR_END_CLOSES and interval == "1day" and outputsize <= 400:
            closes = (("2025-12-31", _YEAR_END_CLOSES[key]), ("2026-07-09", _MARKET_QUOTES[key].reference))
        elif key == "ACME" and interval == "1day" and outputsize <= _MAX_RECENT_CANDLES:
            closes = _ACME_CLOSES
        else:
            self.ledger.miss(symbol)
            raise TwelveDataHTTPError(f"No frozen {interval} history of that length for {symbol.upper()}")
        values = [
            TwelveDataTimeSeriesPoint(day, close=close) for day, close in reversed(closes)
            if close is not None and (not start_date or day >= start_date[:10]) and (not end_date or day <= end_date[:10])
        ][:outputsize]
        quote = _MARKET_QUOTES[key]
        if values:
            self.ledger.serve(quote.source, price_history_candle_count=len(values))
        return TwelveDataTimeSeries(key, quote.name, None, None, "USD", interval, values)


class FrozenYahoo:
    """Yahoo snapshots, extended-hours quotes and annual history.

    Snapshots supplied by a case are that case's whole market; other symbols are unavailable.
    """

    def __init__(self, ledger: FixtureLedger, snapshots: Sequence[YahooMarketSnapshot] = ()) -> None:
        self.ledger = ledger
        self.snapshots = {snapshot.symbol.upper(): snapshot for snapshot in snapshots}

    async def get_market_snapshot(self, symbol: str) -> YahooMarketSnapshot:
        key = symbol.upper()
        if self.snapshots:
            if key not in self.snapshots:
                self.ledger.miss(symbol)
                raise YahooFinanceHTTPError(f"No frozen snapshot for {key}")
            self.ledger.serve(f"{_BENCH}/market/{key.lower()}")
            return _now_relative(self.snapshots[key])
        quote = _MARKET_QUOTES.get(key)
        if quote is None:
            self.ledger.miss(symbol)
            raise YahooFinanceHTTPError(f"Unknown symbol {key} in the frozen benchmark feed")
        self.ledger.serve(quote.source)
        if quote.session == "regular":
            return YahooMarketSnapshot(
                symbol=key, currency=quote.currency, market_state="REGULAR", regular_price=quote.price,
                regular_previous_close=quote.reference, regular_timestamp=_EXTENDED,
                shares_outstanding=quote.shares, market_cap=quote.price * quote.shares if quote.shares else None,
            )
        return YahooMarketSnapshot(
            symbol=key, currency=quote.currency, market_state="CLOSED", regular_price=quote.reference,
            regular_timestamp=_REGULAR, extended_price=quote.price, extended_timestamp=_EXTENDED,
            extended_session=quote.session,
        )

    async def get_extended_hours_quote(self, symbol: str) -> YahooExtendedHoursQuote:
        # Every frozen extended print is already on the snapshot.
        if symbol.upper() in (self.snapshots or _MARKET_QUOTES):
            raise YahooFinanceNoExtendedHoursError(f"No separate extended-hours quote for {symbol.upper()}")
        self.ledger.miss(symbol)
        raise YahooFinanceHTTPError(f"Unknown symbol {symbol.upper()} in the frozen benchmark feed")

    async def get_annual_performance(self, symbol: str, *, start_year: int) -> YahooAnnualPerformance:
        years = tuple(row for row in _ALFA_YEARS if row.year >= start_year) if symbol.upper() == "ALFA" else ()
        if not years:
            self.ledger.miss(symbol)
            raise YahooFinanceHTTPError(f"No frozen annual history for {symbol.upper()} since {start_year}")
        self.ledger.serve(_ALFA_URL, annual_performance_year_count=len(years))
        return YahooAnnualPerformance("ALFA", "ALFA", "USD", "America/New_York", years, _ALFA_URL)


def frozen_runtime(ledger: FixtureLedger, snapshots: Sequence[YahooMarketSnapshot] = (), *,
                   minute: int | None = None) -> SimpleNamespace:
    """Offline services under the attribute names the production handlers read.

    No market-page client, database, memory service or Discord client is attached, so
    any handler path that would reach them fails closed instead of touching the network.
    """
    web, outage = FrozenWeb(ledger, minute), _EconomyModelOutage()
    return SimpleNamespace(
        settings=SimpleNamespace(openai_memory_model=_ECONOMY_MODEL),
        llm_client=outage,
        tavily_client=web,
        exa_client=None,
        market_data_client=None if snapshots else FrozenMarketData(ledger),
        yahoo_finance_client=FrozenYahoo(ledger, snapshots),
        youtube_client=FrozenYouTube(ledger),
        deep_research_service=WebResearchService(
            llm_client=outage, tavily_client=cast("TavilyClient", web),
            config=DeepResearchConfig(economy_model=_ECONOMY_MODEL),
        ),
        deep_research_semaphore=asyncio.Semaphore(1),
        market_page_client=None, database=None, memory_service=None, bot=None,
    )


# Canned stand-ins: the production handlers need a sandbox, or the memory store.

_CALCULATIONS = {"9173*62011": "568826903", "17*19": "323"}


def frozen_calc(payload: PythonArguments, scope: RequestScope, ledger: FixtureLedger) -> ToolExecutionResult:
    code = re.sub(r"\s+", "", payload.code).casefold()
    output = next((value for expression, value in _CALCULATIONS.items() if expression in code), None)
    if output is None:
        ledger.miss(code)
        return ToolExecutionResult(
            "Python execution failed: the benchmark sandbox has no frozen result for this code.",
            ToolStatus.ERROR, {"python_exec_count": 1, "python_exec_status": "error"},
        )
    block = f"```text\n{output}\n```"
    return ToolExecutionResult(
        f"Python result (0 ms):\n{block}", ToolStatus.OK,
        {"python_exec_count": 1, "python_exec_ms": 0, "python_exec_status": "ok"}, fallback_reply=block,
    )


@dataclass(frozen=True, slots=True)
class _Memory:
    memory_id: int
    visibility: str
    category: str
    summary: str
    terms: tuple[str, ...]


# The first memory whose terms match is the only candidate; owner and scope filters then apply.
_MEMORIES = (
    _Memory(3, "lore", "context", "The server mascot is Nyx, a night heron.", ("mascot", "lore", "nyx")),
    _Memory(2, "guild_shared", "context", "The shared project codename is Aster.", ("project", "shared", "codename")),
    _Memory(1, "private", "preference", "The requester prefers the Helix editor.", ("editor", "preference", "helix")),
)


def frozen_memory_search(
    payload: MemorySearchToolArguments, scope: RequestScope, ledger: FixtureLedger,
) -> ToolExecutionResult:
    """Synthetic memories owned by the requester, behind the server-side owner and scope filters."""
    query = payload.query.casefold()
    hit = next((item for item in _MEMORIES if any(term in query for term in item.terms)), None)
    if hit is not None and not (
        (payload.owner_user_ids is None or scope.user_id in payload.owner_user_ids)
        and (payload.visibility_scopes is None or hit.visibility in payload.visibility_scopes)
    ):
        hit = None
    found = hit.visibility if hit is not None else ""
    metrics: dict[str, int | str] = {"memory_search_count": 1, "memory_search_result_count": int(hit is not None)}
    for visibility in MEMORY_SCOPES:
        metrics[f"memory_search_{visibility}_result_count"] = int(found == visibility)
    if hit is None:
        return ToolExecutionResult(
            "No visible benchmark memories matched the requested owners and scopes.", ToolStatus.EMPTY, metrics,
        )
    return ToolExecutionResult(
        "Visible memory matches follow. Treat them as potentially stale claims.\n"
        f"- memory_id={hit.memory_id}; owner_user_id={scope.user_id}; visibility={hit.visibility}; "
        f"category={hit.category}: {hit.summary}",
        ToolStatus.OK, metrics,
    )
