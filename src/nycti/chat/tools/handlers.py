from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import time

from nycti.chat.action_confirmation import ActionProposal, render_action_proposal_card
from nycti.chat.run_state import AgentPermissions, ToolExecutionResult, ToolStatus
from nycti.chat.tools.history import HistoryResult
from nycti.chat.tools.parsing import (
    ImageSearchArguments, IssueArguments, PythonArguments, QuoteArguments,
    AnnualPerformanceToolArguments,
    BrowserExtractToolArguments,
    ChannelContextToolArguments,
    ChannelMessageToolArguments,
    DeepResearchToolArguments,
    MemorySearchToolArguments,
    PriceHistoryToolArguments,
    ReminderToolArguments,
    UrlExtractToolArguments,
    WebSearchToolArguments,
    YouTubeTranscriptToolArguments,
)
from nycti.market_reports import market_batch
from nycti.timing import elapsed_ms

HISTORY_BATCH_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class ToolExecutionContext:
    guild_id: int | None
    channel_id: int | None
    user_id: int
    source_message_id: int | None
    permissions: AgentPermissions
    run_id: str
    step_index: int


class RegisteredToolHandlerMixin:
    deep_research_semaphore: asyncio.Semaphore

    async def _handle_deep_research(
        self,
        payload: DeepResearchToolArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        async with self.deep_research_semaphore:
            return await self._execute_deep_research_tool(
                question=payload.question,
                focus=payload.focus,
            )

    async def _handle_memory_search(
        self,
        payload: MemorySearchToolArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        return await self._execute_memory_search_tool(
            requester_user_id=context.user_id,
            guild_id=context.guild_id,
            query=payload.query,
            owner_user_ids=payload.owner_user_ids,
            visibility_scopes=payload.visibility_scopes,
        )

    async def _handle_web_search(
        self,
        payload: WebSearchToolArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        started_at = time.perf_counter()
        result = await self._execute_web_search_tool(
            queries=list(payload.queries),
            topic=payload.topic,
            time_range=payload.time_range,
            country=payload.country,
        )
        result.metrics.update(web_search_ms=elapsed_ms(started_at), web_search_query_count=len(payload.queries))
        return result

    async def _handle_stock_quote(
        self,
        payload: QuoteArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        started_at = time.perf_counter()
        symbols = list(payload.symbols)
        results = await self._execute_stock_quote_tool(symbols=symbols)
        successes = sum(item.success for item in results)
        quote_status = "ok" if successes == len(symbols) else "mixed" if successes else results[0].status
        metrics = {
            "stock_quote_ms": elapsed_ms(started_at),
            "stock_quote_count": 1,
            "stock_quote_symbol_count": len(symbols),
            "stock_quote_success_symbol_count": successes,
            "stock_quote_timestamp_count": sum(item.success and item.timestamp_count > 0 for item in results),
            "stock_quote_market_state_count": sum(item.market_state_count for item in results),
            "stock_quote_valuation_symbol_count": sum(item.valuation_count for item in results),
            "market_data_provider": "+".join(sorted({provider for item in results for provider in item.providers})) or "unavailable",
            "stock_quote_symbols": ", ".join(symbols),
            "stock_quote_status": quote_status,
            "stock_quote_error": " | ".join(item.warning if item.success else item.content for item in results
                                            if item.warning or not item.success)[:240],
        }
        status = ToolStatus.OK if quote_status in {"ok", "mixed"} else ToolStatus.EMPTY if quote_status == "symbol_suggestions" else ToolStatus.ERROR
        return ToolExecutionResult(content="\n\n".join(item.content for item in results), status=status, metrics=metrics)

    async def _handle_price_history(
        self,
        payload: PriceHistoryToolArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        started_at = time.perf_counter()
        symbols = payload.symbols or (payload.symbol,)

        async def one(symbol: str, remaining: float) -> HistoryResult:
            async with asyncio.timeout(remaining):
                return await self._execute_price_history_tool(
                    symbol=symbol, mode=payload.mode, interval=payload.interval, outputsize=payload.outputsize,
                    start_date=payload.start_date, end_date=payload.end_date,
                )

        results = await market_batch(
            symbols, one, concurrency=3, timeout=HISTORY_BATCH_TIMEOUT_SECONDS,
            unavailable=lambda symbol, reason: HistoryResult(f"Price history for `{symbol}` unavailable: {reason}."),
        )
        result = "\n\n".join(item.content for item in results)
        successes = sum(item.success for item in results)
        providers = sorted({item.provider for item in results if item.success})
        metrics = {
            "price_history_ms": elapsed_ms(started_at),
            "price_history_count": 1,
            "price_history_symbol_count": len(symbols),
            "price_history_success_symbol_count": successes,
            "price_history_failed_symbol_count": len(symbols) - successes,
            "price_history_fallback_symbol_count": sum(item.provider in {"yahoo", "stockscan"} for item in results),
            "market_data_provider": ",".join(providers) or "unavailable",
            "price_history_provider": ",".join(providers) or "unavailable",
            "price_history_symbol": payload.symbol,
            "price_history_symbols": ", ".join(symbols),
            "price_history_mode": payload.mode,
            "price_history_interval": "1day" if payload.mode == "extrema" else payload.interval,
            "price_history_status": "ok" if successes == len(symbols) else "partial" if successes else "http_error",
            "price_history_error": " | ".join(item.content for item in results if not item.success)[:500],
        }
        status = ToolStatus.OK if successes else ToolStatus.ERROR
        return ToolExecutionResult(content=result, status=status, metrics=metrics)

    async def _handle_annual_performance(
        self,
        payload: AnnualPerformanceToolArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        start_year = payload.start_year or datetime.now(timezone.utc).year - 6
        started_at = time.perf_counter()
        results = await self._execute_annual_performance_tool(
            symbols=list(payload.symbols),
            start_year=start_year,
        )
        return ToolExecutionResult("\n\n".join(item.content for item in results),
            ToolStatus.OK if any(item.success for item in results) else ToolStatus.ERROR, metrics={
            "annual_performance_ms": elapsed_ms(started_at),
            "annual_performance_count": 1,
            "annual_performance_symbol_count": len(payload.symbols),
            "annual_performance_symbols": ", ".join(payload.symbols),
            "market_data_provider": "yahoo",
        })

    async def _handle_channel_context(
        self,
        payload: ChannelContextToolArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        started_at = time.perf_counter()
        result = await self._execute_get_channel_context_tool(
            mode=payload.mode,
            multiplier=payload.multiplier,
            expand=payload.expand,
            guild_id=context.guild_id,
            channel_id=context.channel_id,
            user_id=context.user_id,
            source_message_id=context.source_message_id,
        )
        result.metrics.update(
            channel_context_fetch_ms=elapsed_ms(started_at), channel_context_fetch_count=1,
            channel_context_mode=payload.mode, channel_context_multiplier=payload.multiplier,
            channel_context_expand="yes" if payload.expand else "no",
            channel_context_status="ok" if result.status == ToolStatus.OK else "unavailable",
        )
        return result

    async def _handle_image_search(
        self,
        payload: ImageSearchArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        started_at = time.perf_counter()
        result = await self._execute_image_search_tool(query=payload.query)
        result.metrics.update(image_search_ms=elapsed_ms(started_at), image_search_query_count=1)
        return result

    async def _handle_url_extract(
        self,
        payload: UrlExtractToolArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        started_at = time.perf_counter()
        result = await self._execute_extract_url_tool(url=payload.url, query=payload.query)
        result.metrics.update(url_extract_ms=elapsed_ms(started_at), url_extract_count=1)
        return result

    async def _handle_browser_extract(
        self,
        payload: BrowserExtractToolArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        started_at = time.perf_counter()
        result = await self._execute_browser_extract_tool(
            url=payload.url,
            query=payload.query,
            headed=payload.headed,
        )
        result.metrics.update(browser_extract_ms=elapsed_ms(started_at), browser_extract_count=1,
                              browser_extract_headed="yes" if payload.headed else "no")
        return result

    async def _handle_youtube_transcript(
        self,
        payload: YouTubeTranscriptToolArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        started_at = time.perf_counter()
        result = await self._execute_youtube_transcript_tool(
            url=payload.url,
            query=payload.query,
            guild_id=context.guild_id,
            channel_id=context.channel_id,
            user_id=context.user_id,
        )
        result.metrics.update(youtube_transcript_ms=elapsed_ms(started_at), youtube_transcript_count=1,
                              youtube_transcript_status=result.status.value)
        return result

    async def _handle_python(
        self,
        payload: PythonArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        started_at = time.perf_counter()
        result = await self._execute_python_tool(code=payload.code)
        result.metrics.update(python_exec_ms=elapsed_ms(started_at), python_exec_count=1,
                              python_exec_status=result.status.value)
        return result

    async def _handle_report_issue(
        self,
        payload: IssueArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        if context.guild_id is None or context.channel_id is None or context.source_message_id is None:
            return _error("Response issue logging is available only for a Discord server message.")

        from nycti.feedback import record_response_feedback
        from nycti.formatting import format_discord_message_link

        cache = getattr(self.bot, "_response_diagnostic_cache", None)
        if cache is None:
            return _error("No recent response diagnostics were available to log.")
        started_at = time.perf_counter()
        result = await record_response_feedback(
            self.bot,
            database=self.database,
            debug_channel_id=getattr(self.settings, "error_debug_channel_id", None),
            persist_snapshots=bool(
                getattr(self.settings, "persist_bad_bot_diagnostics", False)
            ),
            cache=cache,
            guild_id=context.guild_id,
            channel_id=context.channel_id,
            feedback_message_id=context.source_message_id,
            feedback_message_url=format_discord_message_link(
                guild_id=context.guild_id,
                channel_id=context.channel_id,
                message_id=context.source_message_id,
            ),
            feedback_user_id=context.user_id,
            feedback_text=f"Nycti self-report: {payload.reason}",
            allow_latest=True,
        )
        metrics = {
            "response_issue_log_ms": elapsed_ms(started_at),
            "response_issue_log_count": int(result.logged),
        }
        if not result.found:
            return _error(
                "No recent Nycti response diagnostics were available to log. Continue correcting the answer.",
                metrics=metrics,
            )
        if not result.logged:
            return _error(
                "The prior response was found, but its diagnostics could not be archived or sent. Continue correcting the answer.",
                metrics=metrics,
            )
        return ToolExecutionResult(
            content="The previous Nycti response was logged for review. Now correct the answer without dwelling on the log.",
            status=ToolStatus.OK,
            metrics=metrics,
        )

    async def _handle_create_reminder(
        self,
        payload: ReminderToolArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        started_at = time.perf_counter()
        result = await self._propose_create_reminder_tool(
            guild_id=context.guild_id,
            channel_id=context.channel_id,
            user_id=context.user_id,
            source_message_id=context.source_message_id,
            reminder_text=payload.message,
            remind_at_text=payload.remind_at,
        )
        return _proposal_result(result, "create_reminder", started_at)

    async def _handle_send_message(
        self,
        payload: ChannelMessageToolArguments,
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        started_at = time.perf_counter()
        result = await self._propose_send_channel_message_tool(
            guild_id=context.guild_id,
            request_channel_id=context.channel_id,
            user_id=context.user_id,
            source_message_id=context.source_message_id,
            channel_target=payload.channel,
            message_text=payload.message,
        )
        return _proposal_result(result, "send_channel_message", started_at)


def _error(
    content: str,
    *,
    retryable: bool = False,
    metrics: dict[str, int | str] | None = None,
) -> ToolExecutionResult:
    return ToolExecutionResult(
        content=content,
        status=ToolStatus.ERROR,
        metrics=metrics or {},
        retryable=retryable,
    )


def _proposal_result(result: ActionProposal | str, kind: str, started_at: float) -> ToolExecutionResult:
    proposed = isinstance(result, ActionProposal)
    return ToolExecutionResult(
        render_action_proposal_card(result) if proposed else result,
        ToolStatus.OK if proposed else ToolStatus.ERROR,
        metrics={
            "action_proposal_ms": elapsed_ms(started_at), "action_proposal_attempt_count": 1,
            "action_proposal_count": int(proposed), "action_proposal_kind": kind,
        },
    )
