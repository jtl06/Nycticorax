from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from research_fakes import FakeLLM, FakeTavily, make_service, usage
from tool_fakes import tool_outcome
from nycti.chat.deep_research import (
    DeepResearchModelCall,
    DeepResearchResult,
    DeepResearchSearchCall,
    MAX_REDUCTION_INPUT_CHARS,
)
from nycti.chat.research_evidence import evidence_excerpt, extracted_content, normalize_sources
from nycti.chat.run_state import RequestScope, ToolStatus
from nycti.chat.tools.parsing import DeepResearchToolArguments
from nycti.chat.tools.research import deep_research
from nycti.tavily.models import TavilyExtractResult, TavilySearchResponse, TavilySearchResult


class DeepResearchToolParsingTests(unittest.TestCase):
    def test_parser_accepts_web_question_and_rejects_removed_nested_arguments(self) -> None:
        with self.subTest("question with nullable focus"):
            payload = DeepResearchToolArguments.parse('{"question":"Compare Alpha","focus":null}')
            assert payload is not None
            self.assertEqual("Compare Alpha", payload.question)
            self.assertIsNone(payload.focus)
        for field in ("symbols", "urls", "youtube_urls", "calculations"):
            with self.subTest(removed_field=field):
                self.assertIsNone(DeepResearchToolArguments.parse(json.dumps({
                    "question": "Compare Alpha", field: ["value"],
                })))


class CompositeResearchCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelling_research_cancels_all_parallel_searches(self) -> None:
        class BlockingSearch:
            def __init__(self) -> None:
                self.started = 0
                self.cancelled = 0
                self.all_started = asyncio.Event()

            async def search(self, query: str, **kwargs: object) -> TavilySearchResponse:
                self.started += 1
                if self.started == 2:
                    self.all_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.cancelled += 1
                    raise
                raise AssertionError("unreachable")

            async def extract(self, url: str, **kwargs: object) -> object:
                raise AssertionError("extract must not run after cancellation")

        llm, tavily = FakeLLM(("source one", "source two")), BlockingSearch()
        task = asyncio.create_task(make_service(llm, tavily).research("Research a disputed claim."))
        await asyncio.wait_for(tavily.all_started.wait(), timeout=1)

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)

        self.assertEqual((2, 2), (tavily.started, tavily.cancelled))
        self.assertEqual(["deep_research_plan"], [call["feature"] for call in llm.calls])


class CompositeResearchEvidenceTests(unittest.IsolatedAsyncioTestCase):
    def test_extract_requires_matching_source_before_replacing_snippet(self) -> None:
        source, = normalize_sources(
            [TavilySearchResult("Report", "https://example.org/results/", "Original snippet")],
            0, max_results_per_query=1, max_excerpt_chars=100,
        )
        other = TavilyExtractResult("https://example.org/other", "Unrelated content")
        match = TavilyExtractResult("https://example.org/results#section", "Matching content")
        for results, expected in (([other], "Original snippet"), ([other, match], "Matching content")):
            extracted = {source.canonical_url: extracted_content(results, source, 100)}
            self.assertEqual(evidence_excerpt(source, extracted), expected)

    async def test_large_reducer_message_contains_complete_parseable_evidence_json(self) -> None:
        def large_results(query: str) -> list[TavilySearchResult]:
            slug = "long" if query.startswith("Q") else "countercheck"
            return [
                TavilySearchResult(
                    title="T" * 300, url=f"https://agency.gov/reports/{slug}/{index}",
                    content="S" * 900, score=0.9, published_date="D" * 64,
                )
                for index in range(4)
            ]

        llm = FakeLLM(("Q" * 240, "independent countercheck"))
        tavily = FakeTavily(large_results, extract_text=lambda url: "E" * 1_800)

        result = await make_service(llm, tavily, max_extracts=8).research("Compare the complete evidence rigorously.")

        self.assertTrue(result.has_evidence)
        messages = [
            str(call["messages"][-1]["content"]) for call in llm.calls if call["feature"] == "deep_research_reduce"
        ]
        self.assertEqual(2, len(messages))
        marker = "Evidence JSON:\n"
        for message in messages:
            self.assertLessEqual(len(message), MAX_REDUCTION_INPUT_CHARS)
            self.assertIn(marker, message)
            evidence = json.loads(message.split(marker, 1)[1])
            self.assertIsInstance(evidence, list)
            self.assertGreaterEqual(len(evidence), 1)


class ModelCallableResearchToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_web_research_tool_result_preserves_provenance(self) -> None:
        plan_usage = usage("deep_research_plan")
        planning = DeepResearchModelCall(
            stage="planning", feature="deep_research_plan", model="economy-model", status="ok", latency_ms=1,
            usage=plan_usage,
        )
        cases = (
            # name, call id, queries, url, content, model calls, focus, expected usages (None: unchecked)
            (
                "usage and source provenance", "deep-1", ("official Alpha", "independent Alpha"),
                "https://agency.gov/report", "Official web evidence: https://agency.gov/report",
                (planning,), "primary evidence", (plan_usage,),
            ),
            (
                "large evidence is bounded", "deep-large", ("broad Alpha research",),
                "https://broad.example/report",
                "Broad web evidence: https://broad.example/report\n" + ("W" * 30_000), (), None, None,
            ),
        )
        for name, call_id, queries, url, content, model_calls, focus, expected_usages in cases:
            with self.subTest(name):
                query = queries[0]
                research_result = DeepResearchResult(
                    question="Compare Alpha",
                    queries=queries,
                    outcomes=(
                        tool_outcome(
                            call_id, "deep_research", json.dumps({"query": query}, separators=(",", ":")),
                            ToolStatus.OK, content, provenance=(url,),
                        ),
                    ),
                    model_calls=model_calls,
                    search_calls=(DeepResearchSearchCall(query, "ok", 1, 1),),
                    extract_calls=(),
                    used_fallback=False,
                )
                service = SimpleNamespace(research=AsyncMock(return_value=research_result))

                result = await deep_research(
                    _executor(service), DeepResearchToolArguments(question="Compare Alpha rigorously", focus=focus), RequestScope(user_id=1),
                )

                self.assertIn(url, result.provenance)
                self.assertLessEqual(len(result.content), 16_000)
                if expected_usages is not None:
                    self.assertEqual(ToolStatus.OK, result.status)
                    self.assertIn("Official web evidence", result.content)
                    self.assertEqual(sum(u.total_tokens for u in expected_usages), result.metrics["deep_research_total_tokens"])

    async def test_cancelling_meta_tool_cancels_composite_service(self) -> None:
        service = _BlockingResearchService()
        task = asyncio.create_task(
            deep_research(_executor(service), DeepResearchToolArguments(question="Research this", focus=None), RequestScope(user_id=1))
        )
        await asyncio.wait_for(service.started.wait(), timeout=1)

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertTrue(service.cancelled)


class _BlockingResearchService:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = False

    async def research(self, question: str, **kwargs: object) -> DeepResearchResult:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        raise AssertionError("unreachable")


def _executor(service: object) -> SimpleNamespace:
    return SimpleNamespace(deep_research_service=service, deep_research_semaphore=asyncio.Semaphore(2))


if __name__ == "__main__":
    unittest.main()
