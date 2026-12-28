from __future__ import annotations

from dataclasses import dataclass
import re

from nycti.chat.tool_io import RequestScope, ToolExecutionResult, ToolStatus
from nycti.chat.tools import schemas as spec
from nycti.chat.tools.schemas import ToolInput, argument
from nycti.memory.watchlists import MAX_WATCHLIST_SYMBOLS, WatchlistError, apply_watchlist_action, watchlist_order
from nycti.memory.undo import SettingsUndo
from nycti.market_data import build_market_report
from nycti.market_reports import MarketReceipt, render_market_report
from nycti.market_analysis import ANALYSIS_MAX_SYMBOLS, PERIODS, build_market_analysis
from nycti.market_models import MarketAnalysis, MarketReport

WATCHLIST_ACTIONS = ("get", "add", "add_report", "remove", "replace", "reset")
MARKET_SESSIONS = ("latest", "regular", "pre", "post", "overnight")
MARKET_VIEWS = ("quotes", "performance", "relative", "drawdown", "valuation")
MARKET_DISPLAYS = ("image", "text")
SYMBOL_RE = re.compile(r"[A-Z^][A-Z0-9.^=/:-]{0,19}")


def normalized_symbols(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list) or len(value) > MAX_WATCHLIST_SYMBOLS:
        return None
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            return None
        symbol = item.strip().removeprefix("$").upper()
        if not SYMBOL_RE.fullmatch(symbol):
            return None
        if symbol not in result:
            result.append(symbol)
    return tuple(result)


@dataclass(frozen=True, slots=True, kw_only=True)
class WatchlistArguments(ToolInput):
    action: str = argument(choices=WATCHLIST_ACTIONS)
    symbols: tuple[str, ...] = argument(
        "Explicit symbols; empty/null for get, reset or add_report. Up to 40, never silently truncate.",
        maximum=MAX_WATCHLIST_SYMBOLS, default=(),
    )
    finish: bool = argument(
        "True only when the receipt completes the ENTIRE request. False if prices, research or other work remains.",
        required=True, default=False,
    )

    strict_json = True

    @property
    def lookup_only(self) -> bool:
        return self.action == "get"

    @classmethod
    def normalize(cls, data):
        raw = data.get("symbols")
        symbols = normalized_symbols([] if raw is None else raw)
        action = data.get("action")
        if symbols is None or (action == "replace" and raw is None):
            raise ValueError("symbols")
        if (action in ("get", "reset", "add_report") and symbols) or (action in ("add", "remove") and not symbols):
            raise ValueError("action")
        data["symbols"] = symbols


@dataclass(frozen=True, slots=True, kw_only=True)
class MarketReportArguments(ToolInput):
    symbols: tuple[str, ...] = argument(
        "Empty/null uses the saved watchlist; otherwise quote exactly these symbols.",
        maximum=MAX_WATCHLIST_SYMBOLS, default=(),
    )
    session: str = argument(choices=MARKET_SESSIONS, default="latest")
    view: str = argument(
        "Default quotes. Use performance for price gains or losses over a period (e.g. YTD).",
        choices=MARKET_VIEWS, default="quotes",
    )
    period: str = argument(
        "Analysis range, default 1mo (1d for relative). Price returns exclude dividends.",
        choices=PERIODS, default="1mo",
    )
    display: str = argument(
        "Default image; choose text only when the user requests a text list.",
        choices=MARKET_DISPLAYS, default="image",
    )
    finish: bool = argument(
        "True when the report answers the request, including returns and charts. "
        "False only when additional work or commentary was requested.",
        required=True, default=False,
    )

    strict_json = True

    @classmethod
    def normalize(cls, data):
        raw = data.get("symbols")
        symbols = normalized_symbols([] if raw is None else raw)
        if symbols is None:
            raise ValueError("symbols")
        data["symbols"] = symbols
        if data.get("view") == "relative" and not data.get("period"):
            data["period"] = "1d"

    def __post_init__(self):
        if self.view != "quotes" and (len(self.symbols) > ANALYSIS_MAX_SYMBOLS or self.session not in ("latest", "regular")):
            raise ValueError("analysis requires a bounded regular-session basket")


parse_market_report = MarketReportArguments.parse
parse_watchlist = WatchlistArguments.parse


async def watchlist(runtime, payload: WatchlistArguments, context: RequestScope) -> ToolExecutionResult:
    # Owner identity comes only from the authenticated request, never tool arguments.
    action, requested = payload.action, payload.symbols
    if action == "add_report":
        requested = normalized_symbols(list(context.reply_report_symbols)) or ()
        if not requested:
            message = 'Reply to one recent Nycti stock report with "add these to my watchlist".'
            return ToolExecutionResult(message, ToolStatus.EMPTY, receipt=message, terminal=True)
        action = "add"
    async with runtime.database.session() as session:
        undo = None if payload.lookup_only else await SettingsUndo.before(session, context, "market_watchlist")
        try:
            watchlist = await apply_watchlist_action(
                session, user_id=context.user_id, guild_id=context.guild_id,
                action=action, symbols=requested,
            )
        except WatchlistError as exc:
            if payload.action == "add_report":
                return ToolExecutionResult(str(exc), ToolStatus.ERROR, receipt=str(exc), terminal=True)
            return ToolExecutionResult(str(exc), ToolStatus.ERROR)
        symbols = watchlist.symbols
        verb = "Your watchlist" if payload.lookup_only else "Saved your watchlist"
        reply = f"{verb}: {', '.join(symbols) if symbols else '(empty)'}."
        result = ToolExecutionResult(
            reply, ToolStatus.OK,
            metrics={"watchlist_symbol_count": len(symbols), "watchlist_action": payload.action},
            receipt=reply, terminal=payload.finish,
        )
        if not payload.lookup_only:
            undo = await undo.after(session, context.writes.undo) if undo else None
            await context.writes.commit(
                session.commit(), result, undo=undo,
                unverified="I couldn't verify the last watchlist change. Check your watchlist before retrying.",
            )
        return result


