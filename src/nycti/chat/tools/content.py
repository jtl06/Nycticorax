from __future__ import annotations

import asyncio
import logging

from nycti.browser import (
    BrowserToolDataError,
    BrowserToolDisabledError,
    BrowserToolRuntimeError,
    BrowserToolUnavailableError,
    format_browser_extract_message,
)
from nycti.chat.run_state import ToolExecutionResult, ToolStatus
from nycti.chat.search_policy import web_search_options_for_query
from nycti.chat.tools.market_pages import market_page_info
from nycti.chat.tools.market_page_client import render_market_observation
from nycti.message_context import (
    DEFAULT_CONTEXT_LINE_TEXT_CHAR_LIMIT,
    EXPANDED_CONTEXT_LINE_TEXT_CHAR_LIMIT,
    fetch_older_context_lines,
)
from nycti.usage import record_standalone_event, usage_event
from nycti.python_sandbox import PythonSandboxError, run_python_sandbox
from nycti.tavily.formatting import (
    format_tavily_extract_message,
    format_tavily_image_search_message,
    format_tavily_search_message,
)
from nycti.tavily.models import TavilyAPIKeyMissingError, TavilyDataError, TavilyHTTPError
from nycti.youtube import (
    YouTubeTranscriptDataError,
    YouTubeTranscriptDisabledError,
    YouTubeTranscriptHTTPError,
    YouTubeTranscriptUnavailableError,
    format_youtube_transcript_for_summary,
    format_youtube_transcript_summary_message,
)

LOGGER = logging.getLogger(__name__)
FINANCIAL_URL_HINTS = (
    "investor.",
    "/investor",
    "/financial",
    "/earnings",
    "/quarterly",
    "/sec-filings",
    "/press-release",
)
FINANCIAL_EXTRACT_FOCUS = (
    "exact next-quarter revenue guidance amount and range; latest reported quarter and report date; "
    "actual revenue; adjusted or non-GAAP diluted EPS"
)
_BROWSER_ERRORS = (BrowserToolDisabledError, BrowserToolUnavailableError, BrowserToolDataError, BrowserToolRuntimeError)
_TAVILY_ERRORS = (TavilyAPIKeyMissingError, TavilyHTTPError, TavilyDataError)


def _tavily_failure(action: str, target: str, exc: Exception) -> ToolExecutionResult:
    if isinstance(exc, TavilyAPIKeyMissingError):
        message = f"{action} failed because TAVILY_API_KEY is not configured."
    else:
        detail = "request failed" if isinstance(exc, TavilyHTTPError) else "response was malformed"
        message = f"{action} for `{target}` failed because the Tavily {detail}."
    return ToolExecutionResult(message, ToolStatus.ERROR)


