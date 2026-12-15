from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Protocol

from sqlalchemy import select

from nycti.chat.run_state import ToolExecutionResult, ToolStatus
from nycti.chat.tools.schemas import ToolInput, argument
from nycti.db.models import UserSettings
from nycti.market_reports import build_market_report
from nycti.market_analysis import ANALYSIS_MAX_SYMBOLS, PERIODS, build_market_analysis
from nycti.market_receipts import RECEIPT_KEY, report_receipt

class WatchlistDatabase(Protocol):
    def session(self) -> Any: ...


class WatchlistMemory(Protocol):
    async def get_active_market_watchlist(self, session: Any, **kwargs: Any) -> Any: ...

MAX_WATCHLIST_SYMBOLS = 40
WATCHLIST_ACTIONS = ("get", "add", "remove", "replace", "reset")
MARKET_SESSIONS = ("latest", "regular", "pre", "post", "overnight")
MARKET_VIEWS = ("quotes", "performance", "drawdown", "valuation")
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
        "Explicit symbols; empty/null for get/reset. Up to 40, never silently truncate.",
        maximum=MAX_WATCHLIST_SYMBOLS, default=(),
    )
    finish: bool = argument(
        "True only when the receipt completes the ENTIRE request. False if prices, research or other work remains.",
        required=True, default=False,
    )

    strict_json = True

    @classmethod
    def normalize(cls, data):
        raw = data.get("symbols")
        symbols = normalized_symbols([] if raw is None else raw)
        action = data.get("action")
        if symbols is None or (action == "replace" and raw is None):
            raise ValueError("symbols")
        if (action in ("get", "reset") and symbols) or (action in ("add", "remove") and not symbols):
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
        "Default quotes. Other views calculate and render numeric basket analysis.",
        choices=MARKET_VIEWS, default="quotes",
    )
    period: str = argument(
        "Analysis range, default 1mo. Price returns are not dividend-reinvested returns.",
        choices=PERIODS, default="1mo",
    )
    display: str = argument(
        "Default image; choose text only when the user requests a text list.",
        choices=MARKET_DISPLAYS, default="image",
    )
    finish: bool = argument(
        "True for a price-only update: send the report without another model call. False if additional "
        "analysis/work remains.",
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

    def __post_init__(self):
        if self.view != "quotes" and (len(self.symbols) > ANALYSIS_MAX_SYMBOLS or self.session not in ("latest", "regular")):
            raise ValueError("analysis requires a bounded regular-session basket")


parse_market_report = MarketReportArguments.parse
parse_watchlist = WatchlistArguments.parse


class StockWorkflowMixin:
    database: WatchlistDatabase
    memory_service: WatchlistMemory
    market_data_client: Any
    yahoo_finance_client: Any

    async def _handle_watchlist(self, payload: WatchlistArguments, context) -> ToolExecutionResult:
        # Owner identity comes only from the authenticated request, never tool arguments.
        async with self.database.session() as session:
            settings = await session.scalar(
                select(UserSettings).where(UserSettings.user_id == context.user_id).with_for_update()
            )
            if settings is None or not settings.memory_enabled:
                return ToolExecutionResult(
                    "Watchlist storage is disabled. Enable memory with /memory enable:true first.",
                    ToolStatus.ERROR,
                )
            current = await self.memory_service.get_active_market_watchlist(
                session, user_id=context.user_id, guild_id=context.guild_id, memory_enabled=True,
            )
            symbols = current.symbols
            if payload.action == "add":
                symbols = tuple(dict.fromkeys((*symbols, *payload.symbols)))
            elif payload.action == "remove":
                symbols = tuple(symbol for symbol in symbols if symbol not in payload.symbols)
            elif payload.action == "replace":
                symbols = payload.symbols
            if len(symbols) > MAX_WATCHLIST_SYMBOLS:
                return ToolExecutionResult(
                    f"Watchlist unchanged: at most {MAX_WATCHLIST_SYMBOLS} symbols are supported.", ToolStatus.ERROR,
                )
            if payload.action != "get":
                settings.market_watchlist = None if payload.action == "reset" else list(symbols)
                await session.flush()
                confirmed = await self.memory_service.get_active_market_watchlist(
                    session, user_id=context.user_id, guild_id=context.guild_id, memory_enabled=True,
                )
                symbols = confirmed.symbols
                await session.commit()
        verb = "Your watchlist" if payload.action == "get" else "Saved your watchlist"
        reply = f"{verb}: {', '.join(symbols) if symbols else '(empty)'}."
        return ToolExecutionResult(
            reply, ToolStatus.OK,
            metrics={"watchlist_symbol_count": len(symbols), "watchlist_action": payload.action},
            direct_reply=reply,
            terminal=payload.finish,
        )

    async def _handle_market_report(self, payload: MarketReportArguments, context) -> ToolExecutionResult:
        symbols = payload.symbols
        if not symbols:
            async with self.database.session() as session:
                watchlist = await self.memory_service.get_active_market_watchlist(
                    session, user_id=context.user_id, guild_id=context.guild_id,
                )
                symbols = watchlist.symbols
        if not symbols:
            reply = "Your watchlist is empty or disabled. Which symbols should I quote?"
            return ToolExecutionResult(reply, ToolStatus.EMPTY, direct_reply=reply, terminal=payload.finish)
        if payload.view != "quotes" and len(symbols) > ANALYSIS_MAX_SYMBOLS:
            return ToolExecutionResult("Analysis supports at most 20 symbols. Select a smaller basket.", ToolStatus.ERROR)
        if payload.view == "quotes":
            report = await build_market_report(
                symbols, requested_session=payload.session,
                primary=self.market_data_client, yahoo=self.yahoo_finance_client,
            )
        else:
            report = await build_market_analysis(symbols, view=payload.view, period=payload.period, executor=self)
        reply = report.render()
        evidence = report.render(include_timestamps=True)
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
                **({RECEIPT_KEY: report_receipt(report, display=payload.display if payload.view == "quotes" else "text")}
                   if report.success_count else {}),
            },
            direct_reply=reply if report.success_count else "",
            terminal=payload.finish and bool(report.success_count),
        )
