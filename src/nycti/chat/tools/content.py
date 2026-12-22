from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging

from nycti.chat.tools import schemas as spec
from nycti.chat.tools.schemas import ToolInput, argument
from nycti.chat.tool_io import RequestScope, SearchRead, ToolExecutionResult, ToolStatus
from nycti.chat.search_policy import web_search_options_for_query
from nycti.chat.tools.market_pages import market_page_info, market_page_url
from nycti.chat.tools.market_page_client import render_market_observation
from nycti.python_sandbox import PythonSandboxError, run_python_sandbox
from nycti.tavily.formatting import (
    format_search_fallback,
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
    "sec.gov/archives/",
    "ir.",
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
_TAVILY_ERRORS = (TavilyAPIKeyMissingError, TavilyHTTPError, TavilyDataError)


MAX_WEB_QUERIES = 4
WEB_TOPICS = ("general", "news", "finance")
WEB_TIME_RANGES = ("day", "week", "month", "year")


def _query_list(payload: dict[str, object]) -> list[str] | None:
    queries = spec.argument_values(payload, "query", "queries")
    normalized: list[str] = []
    seen: set[str] = set()
    for query in queries:
        cleaned = " ".join(query.split())
        key = cleaned.casefold()
        if not cleaned or key in seen:
            continue
        seen.add(key)
        normalized.append(cleaned)
        if len(normalized) >= MAX_WEB_QUERIES:
            break
    return normalized or None


def _tavily(runtime, scope) -> bool:
    return runtime.tavily_client is not None and bool(getattr(runtime.tavily_client, "api_key", True))


def _extract(runtime, scope) -> bool:
    return runtime.market_page_client is not None or _tavily(runtime, scope)


@dataclass(frozen=True, slots=True, kw_only=True)
class WebSearchToolArguments(ToolInput):
    queries: tuple[str, ...] = argument(
        "One to four independent focused searches to run in parallel.",
        minimum=1, maximum=MAX_WEB_QUERIES,
    )
    topic: str | None = argument(
        "Search category, or null. Use finance for current market/sector/company catalysts and news for "
        "other changing public events.",
        choices=WEB_TOPICS, default=None,
    )
    time_range: str | None = argument(
        "Freshness window, or null. Use null for historical facts or an explicit past date.",
        choices=WEB_TIME_RANGES, default=None,
    )
    country: str | None = argument(
        "Optional English country name to boost local sources, such as china. Available only with "
        "topic=general. Write the query itself in the requested local language.", default=None,
    )

    @classmethod
    def normalize(cls, data):
        data["queries"] = _query_list(data)
        for key in ("topic", "time_range", "country"):
            data[key] = (spec.optional_string(data, key) or "").casefold() or None
        if data["country"] and (len(data["country"]) > 80 or data["topic"] not in (None, "general")):
            raise ValueError("country")


@dataclass(frozen=True, slots=True, kw_only=True)
class ImageSearchArguments(ToolInput):
    query: str = argument("The focused image search query.")


@dataclass(frozen=True, slots=True, kw_only=True)
class UrlExtractToolArguments(ToolInput):
    url: str = argument("The exact public URL.", default=None)
    query: str | None = argument("Optional extraction focus.", default=None)
    market_source: str | None = argument(choices=("stockscan", "stockanalysis"), default=None)
    symbol: str | None = argument("US stock ticker for market_source; mutually exclusive with url.", default=None)

    @classmethod
    def normalize(cls, data):
        source, symbol = data.get("market_source"), data.get("symbol")
        url = spec.optional_string(data, "url")
        if source is not None:
            if url or not isinstance(source, str) or not isinstance(symbol, str):
                raise ValueError("market_source")
            data["market_source"] = source.strip().casefold()
            data["url"] = market_page_url(source, symbol)
        elif symbol is not None:
            raise ValueError("symbol")
        if not spec.optional_string(data, "url"):
            raise ValueError("url")


@dataclass(frozen=True, slots=True, kw_only=True)
class YouTubeTranscriptToolArguments(ToolInput):
    url: str = argument("The exact YouTube video URL.")
    query: str | None = argument("Optional transcript focus.", default=None)


@dataclass(frozen=True, slots=True, kw_only=True)
class PythonArguments(ToolInput):
    code: str = argument("Assign the final value to result or print output.")

    @classmethod
    def normalize(cls, data):
        if isinstance(data.get("code"), str):
            data["code"] = data["code"].strip()[:6000]


def _tavily_failure(action: str, target: str, exc: Exception) -> ToolExecutionResult:
    if isinstance(exc, TavilyAPIKeyMissingError):
        message = f"{action} failed because TAVILY_API_KEY is not configured."
    else:
        detail = "request failed" if isinstance(exc, TavilyHTTPError) else "response was malformed"
        message = f"{action} for `{target}` failed because the Tavily {detail}."
    return ToolExecutionResult(message, ToolStatus.ERROR)


async def python(runtime, payload: PythonArguments, context) -> ToolExecutionResult:
    code = payload.code
    if not getattr(runtime.settings, "python_tool_enabled", False):
        return ToolExecutionResult("Python execution failed because PYTHON_TOOL_ENABLED is false.", ToolStatus.ERROR)
    try:
        result = await asyncio.to_thread(
            run_python_sandbox,
            code,
            timeout_seconds=getattr(runtime.settings, "python_tool_timeout_seconds", 3.0),
            max_output_chars=getattr(runtime.settings, "python_tool_max_output_chars", 4000),
        )
    except (PythonSandboxError, SyntaxError, ValueError) as exc:
        return ToolExecutionResult(f"Python execution failed: {exc}", ToolStatus.ERROR)
    truncation = "\n(output truncated)" if result.truncated else ""
    block = f"```text\n{result.output}{truncation}\n```"
    return ToolExecutionResult(f"Python result ({result.elapsed_ms} ms):\n{block}", ToolStatus.OK, fallback_reply=block)


async def web_search(runtime, payload: WebSearchToolArguments, context: RequestScope) -> ToolExecutionResult:
    queries = payload.queries
    topic, time_range, country = payload.topic, payload.time_range, payload.country
    overrides = {key: value for key, value in {
        "topic": topic, "time_range": time_range, "country": country,
    }.items() if value is not None}

    reused = 0
    repeated = 0

    async def search_one(query: str) -> ToolExecutionResult:
        nonlocal reused, repeated
        options = web_search_options_for_query(query, configured_depth=getattr(runtime.tavily_client, "search_depth", ""))
        options.update(overrides)
        if overrides and options.get("search_depth") is None:
            options["search_depth"] = "basic"
        key = (query.casefold(), tuple(sorted(options.items())))
        read = context.web_reads.setdefault(key, SearchRead())
        async with read.lock:
            if read.result is not None:
                reused += 1
                repeated += 1
                return read.result
            try:
                response = await runtime.tavily_client.search(query=query, max_results=5, **options)
            except _TAVILY_ERRORS as exc:
                return _tavily_failure("Web search", query, exc)
            result = ToolExecutionResult(
                format_tavily_search_message(response, max_items=3),
                ToolStatus.OK if response.results else ToolStatus.EMPTY,
                provenance=tuple(item.url for item in response.results[:3]),
                fallback_reply=format_search_fallback(response),
            )
            if response.results:
                # A shared URL alone is not a duplicate: its snippet or date may have changed.
                hits = frozenset((r.url, r.title, r.published_date, r.content) for r in response.results[:3])
                if any(previous.hits == hits for previous in context.web_reads.values()):
                    repeated += 1
                read.hits, read.result = hits, result
            return result

    results = await asyncio.gather(*(search_one(query) for query in queries))
    statuses = {r.status for r in results}
    status = next(status for status in (ToolStatus.OK, ToolStatus.EMPTY, ToolStatus.ERROR) if status in statuses)
    return ToolExecutionResult(
        "\n\n".join(r.content for r in results), status,
        {"web_search_query_count": len(queries) - reused, "web_search_reused_count": reused,
         "web_search_all_repeated": int(repeated == len(queries)),
         **{f"web_search_{key}": value for key, value in overrides.items()}},
        provenance=tuple(dict.fromkeys(url for r in results for url in r.provenance)),
        fallback_reply=next((r.fallback_reply for r in results if r.fallback_reply), ""),
    )


async def image_search(runtime, payload: ImageSearchArguments, context) -> ToolExecutionResult:
    query = payload.query
    try:
        search_response = await runtime.tavily_client.image_search(query=query, max_results=5)
    except _TAVILY_ERRORS as exc:
        return _tavily_failure("Image search", query, exc)
    images = tuple(url for url in (search_response.images or [])[:3]
                   if url.startswith(("http://", "https://")) and not any(c.isspace() for c in url))
    return ToolExecutionResult(
        format_tavily_image_search_message(search_response, max_items=3),
        ToolStatus.OK if images else ToolStatus.EMPTY, provenance=images,
        fallback_reply=images[0] if images else "",
    )


async def url_extract(runtime, payload: UrlExtractToolArguments, context) -> ToolExecutionResult:
    url, query = payload.url, payload.query
    effective_query = focused_extract_query(url, query)
    page = market_page_info(url)
    direct_client = getattr(runtime, "market_page_client", None)
    if page is not None and direct_client is not None and not query:
        try:
            observation = await direct_client.get(url)
            return ToolExecutionResult(render_market_observation(observation, page.notes), ToolStatus.OK,
                                       {"url_extract_provider": "direct_market"})
        except (OSError, ValueError, TimeoutError):
            LOGGER.info("Direct market page unavailable; using normal URL extraction.")
    try:
        extract_response = await runtime.tavily_client.extract(
            url=url,
            query=effective_query,
            chunks_per_source=5 if default_extract_query(url) else 3,
        )
    except _TAVILY_ERRORS as exc:
        failure = _tavily_failure("URL extraction", url, exc)
        failure.metrics["url_extract_provider"] = "tavily"
        return failure
    result = format_tavily_extract_message(
        extract_response,
        max_chars=3200 if default_extract_query(url) else 1800,
    )
    if context is not None and extract_response.results:
        first = extract_response.results[0]
        if first.url.rstrip("/") == url.rstrip("/"):
            context.opened_pages[first.url] = (first.title[:300], " ".join(first.raw_content.split())[:3200])
    if page is not None and extract_response.results:
        result += "\nMarket-page interpretation: " + page.notes
    return ToolExecutionResult(result, ToolStatus.OK if extract_response.results else ToolStatus.EMPTY,
                               {"url_extract_provider": "tavily"})


async def youtube_transcript(runtime, payload: YouTubeTranscriptToolArguments, context) -> ToolExecutionResult:
    url, query = payload.url, payload.query
    if runtime.youtube_client is None:
        return ToolExecutionResult("YouTube transcript extraction failed because YouTube transcript tooling is not configured.", ToolStatus.ERROR)
    try:
        result = await runtime.youtube_client.get_transcript(url=url)
    except YouTubeTranscriptDisabledError:
        return ToolExecutionResult("YouTube transcript extraction failed because YOUTUBE_TRANSCRIPT_ENABLED is false.", ToolStatus.ERROR)
    except (YouTubeTranscriptUnavailableError, YouTubeTranscriptHTTPError, YouTubeTranscriptDataError) as exc:
        return ToolExecutionResult(f"YouTube transcript extraction failed: {exc}", ToolStatus.ERROR)

    transcript = format_youtube_transcript_for_summary(
        result,
        query=query,
        max_chars=getattr(runtime.settings, "youtube_transcript_max_chars", 6000),
    )
    video = f"https://www.youtube.com/watch?v={result.video_id}"
    focus = f"Focus query: {query}\n" if query else ""
    try:
        summary = await context.summarize(
            runtime.llm_client, runtime.settings.openai_memory_model, feature="youtube_transcript_summary",
            system="Summarize a YouTube transcript for another assistant. "
                   "Keep the speaker's main claims, concrete facts, decisions, examples, and caveats. "
                   "Preserve useful timestamps from the transcript lines. Do not invent details. "
                   "Do not output a transcript.",
            prompt=f"Video URL: {video}\n{focus}Timestamped transcript evidence, capped:\n{transcript}\n\n"
                   "Return a concise summary under 220 words. "
                   "If the focus query is present, emphasize only the relevant parts.",
        )
    except Exception:  # pragma: no cover - defensive provider fallback
        LOGGER.exception("YouTube transcript summary failed.")
        return ToolExecutionResult("YouTube transcript extraction succeeded, but transcript summarization failed.", ToolStatus.ERROR)
    if summary is None:
        return ToolExecutionResult(
            f"YouTube transcript evidence for: {video}\n"
            "The summary model is temporarily unavailable; use only the relevant transcript lines below.\n"
            + transcript, ToolStatus.OK,
        )
    return ToolExecutionResult(
        format_youtube_transcript_summary_message(result, summary=summary.text, query=query),
        ToolStatus.OK, {"youtube_transcript_summary_tokens": summary.usage.total_tokens},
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


TOOLS = (
    spec.ToolSpec(
        name=spec.WEB_SEARCH_TOOL_NAME, evidence=spec.Evidence.PUBLIC,
        description=(
            "Search fresh public facts. Batch up to four focused queries. For earnings, look up official issuer IR, "
            "the SEC release exhibit and consensus together; open the release with url_extract for earnings_card. "
            "For catalysts, use topic=finance with company and same-session market or sector queries "
            "together. Distinguish verified causes from forecasts; do not infer a deal's terms. Use local-language "
            "queries for regional research and translate the results. Extract a discovered page only for missing or "
            "conflicting evidence."
        ),
        handler=web_search, metric="web_search", counter="query_count", available=_tavily, read_only=True,
        timeout_seconds=15,
        fallback="If search fails, say fresh web lookup failed and avoid guessing current facts.",
    ),
    spec.ToolSpec(
        name=spec.IMAGE_SEARCH_TOOL_NAME, evidence=spec.Evidence.IMAGE,
        description="Search for direct image URLs when the user wants to see an example.",
        handler=image_search, metric="image_search", counter="query_count", available=_tavily, read_only=True,
        timeout_seconds=15,
        fallback="If image search fails, answer text-only.",
    ),
    spec.ToolSpec(
        name=spec.EXTRACT_URL_TOOL_NAME, evidence=spec.Evidence.PUBLIC,
        description=(
            "Extract a specific public URL, or provide market_source plus a simple US stock symbol instead of url. "
            "stockscan looks up reported ATH and history; stockanalysis looks up regular/pre/post-market quotes. "
            "These are on-demand page observations, not guaranteed live feeds. Use an exact URL for ETFs or other listings."
        ),
        handler=url_extract, metric="url_extract", available=_extract, read_only=True,
        timeout_seconds=20,
        fallback=(
            "If extraction is empty or the URL may be guessed, use web search to locate the exact source URL. "
            "If the exact page is still thin or blocked, summarize from available search context and name the gap."
        ),
    ),
    spec.ToolSpec(
        name=spec.YOUTUBE_TRANSCRIPT_TOOL_NAME, evidence=spec.Evidence.SOURCE,
        description="Extract and summarize a transcript from a specific YouTube video URL.",
        handler=youtube_transcript, metric="youtube_transcript", record_status=True,
        available=lambda r, _: r.youtube_client is not None and bool(r.youtube_client.enabled), read_only=True,
        timeout_seconds=30,
        fallback="If extraction fails, say the transcript was unavailable and do not infer its contents.",
    ),
    spec.ToolSpec(
        name=spec.PYTHON_EXEC_TOOL_NAME,
        description=(
            "Run a small calculation or graph analysis in a restricted Python sandbox. Imports are limited to "
            "math, statistics, numpy, and networkx; files, network, subprocesses, arbitrary modules, and unsafe "
            "load/save APIs remain unavailable."
        ),
        handler=python, metric="python_exec", record_status=True,
        available=lambda r, _: bool(getattr(r.settings, "python_tool_enabled", False)), read_only=True,
        timeout_seconds=8,
        fallback="If Python is disabled or rejected, answer without executing code.",
    ),
)
