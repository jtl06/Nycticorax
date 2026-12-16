from __future__ import annotations

import time
from typing import Any, Mapping, NamedTuple
import unittest

from nycti.chat.deep_research import DeepResearchConfig
from nycti.chat.tool_io import ToolStatus
from nycti.tavily.models import TavilySearchResult
from research_fakes import QUESTION, FakeLLM, FakeTavily, make_service, primary_and_commentary


def _title_only(query: str) -> list[TavilySearchResult]:
    return [TavilySearchResult("A title without evidence", f"https://example.com/{'-'.join(query.split())}", "")]


def _community_first(query: str) -> list[TavilySearchResult]:
    return [
        TavilySearchResult(
            title="Community discussion", url="https://community.vendor.example/latest-model-thread",
            content="A forum discussion of the release.", score=0.99,
        ),
        TavilySearchResult(
            title="Product announcement", url="https://vendor.example/latest-model",
            content="The publisher's product announcement.", score=0.80,
        ),
    ]


class _Case(NamedTuple):
    name: str
    model: tuple[str, ...]
    search: tuple[str, ...]
    outcomes: tuple[ToolStatus, ...]
    status: str
    extracts: tuple[str, ...] = ()
    evidence: str = ""
    llm: Mapping[str, Any] = {}
    tavily: Mapping[str, Any] = {}
    config: Mapping[str, Any] = {}
    metrics: Mapping[str, int] = {}


_OK, _ERROR, _EMPTY = ToolStatus.OK, ToolStatus.ERROR, ToolStatus.EMPTY
DEGRADED_CASES = (
    _Case(
        "invalid reductions keep usage and extracted evidence", ("ok", "invalid", "invalid"), ("ok", "ok"),
        (_OK, _OK), "partial", ("ok",) * 4, "Extracted evidence", llm={"reduce_text": "invalid JSON"},
    ),
    _Case(
        "plan, extract and reduction failures fall back to snippets", ("invalid", "error", "error"), ("ok", "ok"),
        (_OK, _OK), "partial", ("error",) * 4, "Search snippet for",
        llm={"plan_text": "not json", "reduce_error": RuntimeError}, tavily={"extract_error": RuntimeError},
        metrics={
            "deep_research_extract_failure_count": 4,
            "deep_research_reduction_fallback_count": 2,
            "deep_research_snippet_fallback_count": 4,
        },
    ),
    _Case(
        "invalid plan uses bounded deterministic queries", ("invalid", "ok", "ok"), ("ok", "ok"),
        (_OK, _OK), "partial", ("ok",) * 4, "Extracted evidence", llm={"plan_text": "not valid JSON"},
    ),
    _Case(
        "one failed search keeps the remaining evidence", ("ok",) * 3, ("ok", "error", "ok"),
        (_OK, _ERROR, _OK), "partial", ("ok",) * 4, "Extracted evidence",
        llm={"queries": ("working source", "broken source", "another working source")},
        tavily={"failing": {"broken source"}}, metrics={"deep_research_search_failure_count": 1},
    ),
    _Case(
        "slow search times out within its stage limit", ("ok",) * 3, ("ok", "timeout", "ok"),
        (_OK, _ERROR, _OK), "partial", ("ok",) * 4, "Extracted evidence",
        llm={"queries": ("fast source one", "slow source", "fast source two")},
        tavily={"slow": {"slow source"}}, config={"search_timeout_seconds": 0.05, "overall_timeout_seconds": 1.0},
    ),
    _Case(
        "failed searches skip reduction", ("ok",), ("error", "error"), (_ERROR, _ERROR), "error",
        llm={"queries": ("broken source one", "broken source two")},
        tavily={"failing": {"broken source one", "broken source two"}},
    ),
    _Case(
        "title-only hits are never reduced", ("ok",), ("ok", "ok"), (_EMPTY, _EMPTY), "empty", ("empty", "empty"),
        llm={"queries": ("empty source one", "empty source two")},
        tavily={"results": _title_only, "extract_text": lambda url: ""},
    ),
    _Case(
        "overall deadline skips later stages", ("timeout",), ("skipped", "skipped"), (_ERROR, _ERROR), "error",
        llm={"delay": 1.0}, config={"overall_timeout_seconds": 0.02},
    ),
)


class CompositeDeepResearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_economy_model_runs_parallel_search_extract_reduce_with_usage_and_provenance(self) -> None:
        queries = ("official alpha evidence", "independent beta evidence", "gamma guidance comparison")
        llm, tavily = FakeLLM(queries), FakeTavily()

        result = await make_service(llm, tavily, max_extracts=3).research(QUESTION)

        self.assertEqual(queries, tuple(call.query for call in result.search_calls))
        self.assertEqual(set(queries), set(tavily.searches))
        self.assertEqual(("ok", True, False), (result.status, bool(result.successful), result.used_fallback))
        self.assertEqual(3, len(result.search_calls))
        for outcome in result.search_calls:
            self.assertEqual(ToolStatus.OK, outcome.evidence_status)
            self.assertIn("Extracted evidence", outcome.content)
            self.assertTrue(outcome.provenance)
        self.assertEqual(3, tavily.max_active_searches)
        self.assertEqual(3, llm.max_active_reductions)
        self.assertEqual(["ok"] * 3, [call.status for call in result.extract_calls])
        self.assertEqual(["planning"] + ["reduction"] * 3, [call.stage for call in result.model_calls])
        self.assertEqual(4, len(result.usages))
        self.assertTrue(all(usage.model == "economy-model" for usage in result.usages))
        self.assertEqual({"economy-model"}, {call["model"] for call in llm.calls})
        self.assertTrue(all("tools" not in call for call in llm.calls))

    async def test_degraded_stages_report_status_usage_and_bounded_evidence(self) -> None:
        for case in DEGRADED_CASES:
            with self.subTest(case.name):
                llm, tavily = FakeLLM(**case.llm), FakeTavily(**case.tavily)
                started_at = time.perf_counter()

                result = await make_service(llm, tavily, **case.config).research(QUESTION)

                self.assertLess(time.perf_counter() - started_at, 0.5)
                self.assertEqual(case.status, result.status)
                self.assertEqual(case.model, tuple(call.status for call in result.model_calls))
                self.assertEqual(
                    [call.status in {"ok", "invalid"} for call in result.model_calls],
                    [call.usage is not None for call in result.model_calls],
                )
                self.assertEqual(case.search, tuple(call.status for call in result.search_calls))
                self.assertEqual(len(case.search), len({call.query.casefold() for call in result.search_calls}))
                self.assertEqual(case.extracts, tuple(call.status for call in result.extract_calls))
                self.assertEqual(len(tavily.extracted_urls), len(result.extract_calls))
                self.assertEqual(case.outcomes, tuple(outcome.evidence_status for outcome in result.search_calls))
                for call in result.search_calls:
                    if call.status == "timeout":
                        self.assertLess(call.latency_ms, 250)
                for outcome in result.search_calls:
                    self.assertNotIn("invalid JSON", outcome.content)
                    if outcome.evidence_status == ToolStatus.OK:
                        self.assertIn(case.evidence, outcome.content)
                        self.assertTrue(outcome.provenance)
                for key, value in case.metrics.items():
                    self.assertEqual(value, result.metrics[key], key)

    async def test_source_ranking_controls_bounded_extraction(self) -> None:
        cases = (
            # name, search results, expected extracted URL prefix
            ("primary source over higher-scored commentary", primary_and_commentary, "https://agency.gov/reports/"),
            ("first-party page over community subdomain", _community_first, "https://vendor.example/latest-model"),
        )
        for name, results, expected_prefix in cases:
            with self.subTest(name):
                llm, tavily = FakeLLM(), FakeTavily(results)

                result = await make_service(llm, tavily, max_extracts=1).research(QUESTION)

                self.assertTrue(result.successful)
                self.assertEqual(1, len(tavily.extracted_urls))
                self.assertTrue(tavily.extracted_urls[0].startswith(expected_prefix), tavily.extracted_urls)
                self.assertIn("site:<publisher-domain>", str(llm.calls[0]["messages"]))

    async def test_rejects_blank_question_and_invalid_timeout(self) -> None:
        service = make_service(FakeLLM(), FakeTavily())
        for name, question, kwargs in (
            ("blank question", "  ", {}),
            ("zero timeout", "valid", {"timeout_seconds": 0}),
        ):
            with self.subTest(name), self.assertRaises(ValueError):
                await service.research(question, **kwargs)


class DeepResearchConfigTests(unittest.TestCase):
    def test_validates_hard_bounds(self) -> None:
        for kwargs in (
            {"economy_model": ""},
            {"economy_model": "economy", "min_queries": 1},
            {"economy_model": "economy", "max_queries": 5},
            {"economy_model": "economy", "max_extracts": 9},
        ):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                DeepResearchConfig(**kwargs)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
