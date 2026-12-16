from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

from nycti.chat.deep_research import DeepResearchConfig, WebResearchService
from nycti.llm.types import LLMResult, LLMUsage
from nycti.tavily.models import (
    TavilyExtractResponse,
    TavilyExtractResult,
    TavilySearchResponse,
    TavilySearchResult,
)

QUESTION = "Compare alpha and beta rigorously."
REDUCTION = '{"summary":"The extracted evidence supports the finding [S1].","source_ids":["S1"]}'


def usage(feature: str, model: str = "economy-model") -> LLMUsage:
    return LLMUsage(
        feature=feature, model=model, prompt_tokens=10, completion_tokens=5, total_tokens=15,
        estimated_cost_usd=0.00001,
    )


def primary_and_commentary(query: str) -> list[TavilySearchResult]:
    """A primary-source report plus higher-scored commentary, unique per query."""
    slug = "-".join(query.casefold().split())
    return [
        TavilySearchResult(
            title=f"Official report on {query}", url=f"https://agency.gov/reports/{slug}",
            content=f"Search snippet for {query}.", score=0.8, published_date="2026-07-01",
        ),
        TavilySearchResult(
            title=f"Commentary about {query}", url=f"https://medium.com/{slug}",
            content=f"Secondary discussion for {query}.", score=0.99,
        ),
    ]


class FakeLLM:
    """Economy model: plans `queries` (or raw `plan_text`) and reduces with `reduce_text`."""

    def __init__(
        self,
        queries: tuple[str, ...] = ("official alpha evidence", "independent beta evidence"),
        *,
        plan_text: str | None = None,
        reduce_text: str = REDUCTION,
        reduce_error: type[Exception] | None = None,
        delay: float = 0.0,
    ) -> None:
        self.queries, self.plan_text, self.reduce_text = queries, plan_text, reduce_text
        self.reduce_error, self.delay = reduce_error, delay
        self.calls: list[dict[str, Any]] = []
        self.active_reductions = self.max_active_reductions = 0

    async def complete_chat(self, **kwargs: Any) -> LLMResult:
        self.calls.append(dict(kwargs))
        feature = str(kwargs["feature"])
        await asyncio.sleep(self.delay)
        if feature == "deep_research_plan":
            text = self.plan_text if self.plan_text is not None else json.dumps({"queries": list(self.queries)})
        else:
            if self.reduce_error is not None:
                raise self.reduce_error("reduction unavailable")
            self.active_reductions += 1
            self.max_active_reductions = max(self.max_active_reductions, self.active_reductions)
            await asyncio.sleep(0.01)
            self.active_reductions -= 1
            text = self.reduce_text
        return LLMResult(text=text, usage=usage(feature, str(kwargs["model"])))


class FakeTavily:
    """Search/extract fake with per-query results, failures, slow queries and concurrency tracking."""

    def __init__(
        self,
        results: Callable[[str], list[TavilySearchResult]] = primary_and_commentary,
        *,
        failing: frozenset[str] | set[str] = frozenset(),
        slow: frozenset[str] | set[str] = frozenset(),
        extract_text: Callable[[str], str] = lambda url: f"Extracted evidence from {url}.",
        extract_error: type[Exception] | None = None,
    ) -> None:
        self.results, self.failing, self.slow = results, failing, slow
        self.extract_text, self.extract_error = extract_text, extract_error
        self.searches: list[str] = []
        self.extracted_urls: list[str] = []
        self.responses: dict[str, TavilySearchResponse] = {}
        self.active_searches = self.max_active_searches = 0

    async def search(self, query: str, *, max_results: int = 8, **_kwargs: object) -> TavilySearchResponse:
        self.searches.append(query)
        self.active_searches += 1
        self.max_active_searches = max(self.max_active_searches, self.active_searches)
        try:
            if query in self.slow:
                await asyncio.Future()  # Only the stage deadline may finish this request.
            await asyncio.sleep(0)
            if query in self.failing:
                raise RuntimeError(f"search failed for {query}")
            response = TavilySearchResponse(query=query, results=self.results(query)[:max_results])
            self.responses[query] = response
            return response
        finally:
            self.active_searches -= 1

    async def extract(self, url: str, *, query: str | None = None, **_kwargs: object) -> TavilyExtractResponse:
        self.extracted_urls.append(url)
        await asyncio.sleep(0)
        if self.extract_error is not None:
            raise self.extract_error("extract unavailable")
        text = self.extract_text(url)
        results = [TavilyExtractResult(url=url, title="Official report", raw_content=text)] if text else []
        return TavilyExtractResponse(url=url, query=query, results=results)


def make_service(llm: object, tavily: object, **config: Any) -> WebResearchService:
    return WebResearchService(
        llm_client=llm,  # type: ignore[arg-type]
        tavily_client=tavily,  # type: ignore[arg-type]
        config=DeepResearchConfig(**{"economy_model": "economy-model", **config}),
    )
