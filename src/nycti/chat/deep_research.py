"""Bounded read-only web research: plan -> parallel search -> rank -> extract -> reduce -> outcomes."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import time
from typing import TYPE_CHECKING, Awaitable, Callable, Iterable, Literal, TypeVar

from nycti.chat.research_evidence import (
    ResearchSource,
    cap_text,
    compact,
    evidence_excerpt,
    extracted_content,
    normalize_sources,
    parse_reduction,
    rank_sources,
    render_evidence,
    select_sources,
    source_payload,
)
from nycti.chat.run_state import ToolExecutionResult, ToolOutcome, ToolStatus
from nycti.llm.tool_calls import LLMToolCall
from nycti.chat.search_policy import web_search_options_for_query
from nycti.llm.payloads import parse_json_object_payload
from nycti.llm.types import LLMUsage, TextModel
from nycti.tavily.models import TavilySearchResponse

if TYPE_CHECKING:
    from nycti.tavily.client import TavilyClient

_T = TypeVar("_T")

PLAN_FEATURE = "deep_research_plan"
REDUCE_FEATURE = "deep_research_reduce"
PLAN_MAX_TOKENS = 320
REDUCE_MAX_TOKENS = 480
MAX_REDUCTION_INPUT_CHARS = 8_000
_FALLBACK_SUFFIXES = (
    "primary sources official evidence",
    "independent evidence limitations counterarguments",
    "latest data methodology comparison",
    "expert analysis conflicting findings",
)
_PLAN_PROMPT = (
    "Decompose a rigorous research question into focused web searches. "
    "Current UTC date: {date}. "
    "Return JSON only: {{\"queries\":[...]}} with {low} "
    "to {high} concise, non-overlapping queries. "
    "Include relevant dates, versions, entities, comparison dimensions, "
    "primary-source terms, and a countercheck where useful. When a named "
    "publisher or organization has a confidently known domain, make at "
    "least one first-party `site:<publisher-domain>` query. Prefer official "
    "release notes, documentation, filings, reports, system cards, or "
    "announcements over community and forum pages. Do not answer the "
    "question and do not call tools."
)
_REDUCE_PROMPT = (
    "Reduce bounded web evidence for another assistant. Use only the "
    "provided excerpts. Return JSON only with `summary` and `source_ids`. "
    "The summary must be concise, preserve conflicts/uncertainty, cite "
    "claims with the supplied IDs like [S1], and contain no URLs. "
    "source_ids must contain only IDs that materially support it. Do not "
    "answer beyond the evidence and do not call tools."
)


@dataclass(frozen=True, slots=True)
class DeepResearchConfig:
    economy_model: str
    min_queries: int = 2
    max_queries: int = 4
    max_results_per_query: int = 4
    max_sources_per_query: int = 3
    max_extracts: int = 6
    max_question_chars: int = 4_000
    max_query_chars: int = 240
    max_source_excerpt_chars: int = 900
    max_extracted_chars: int = 1_800
    max_reduction_chars: int = 1_200
    max_outcome_chars: int = 6_000
    model_timeout_seconds: float = 8.0
    search_timeout_seconds: float = 12.0
    extract_timeout_seconds: float = 10.0
    overall_timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        if not self.economy_model.strip():
            raise ValueError("economy_model must not be blank")
        if not 2 <= self.min_queries <= self.max_queries <= 4:
            raise ValueError("query bounds must satisfy 2 <= min_queries <= max_queries <= 4")
        if not 1 <= self.max_results_per_query <= 8:
            raise ValueError("max_results_per_query must be between 1 and 8")
        if not 1 <= self.max_sources_per_query <= self.max_results_per_query:
            raise ValueError("max_sources_per_query must be between 1 and max_results_per_query")
        if not 1 <= self.max_extracts <= 8:
            raise ValueError("max_extracts must be between 1 and 8")
        for name, minimum in (
            ("max_question_chars", 200), ("max_query_chars", 40), ("max_source_excerpt_chars", 120),
            ("max_extracted_chars", 240), ("max_reduction_chars", 160), ("max_outcome_chars", 800),
        ):
            if getattr(self, name) < minimum:
                raise ValueError(f"{name} must be at least {minimum}")
        for name in ("model", "search", "extract", "overall"):
            if getattr(self, f"{name}_timeout_seconds") <= 0:
                raise ValueError(f"{name}_timeout_seconds must be positive")


@dataclass(frozen=True, slots=True)
class DeepResearchModelCall:
    stage: str
    feature: str
    model: str
    status: str
    latency_ms: int
    usage: LLMUsage | None = None
    query: str = ""
    error: str = ""


@dataclass(frozen=True, slots=True)
class DeepResearchSearchCall:
    query: str
    status: str
    latency_ms: int
    result_count: int
    error: str = ""


@dataclass(frozen=True, slots=True)
class DeepResearchExtractCall:
    source_url: str
    status: str
    latency_ms: int
    content_chars: int
    used_snippet_fallback: bool
    error: str = ""


def _failure_count(
    *groups: Iterable[DeepResearchModelCall | DeepResearchSearchCall | DeepResearchExtractCall],
) -> int:
    return sum(call.status != "ok" for calls in groups for call in calls)


@dataclass(frozen=True, slots=True)
class DeepResearchResult:
    question: str
    queries: tuple[str, ...]
    outcomes: tuple[ToolOutcome, ...]
    model_calls: tuple[DeepResearchModelCall, ...]
    search_calls: tuple[DeepResearchSearchCall, ...]
    extract_calls: tuple[DeepResearchExtractCall, ...]
    used_fallback: bool

    @property
    def usages(self) -> tuple[LLMUsage, ...]:
        return tuple(call.usage for call in self.model_calls if call.usage is not None)

    @property
    def has_evidence(self) -> bool:
        return any(
            o.result.status == ToolStatus.OK and bool(o.result.content.strip()) and bool(o.result.provenance)
            for o in self.outcomes
        )

    @property
    def status(self) -> str:
        if self.has_evidence:
            partial = self.used_fallback or _failure_count(self.search_calls, self.extract_calls, self.model_calls) > 0
            return "partial" if partial else "ok"
        if any(c.status in {"error", "timeout", "unavailable", "skipped"} for c in self.search_calls):
            return "error"
        return "empty"

    @property
    def metrics(self) -> dict[str, int | str]:
        return {
            "deep_research_status": self.status,
            "deep_research_query_count": len(self.queries),
            "deep_research_successful_query_count": sum(o.result.status == ToolStatus.OK for o in self.outcomes),
            "deep_research_source_count": len({url for o in self.outcomes for url in o.result.provenance}),
            "deep_research_search_failure_count": sum(
                c.status not in {"ok", "empty"} for c in self.search_calls
            ),
            "deep_research_search_empty_count": sum(c.status == "empty" for c in self.search_calls),
            "deep_research_extract_count": len(self.extract_calls),
            "deep_research_extract_failure_count": _failure_count(self.extract_calls),
            "deep_research_snippet_fallback_count": sum(c.used_snippet_fallback for c in self.extract_calls),
            "deep_research_model_call_count": len(self.model_calls),
            "deep_research_model_failure_count": _failure_count(self.model_calls),
            "deep_research_reduction_fallback_count": _failure_count(
                c for c in self.model_calls if c.stage == "reduction"
            ),
            "deep_research_used_fallback": "yes" if self.used_fallback else "no",
        }


@dataclass(frozen=True, slots=True)
class _Reduction:
    summary: str
    selected_ids: tuple[str, ...]
    call: DeepResearchModelCall


class WebResearchService:
    """Run a bounded, read-only web-research fan-out using an economy model."""

    def __init__(
        self, *, llm_client: TextModel, tavily_client: TavilyClient, config: DeepResearchConfig,
    ) -> None:
        self.llm_client = llm_client
        self.tavily_client = tavily_client
        self.config = config

    async def research(
        self, question: str, *, timeout_seconds: float | None = None, usage_records: list[LLMUsage] | None = None,
    ) -> DeepResearchResult:
        cfg = self.config
        question = cap_text(compact(question), cfg.max_question_chars)
        if not question:
            raise ValueError("research question must not be blank")
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        budget = min(cfg.overall_timeout_seconds, timeout_seconds or cfg.overall_timeout_seconds)
        deadline = time.perf_counter() + budget

        # 1. Plan, then search every query in parallel.
        queries, plan_call, plan_fallback = await self._plan(question, deadline, usage_records)
        searches = await asyncio.gather(*(self._search(i, q, deadline) for i, q in enumerate(queries)))

        # 2. Rank unique sources globally; each query keeps its top-ranked sources.
        ranking = rank_sources(queries, [sources for sources, _ in searches], cfg.max_sources_per_query)

        # 3. Extract the globally best sources; snippets remain the fallback evidence.
        extracts = await asyncio.gather(*(
            self._extract(source, ranking.focus_query[source.canonical_url], deadline)
            for source in ranking.ranked[: cfg.max_extracts]
        ))
        extract_calls = tuple(call for _, call in extracts)
        extracted = {
            source.canonical_url: content
            for source, (content, _) in zip(ranking.ranked, extracts) if content
        }
        evidence = [
            tuple(s for s in sources if evidence_excerpt(s, extracted))
            for sources in ranking.per_query
        ]

        # 4. Reduce each query with evidence in parallel, then render outcomes.
        reduced_indexes = [i for i, sources in enumerate(evidence) if sources]
        reductions = dict(zip(reduced_indexes, await asyncio.gather(*(
            self._reduce(queries[i], evidence[i], extracted, deadline, usage_records) for i in reduced_indexes
        ))))
        extract_failures = _failure_count(extract_calls)
        outcomes = tuple(
            self._outcome(
                i, call, evidence[i], extracted, reductions.get(i),
                plan_fallback=plan_fallback, extract_failures=extract_failures,
            )
            for i, (_, call) in enumerate(searches)
        )
        search_calls = tuple(call for _, call in searches)
        reduction_calls = tuple(r.call for r in reductions.values())
        return DeepResearchResult(
            question=question,
            queries=queries,
            outcomes=outcomes,
            model_calls=(plan_call, *reduction_calls),
            search_calls=search_calls,
            extract_calls=extract_calls,
            used_fallback=plan_fallback or _failure_count(search_calls, extract_calls, reduction_calls) > 0,
        )

    async def _model_call(
        self, stage: Literal["planning", "reduction"], system: str, content: str, deadline: float,
        usage_records: list[LLMUsage] | None, query: str = "",
    ) -> tuple[str, DeepResearchModelCall]:
        model = self.config.economy_model
        planning = stage == "planning"
        feature = PLAN_FEATURE if planning else REDUCE_FEATURE
        available = getattr(self.llm_client, "is_model_available", None)
        if (
            _stage_timeout(deadline, self.config.model_timeout_seconds) is not None
            and callable(available) and not available(model)
        ):
            status, error, result, latency = "unavailable", "model_unavailable", None, 0
        else:
            status, error, result, latency = await _bounded(
                deadline,
                self.config.model_timeout_seconds,
                lambda timeout: self.llm_client.complete_chat(
                    model=model,
                    feature=feature,
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": content}],
                    max_tokens=PLAN_MAX_TOKENS if planning else REDUCE_MAX_TOKENS,
                    temperature=0,
                    request_timeout_seconds=timeout,
                    request_max_retries=0,
                ),
            )
        if result is not None and usage_records is not None:
            usage_records.append(result.usage)
        call = DeepResearchModelCall(
            stage=stage, feature=feature, model=model, status=status, latency_ms=latency,
            usage=result.usage if result is not None else None, query=query, error=error,
        )
        return (result.text if result is not None else ""), call

    async def _plan(
        self, question: str, deadline: float, usage_records: list[LLMUsage] | None,
    ) -> tuple[tuple[str, ...], DeepResearchModelCall, bool]:
        cfg = self.config
        system = _PLAN_PROMPT.format(
            date=datetime.now(timezone.utc).date().isoformat(), low=cfg.min_queries, high=cfg.max_queries,
        )
        text, call = await self._model_call("planning", system, question, deadline, usage_records)
        planned: tuple[str, ...] = ()
        if call.status == "ok":
            payload = parse_json_object_payload(text)
            raw = payload.get("queries") if payload is not None else None
            if isinstance(raw, list):
                planned = _unique_queries(
                    (cap_text(compact(str(value)), cfg.max_query_chars) for value in raw), cfg.max_queries,
                )
            if len(planned) >= cfg.min_queries:
                return planned, call, False
            call = replace(call, status="invalid", error="invalid_query_plan")
        fallback = (
            cap_text(question, cfg.max_query_chars),
            *(
                f"{cap_text(question, max(cfg.max_query_chars - len(suffix) - 1, 1))} {suffix}".strip()
                for suffix in _FALLBACK_SUFFIXES
            ),
        )
        return _unique_queries((*planned, *fallback), cfg.min_queries), call, True

    async def _search(
        self, index: int, query: str, deadline: float,
    ) -> tuple[tuple[ResearchSource, ...], DeepResearchSearchCall]:
        cfg = self.config

        async def run(_timeout: float) -> TavilySearchResponse:
            options = web_search_options_for_query(
                query, configured_depth=getattr(self.tavily_client, "search_depth", ""),
            )
            return await self.tavily_client.search(
                query,
                max_results=cfg.max_results_per_query,
                search_depth=options.get("search_depth"),
                topic=options.get("topic"),
                time_range=options.get("time_range"),
            )

        status, error, response, latency = await _bounded(deadline, cfg.search_timeout_seconds, run)
        sources = normalize_sources(
            tuple(response.results) if response is not None else (), index,
            max_results_per_query=cfg.max_results_per_query, max_excerpt_chars=cfg.max_source_excerpt_chars,
        )
        if status == "ok" and not sources:
            status = "empty"
        return sources, DeepResearchSearchCall(query, status, latency, len(sources), error)

    async def _extract(
        self, source: ResearchSource, focus_query: str, deadline: float,
    ) -> tuple[str, DeepResearchExtractCall]:
        status, error, response, latency = await _bounded(
            deadline,
            self.config.extract_timeout_seconds,
            lambda _timeout: self.tavily_client.extract(source.url, query=focus_query, chunks_per_source=3),
        )
        content = ""
        if response is not None:
            content = extracted_content(response.results, source, self.config.max_extracted_chars)
            status = "ok" if content else "empty"
        return content, DeepResearchExtractCall(
            source_url=source.url,
            status=status,
            latency_ms=latency,
            content_chars=len(content),
            used_snippet_fallback=status != "ok" and bool(source.snippet),
            error=error,
        )

    async def _reduce(
        self, query: str, sources: tuple[ResearchSource, ...], extracted: dict[str, str], deadline: float,
        usage_records: list[LLMUsage] | None,
    ) -> _Reduction:
        prefix = "Focus query:\n" + query + "\n\nEvidence JSON:\n"
        payload = source_payload(sources, extracted, MAX_REDUCTION_INPUT_CHARS - len(prefix))
        fallback_ids = tuple(entry["source_id"] for entry in payload)
        text, call = await self._model_call(
            "reduction", _REDUCE_PROMPT, prefix + json.dumps(payload, ensure_ascii=False), deadline, usage_records, query,
        )
        if call.status == "ok":
            summary, selected = parse_reduction(text, fallback_ids, self.config.max_reduction_chars)
            if summary and selected:
                return _Reduction(summary, selected, call)
            call = replace(call, status="invalid", error="invalid_reduction")
        return _Reduction("", fallback_ids, call)

    def _outcome(
        self,
        index: int,
        search: DeepResearchSearchCall,
        sources: tuple[ResearchSource, ...],
        extracted: dict[str, str],
        reduction: _Reduction | None,
        *,
        plan_fallback: bool,
        extract_failures: int,
    ) -> ToolOutcome:
        metrics: dict[str, int | str] = {
            "deep_research_query_index": index + 1,
            "deep_research_search_status": search.status,
            "deep_research_result_count": len(sources),
            "deep_research_planning_fallback": "yes" if plan_fallback else "no",
            "deep_research_extract_failure_count": extract_failures,
        }

        def outcome(
            status: ToolStatus, content: str, *, retryable: bool = False, provenance: tuple[str, ...] = (),
        ) -> ToolOutcome:
            arguments = json.dumps({"query": search.query}, sort_keys=True, separators=(",", ":"))
            return ToolOutcome(
                LLMToolCall(f"deep-research-{index + 1}", "deep_research", arguments),
                ToolExecutionResult(content, status, metrics=metrics, provenance=provenance, retryable=retryable),
                latency_ms=search.latency_ms,
            )

        label = f"Deep research search for `{search.query}`"
        if not sources:
            if search.status in {"ok", "empty"}:
                return outcome(ToolStatus.EMPTY, f"{label} returned no usable sources.")
            return outcome(
                ToolStatus.ERROR, f"{label} failed ({search.error or search.status}).", retryable=True,
            )
        selected = select_sources(sources, reduction.selected_ids if reduction is not None else ())
        content, included = render_evidence(
            search.query, sources, selected, extracted,
            reduction.summary if reduction is not None else "", self.config.max_outcome_chars,
        )
        if not included:
            return outcome(ToolStatus.EMPTY, f"{label} returned no bounded evidence.")
        metrics.update({
            "deep_research_source_count": len(included),
            "deep_research_reduction_status": reduction.call.status if reduction is not None else "not_run",
            "deep_research_snippet_source_count": sum(s.canonical_url not in extracted for s in included),
            "deep_research_model": self.config.economy_model,
        })
        return outcome(ToolStatus.OK, content, provenance=tuple(s.url for s in included))


async def _bounded(
    deadline: float, stage_limit: float, start: Callable[[float], Awaitable[_T]],
) -> tuple[str, str, _T | None, int]:
    """Run one stage within its own and the overall deadline: (status, error, value, latency_ms)."""
    timeout = _stage_timeout(deadline, stage_limit)
    if timeout is None:
        return "skipped", "overall_timeout", None, 0
    started_at = time.perf_counter()
    try:
        value = await asyncio.wait_for(start(timeout), timeout=timeout)
    except TimeoutError:
        return "timeout", "TimeoutError", None, _elapsed_ms(started_at)
    except Exception as exc:
        return "error", type(exc).__name__, None, _elapsed_ms(started_at)
    return "ok", "", value, _elapsed_ms(started_at)


def _unique_queries(candidates: Iterable[str], limit: int) -> tuple[str, ...]:
    values: list[str] = []
    for query in candidates:
        if query and query.casefold() not in {value.casefold() for value in values}:
            values.append(query)
            if len(values) >= limit:
                break
    return tuple(values)


def _stage_timeout(deadline: float, stage_limit: float) -> float | None:
    remaining = deadline - time.perf_counter()
    return None if remaining <= 0.001 else min(stage_limit, remaining)


def _elapsed_ms(started_at: float) -> int:
    return max(round((time.perf_counter() - started_at) * 1_000), 0)