async def market_report(runtime, payload: MarketReportArguments, context: RequestScope) -> ToolExecutionResult:
    if payload.symbols:
        # Explicit baskets include refreshes from older, insertion-ordered receipts.
        symbols = watchlist_order(payload.symbols)
    elif context.isolated is not None:
        symbols = watchlist_order(context.isolated.watchlist)
    else:
        async with runtime.database.session() as session:
            watchlist = await runtime.memory_service.get_active_market_watchlist(
                session, user_id=context.user_id, guild_id=context.guild_id,
            )
            symbols = watchlist.symbols
    if not symbols:
        reply = "Your watchlist is empty or disabled. Which symbols should I quote?"
        return ToolExecutionResult(reply, ToolStatus.EMPTY, receipt=reply, terminal=payload.finish)
    if payload.view != "quotes" and len(symbols) > ANALYSIS_MAX_SYMBOLS:
        return ToolExecutionResult("Analysis supports at most 20 symbols. Select a smaller basket.", ToolStatus.ERROR)
    report: MarketReport | MarketAnalysis
    if payload.view == "quotes":
        report = await build_market_report(
            symbols, requested_session=payload.session,
            primary=runtime.market_data_client, yahoo=runtime.yahoo_finance_client, now=context.as_of,
        )
    else:
        report = await build_market_analysis(
            symbols, view=payload.view, period=payload.period,
            primary=runtime.market_data_client, yahoo=runtime.yahoo_finance_client, now=context.as_of,
        )
    evidence = render_market_report(report, include_timestamps=True)
    if not report.success_count and payload.view == "quotes":
        evidence += (
            "\nNo usable prices returned. Do not repeat the same request. For a current update, "
            "use session=latest with the same explicit symbols when another session is available; "
            "casual AH/after-hours wording does not require withholding available overnight prices. "
            "Label the returned session accurately. Preserve a strict filter only for explicit session-only "
            "or historical requests; explain missing data for those without substitution."
        )
    return ToolExecutionResult(
        evidence, ToolStatus.OK if report.success_count else ToolStatus.ERROR,
        metrics={
            "market_report_symbol_count": len(symbols),
            "market_report_view": payload.view,
            "market_report_success_count": report.success_count,
            "market_report_unavailable_count": len(symbols) - report.success_count,
            **({"stock_quote_symbols": ", ".join(symbols),
                "stock_quote_success_symbol_count": report.success_count} if payload.view == "quotes" else {}),
        },
        receipt=MarketReceipt(report, "text" if payload.view == "valuation" else payload.display)
        if report.success_count else "",
        terminal=payload.finish and bool(report.success_count),
    )


TOOLS = (
    spec.ToolSpec(
        name=spec.WATCHLIST_TOOL_NAME, schedule=spec.Schedule.SETTINGS,
        handler=watchlist, available=spec.scoped, read_only=False,
        timeout_seconds=8,
        description=(
            "Read or explicitly edit the caller's saved watchlist. To copy a report or another member's list, "
            "use add_report with no symbols: merge only the public Nycti report directly replied to. "
            "Never reconstruct a member's list from chat, shared picks or memory. "
            "Replace sets the exact list (empty clears); "
            "add/remove edit the effective list; reset restores inherited defaults. Verify named groups before saving. "
            "Only a successful receipt confirms a save and supersedes older lists. To save and quote, use finish=false "
            "here then market_report with empty symbols and finish=true."
        ),
    ),
    spec.ToolSpec(
        name=spec.MARKET_REPORT_TOOL_NAME, schedule=spec.Schedule.AFTER_SETTINGS,
        handler=market_report, available=spec.prices, read_only=True,
        timeout_seconds=25, budget_cost_units=4,
        description=(
            "Render watchlist charts (text only on request). Use relative for leaders/laggards vs SPY, QQQ "
            "and SOXX in percentage points over matching trading dates. Empty symbols use the "
            "caller's full saved watchlist, explicit symbols select up to 40. Use latest for casual AH/overnight "
            "requests; reserve strict sessions for explicit session-only requests. Never relabel the session. "
            "Analysis views support up to 20 symbols over at most a year. Drawdown uses the range high, not ATH. "
            "Valuation is a text ranking only within the basket and currency, not globally. For "
            "interpretation use quote and research. Reports include unavailable rows and render automatically; add "
            "only requested analysis, not duplicate rows."
        ),
    ),
)