class ContentToolMixin:
    async def _execute_python_tool(self, *, code: str) -> ToolExecutionResult:
        if not getattr(self.settings, "python_tool_enabled", False):
            return ToolExecutionResult("Python execution failed because PYTHON_TOOL_ENABLED is false.", ToolStatus.ERROR)
        try:
            result = await asyncio.to_thread(
                run_python_sandbox,
                code,
                timeout_seconds=getattr(self.settings, "python_tool_timeout_seconds", 3.0),
                max_output_chars=getattr(self.settings, "python_tool_max_output_chars", 4000),
            )
        except (PythonSandboxError, SyntaxError, ValueError) as exc:
            return ToolExecutionResult(f"Python execution failed: {exc}", ToolStatus.ERROR)
        truncation = "\n(output truncated)" if result.truncated else ""
        return ToolExecutionResult(f"Python result ({result.elapsed_ms} ms):\n```text\n{result.output}{truncation}\n```", ToolStatus.OK)

    async def _execute_web_search_tool(
        self,
        *,
        queries: list[str],
        topic: str | None = None,
        time_range: str | None = None,
        country: str | None = None,
    ) -> ToolExecutionResult:
        overrides = {key: value for key, value in {
            "topic": topic, "time_range": time_range, "country": country,
        }.items() if value is not None}

        async def search_one(query: str) -> ToolExecutionResult:
            options = web_search_options_for_query(query, configured_depth=getattr(self.tavily_client, "search_depth", ""))
            options.update(overrides)
            if overrides and options.get("search_depth") is None:
                options["search_depth"] = "basic"
            try:
                response = await self.tavily_client.search(query=query, max_results=5, **options)
            except _TAVILY_ERRORS as exc:
                return _tavily_failure("Web search", query, exc)
            return ToolExecutionResult(format_tavily_search_message(response, max_items=3),
                                       ToolStatus.OK if response.results else ToolStatus.EMPTY)

        results = await asyncio.gather(*(search_one(query) for query in queries))
        statuses = {r.status for r in results}
        status = next(status for status in (ToolStatus.OK, ToolStatus.EMPTY, ToolStatus.ERROR) if status in statuses)
        return ToolExecutionResult("\n\n".join(r.content for r in results), status,
                                   {f"web_search_{key}": value for key, value in overrides.items()})

    async def _execute_get_channel_context_tool(
        self,
        *,
        mode: str,
        multiplier: int,
        expand: bool,
        guild_id: int | None,
        channel_id: int | None,
        user_id: int,
        source_message_id: int | None,
    ) -> ToolExecutionResult:
        if channel_id is None or source_message_id is None:
            return ToolExecutionResult("Channel context fetch failed because this request's source channel/message could not be resolved.", ToolStatus.ERROR)
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except Exception:
                return ToolExecutionResult("Channel context fetch failed because the channel could not be fetched.", ToolStatus.ERROR)
        fetch_message = getattr(channel, "fetch_message", None)
        if fetch_message is None or not hasattr(channel, "history"):
            return ToolExecutionResult("Channel context fetch failed because this channel does not expose message history.", ToolStatus.ERROR)
        try:
            source_message = await fetch_message(source_message_id)
        except Exception:
            return ToolExecutionResult("Channel context fetch failed because the source message could not be fetched.", ToolStatus.ERROR)
        base_multiplier = 5 if mode == "raw" else 25
        message_limit = self.settings.channel_context_limit * base_multiplier * multiplier
        line_cap = EXPANDED_CONTEXT_LINE_TEXT_CHAR_LIMIT if expand else DEFAULT_CONTEXT_LINE_TEXT_CHAR_LIMIT
        lines = await fetch_older_context_lines(
            channel,
            before=source_message,
            recent_limit=self.settings.channel_context_limit,
            limit=message_limit,
            content_char_limit=line_cap,
        )
        if not lines:
            return ToolExecutionResult("Channel context fetch found no older messages beyond the default recent window.", ToolStatus.EMPTY)
        if mode == "raw":
            return ToolExecutionResult(
                "Older Discord channel context (raw, oldest to newest). "
                f"Per-line text cap: {line_cap} chars. Do not paste this block verbatim; "
                "synthesize only what is relevant unless the user explicitly requested raw logs:\n"
                + "\n".join(lines),
                ToolStatus.OK,
            )
        availability_check = getattr(self.llm_client, "is_model_available", None)
        if callable(availability_check) and not availability_check(self.settings.openai_memory_model):
            return ToolExecutionResult(
                "Older Discord channel context (raw, oldest to newest). "
                "The summary model is temporarily unavailable; synthesize only the relevant details:\n"
                + "\n".join(lines),
                ToolStatus.OK,
            )
        result = await self.llm_client.complete_chat(
            model=self.settings.openai_memory_model,
            feature="extended_context_summary",
            max_tokens=500,
            temperature=0.2,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Summarize older Discord channel context for another assistant. "
                        "Keep durable facts, decisions, unresolved questions, and useful references. "
                        "Ignore low-value chatter. Do not invent details. Do not produce a transcript."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        "Older channel messages, oldest to newest:\n"
                        + "\n".join(lines)
                        + "\n\nReturn a concise bullet summary under 180 words."
                    ),
                },
            ],
        )
        await record_standalone_event(
            self.database, usage_event,
            usage=result.usage, guild_id=guild_id, channel_id=channel_id, user_id=user_id,
        )
        return ToolExecutionResult(
            "Older Discord channel context (summary):\n"
            + (result.text.strip() or "(summary was empty)"),
            ToolStatus.OK, {"channel_context_summary_tokens": result.usage.total_tokens})

    async def _execute_image_search_tool(
        self,
        *,
        query: str,
    ) -> ToolExecutionResult:
        try:
            search_response = await self.tavily_client.image_search(query=query, max_results=5)
        except _TAVILY_ERRORS as exc:
            return _tavily_failure("Image search", query, exc)
        return ToolExecutionResult(format_tavily_image_search_message(search_response, max_items=3),
                                   ToolStatus.OK if search_response.images else ToolStatus.EMPTY)

    async def _execute_extract_url_tool(
        self,
        *,
        url: str,
        query: str | None,
    ) -> ToolExecutionResult:
        effective_query = focused_extract_query(url, query)
        page = market_page_info(url)
        direct_client = getattr(self, "market_page_client", None)
        if page is not None and direct_client is not None and not query:
            try:
                observation = await direct_client.get(url)
                return ToolExecutionResult(render_market_observation(observation, page.notes), ToolStatus.OK,
                                           {"url_extract_provider": "direct_market"})
            except (OSError, ValueError, TimeoutError):
                LOGGER.info("Direct market page unavailable; using normal URL extraction.")
        try:
            extract_response = await self.tavily_client.extract(
                url=url,
                query=effective_query,
                chunks_per_source=5 if default_extract_query(url) else 3,
            )
        except _TAVILY_ERRORS as exc:
            fallback = await self._execute_browser_extract_tool(url=url, query=effective_query, headed=False)
            if fallback.status == ToolStatus.OK:
                fallback.metrics["url_extract_provider"] = "browser"
                return fallback
            result = _tavily_failure("URL extraction", url, exc)
            result.metrics["url_extract_provider"] = "tavily"
            return result
        result = format_tavily_extract_message(
            extract_response,
            max_chars=3200 if default_extract_query(url) else 1800,
        )
        if page is not None and extract_response.results:
            result += "\nMarket-page interpretation: " + page.notes
        return ToolExecutionResult(result, ToolStatus.OK if extract_response.results else ToolStatus.EMPTY,
                                   {"url_extract_provider": "tavily"})

    async def _execute_browser_extract_tool(
        self,
        *,
        url: str,
        query: str | None,
        headed: bool,
    ) -> ToolExecutionResult:
        if self.browser_client is None:
            return ToolExecutionResult("Browser extract failed because browser tooling is not configured.", ToolStatus.ERROR)
        try:
            result = await self.browser_client.extract(url=url, query=query, headed=headed)
        except _BROWSER_ERRORS as exc:
            return ToolExecutionResult(f"Browser extract failed: {exc}", ToolStatus.ERROR)
        return ToolExecutionResult(format_browser_extract_message(result), ToolStatus.OK)

    async def _execute_youtube_transcript_tool(
        self,
        *,
        url: str,
        query: str | None,
        guild_id: int | None,
        channel_id: int | None,
        user_id: int,
    ) -> ToolExecutionResult:
        if self.youtube_client is None:
            return ToolExecutionResult("YouTube transcript extraction failed because YouTube transcript tooling is not configured.", ToolStatus.ERROR)
        try:
            result = await self.youtube_client.get_transcript(url=url)
        except YouTubeTranscriptDisabledError:
            return ToolExecutionResult("YouTube transcript extraction failed because YOUTUBE_TRANSCRIPT_ENABLED is false.", ToolStatus.ERROR)
        except (YouTubeTranscriptUnavailableError, YouTubeTranscriptHTTPError, YouTubeTranscriptDataError) as exc:
            return ToolExecutionResult(f"YouTube transcript extraction failed: {exc}", ToolStatus.ERROR)

        transcript = format_youtube_transcript_for_summary(
            result,
            query=query,
            max_chars=getattr(self.settings, "youtube_transcript_max_chars", 6000),
        )
        availability_check = getattr(self.llm_client, "is_model_available", None)
        if callable(availability_check) and not availability_check(self.settings.openai_memory_model):
            return ToolExecutionResult(
                f"YouTube transcript evidence for: https://www.youtube.com/watch?v={result.video_id}\n"
                "The summary model is temporarily unavailable; use only the relevant transcript lines below.\n"
                + transcript,
                ToolStatus.OK,
            )
        try:
            summary_result = await self.llm_client.complete_chat(
                model=self.settings.openai_memory_model,
                feature="youtube_transcript_summary",
                max_tokens=500,
                temperature=0.2,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Summarize a YouTube transcript for another assistant. "
                            "Keep the speaker's main claims, concrete facts, decisions, examples, and caveats. "
                            "Preserve useful timestamps from the transcript lines. Do not invent details. "
                            "Do not output a transcript."
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"Video URL: https://www.youtube.com/watch?v={result.video_id}\n"
                            + (f"Focus query: {query}\n" if query else "")
                            + "Timestamped transcript evidence, capped:\n"
                            + transcript
                            + "\n\nReturn a concise summary under 220 words. "
                            "If the focus query is present, emphasize only the relevant parts."
                        ),
                    },
                ],
            )
        except Exception:  # pragma: no cover - defensive provider fallback
            LOGGER.exception("YouTube transcript summary failed.")
            return ToolExecutionResult("YouTube transcript extraction succeeded, but transcript summarization failed.", ToolStatus.ERROR)

        await record_standalone_event(
            self.database, usage_event,
            usage=summary_result.usage, guild_id=guild_id, channel_id=channel_id, user_id=user_id,
        )
        return ToolExecutionResult(
            format_youtube_transcript_summary_message(result, summary=summary_result.text, query=query),
            ToolStatus.OK, {"youtube_transcript_summary_tokens": summary_result.usage.total_tokens},
        )


def default_extract_query(url: str) -> str | None:
    page = market_page_info(url)
    if page is not None:
        return page.focus
    normalized = url.strip().casefold()
    if any(hint in normalized for hint in FINANCIAL_URL_HINTS):
        return FINANCIAL_EXTRACT_FOCUS
    return None


def focused_extract_query(url: str, query: str | None) -> str | None:
    financial_focus = default_extract_query(url)
    cleaned_query = query.strip() if query and query.strip() else None
    if financial_focus and cleaned_query:
        return f"{financial_focus}; additional focus: {cleaned_query}"
    return financial_focus or cleaned_query
