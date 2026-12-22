"""Earnings cards from documents opened in this request, not prior chat or model recollection."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from nycti.chat.tool_io import RequestScope, ToolExecutionResult, ToolStatus
from nycti.chat.tools import schemas as spec
from nycti.chat.tools.content import _tavily
from nycti.chat.tools.schemas import ToolInput, argument
from nycti.market_data import extended_row, fetch_quote_inputs
from nycti.market_models import EarningsReport, EarningsRow
from nycti.market_reports import MarketReceipt

_ET = ZoneInfo("America/New_York")
_AMOUNT = re.compile(r"(-?)\$?(-?)(\d+(?:,\d{3})*(?:\.\d+)?)(?:\s*(million|billion|trillion|[MBT]))?", re.I)
_GUIDE = re.compile(r"\b(?:outlook|guidance|guides?|guided|expects?|forecast|anticipates?|projected)\b", re.I)
_QUARTER = re.compile(r"\b(?:Q([1-4])|(first|second|third|fourth)[ -]quarter)\b", re.I)
_ACCOUNTING = re.compile(r"\b(non[- ]?GAAP|adjusted|GAAP)\b", re.I)


@dataclass(frozen=True, slots=True, kw_only=True)
class EarningsArguments(ToolInput):
    strict_json = True
    symbol: str = argument("US ticker", maximum=10)
    period: str = argument("Reported quarter and year verbatim from the release, e.g. Q3 FY2026.", maximum=48)
    release_url: str = argument("Issuer release or SEC exhibit URL opened with url_extract.", maximum=1024)
    basis: str = argument(choices=("Adjusted", "GAAP", "Reported"))
    eps: str | None = argument("Actual diluted EPS in USD, e.g. 1.52 or -0.12.", default=None, maximum=18)
    revenue: str | None = argument("Actual USD revenue with original scale, e.g. 7.92B.", default=None, maximum=24)
    released: str | None = argument("Release date YYYY-MM-DD, not fiscal period end.", default=None, maximum=10)
    guidance: str | None = argument("Verbatim next-quarter outlook excerpt including the period.", default=None, maximum=160)
    estimate_url: str | None = argument("Same-quarter consensus source from search or extraction.", default=None, maximum=1024)
    expected_eps: str | None = argument("Consensus EPS on the same accounting basis.", default=None, maximum=18)
    expected_revenue: str | None = argument("Consensus revenue with scale.", default=None, maximum=24)
    display: str = argument(choices=("image", "text"), default="image")
    finish: bool = argument("True if the card alone answers the request.", default=True)

    def __post_init__(self):
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9.-]{0,9}", self.symbol):
            raise ValueError("symbol")
        if not re.fullmatch(r"[\w .,-]*20\d\d[\w .,-]*", self.period) or not _QUARTER.search(self.period):
            raise ValueError("period")
        if self.released:
            date.fromisoformat(self.released)


def _amount(value: str | None, evidence: str, *, sales: bool, basis: str = "") -> str:
    """Match sign, value, scale and a nearby metric label, not a digit substring."""
    match = _AMOUNT.fullmatch(value or "")
    if not match or bool(match[4]) != sales or (match[1] and match[2]):
        return "N/A"
    sign = "-" if match[1] or match[2] else ""
    number = match[3].replace(",", "")
    scale = (match[4] or "")[:1].upper()
    label = r"\b(?:revenues?|sales)\b" if sales else r"\b(?:EPS|per (?:diluted )?share)\b"
    for found in re.finditer(r"(?<![\w.,$(-])" + _AMOUNT.pattern + r"(?![\w%]|\.\d)", evidence, re.I):
        if "$" not in found[0] and not re.search(r"\bUSD\s*$", evidence[:found.start()], re.I):
            continue
        nearby = evidence[max(0, found.start()-65):found.end()+45]
        if ((found[1] or found[2]) == sign and found[3].replace(",", "") == number
                and (found[4] or "")[:1].upper() == scale
                and re.search(label, nearby, re.I)):
            if basis in {"Adjusted", "GAAP"}:
                markers = list(_ACCOUNTING.finditer(nearby))
                if not markers:
                    continue
                index = min(found.start(), 65)
                marker = min(markers, key=lambda m: abs(m.start() - index))
                if (marker[0].casefold() == "gaap") != (basis == "GAAP"):
                    continue
            return sign + "$" + number + scale
    return "N/A"


def _date_in_release(day: str | None, text: str) -> str:
    if not day:
        return ""
    stamp = date.fromisoformat(day)
    clean = text.replace(",", "").replace(".", "").casefold()
    if day in text or any(f"{stamp.strftime(fmt)} {stamp.day} {stamp.year}".casefold() in clean
                          for fmt in ("%b", "%B")):
        return day
    return ""


def _estimates(scope: RequestScope, url: str | None) -> str:
    if not url:
        return ""
    if url in scope.opened_pages:
        return " ".join(scope.opened_pages[url])
    for read in scope.web_reads.values():
        for link, title, _, content in read.hits:
            if link == url:
                return f"{title} {content}"
    return ""


def _quarter(text: str) -> int | None:
    found = _QUARTER.search(text)
    if not found:
        return None
    return int(found[1]) if found[1] else ("first", "second", "third", "fourth").index(found[2].lower()) + 1


def _same_period(period: str, estimates: str) -> bool:
    if _quarter(estimates) != _quarter(period):
        return False
    year = re.search(r"20\d{2}", period)
    return bool(year and year[0] in estimates)


def _next_quarter(period: str, guidance: str) -> bool:
    quarter, forecast = _quarter(period), _quarter(guidance)
    if not quarter:
        return False
    if not forecast:
        return bool(re.search(r"\bnext (?:fiscal )?quarter\b", guidance, re.I))
    year, target = re.search(r"20\d{2}", period), re.search(r"20\d{2}", guidance)
    return forecast == quarter % 4 + 1 and (
        not target or (year is not None and int(target[0]) == int(year[0]) + (quarter == 4))
    )


async def _post_move(runtime, symbol: str, released: str, now: datetime) -> float | None:
    if not released or not 0 <= (now.astimezone(_ET).date() - date.fromisoformat(released)).days <= 1:
        return None
    data = await fetch_quote_inputs(symbol, primary=None, yahoo=runtime.yahoo_finance_client, timeout=3)
    snapshot = data.yahoo
    row = extended_row(symbol, snapshot, now)
    if (row and row.session == "after-hours" and snapshot and snapshot.currency == "USD"
            and snapshot.extended_timestamp and snapshot.regular_timestamp
            and all(datetime.fromtimestamp(t, _ET).date().isoformat() == released
                    for t in (snapshot.extended_timestamp, snapshot.regular_timestamp))):
        return row.percent
    return None


async def earnings_card(runtime, payload: EarningsArguments, context: RequestScope) -> ToolExecutionResult:
    symbol = payload.symbol.upper()
    title, content = context.opened_pages.get(payload.release_url, ("", ""))
    text = f"{title} {content}"
    host = urlsplit(payload.release_url).hostname if content else None
    actuals = _GUIDE.split(content, maxsplit=1)[0]
    estimates = _estimates(context, payload.estimate_url)
    ticker = rf"(?<![\w.-]){re.escape(symbol)}(?![\w.-])"
    # Some IR releases identify the company by name only. Corroborate with a
    # search result that contains both the issuer's leading name and ticker.
    issuer = title.split(" ", 1)[0]
    named = (len(issuer) >= 3 and re.search(rf"\b{re.escape(issuer)}\b", estimates, re.I)
             and re.search(ticker, estimates))
    if (not host or not (re.search(ticker, text) or named)
            or payload.period.casefold() not in f"{title} {actuals}".casefold()
            or re.search(r"\b(?:preview|estimates|what to expect)\b", title, re.I)
            or not re.search(r"\b(?:results|reported|reports|announces|announced)\b", text, re.I)):
        return ToolExecutionResult("Open the matching issuer release or SEC earnings exhibit first. "
                                   "Use the reported period as printed, never a preview.", ToolStatus.EMPTY)
    eps = _amount(payload.eps, actuals, sales=False, basis=payload.basis)
    revenue = _amount(payload.revenue, actuals, sales=True)
    if eps == revenue == "N/A":
        return ToolExecutionResult("No matching reported dollar figures. Don't substitute guidance or estimates.",
                                   ToolStatus.EMPTY)
    if (not re.search(ticker, estimates) or not _same_period(payload.period, estimates)
            or not re.search(r"\b(?:consensus|expected|expect|estimates?|analysts)\b", estimates, re.I)):
        estimates = ""
    # A preview may put management's prior guide right next to street estimates.
    estimates = " ".join(sentence for sentence in re.split(r"(?<=[.;!?])\s+", estimates)
                         if not re.search(r"\b(?:guidance|guide|guided|outlook)\b", sentence, re.I))
    expected_eps = _amount(payload.expected_eps, estimates, sales=False, basis=payload.basis)
    expected_revenue = _amount(payload.expected_revenue, estimates, sales=True)
    guidance = payload.guidance or ""
    if (not guidance or guidance not in content or re.search(r"[@<>\x00-\x1f]|https?://", guidance)
            or not _GUIDE.search(guidance) or not _next_quarter(payload.period, guidance)):
        guidance = "Not verified"
    released = _date_in_release(payload.released, text)
    move = await _post_move(runtime, symbol, released, context.as_of or datetime.now(timezone.utc))
    row = EarningsRow(symbol, payload.period, payload.basis, eps, revenue, expected_eps, expected_revenue,
                      guidance, released, move, host)
    receipt = MarketReceipt(EarningsReport((row,)), payload.display)
    sources = [payload.release_url]
    if payload.estimate_url and (expected_eps != "N/A" or expected_revenue != "N/A"):
        sources.append(payload.estimate_url)
    return ToolExecutionResult(receipt.text, ToolStatus.OK, receipt=receipt, terminal=payload.finish,
                               provenance=tuple(sources))


TOOLS = (
    spec.ToolSpec(
        name="earnings_card", evidence=spec.Evidence.PUBLIC, handler=earnings_card, available=_tavily,
        read_only=True, timeout_seconds=5,
        description=(
            "Finish a US earnings recap as a card. First search issuer IR, SEC and consensus, then url_extract "
            "the actual release. Copy exact USD figures from that quarter, null if unverified. Never mix quarters "
            "or GAAP with adjusted EPS. Includes release-day AH when available. No extra prose needed."
        ),
    ),
)
