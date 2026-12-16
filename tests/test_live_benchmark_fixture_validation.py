from __future__ import annotations

import asyncio
import json
import re
import unittest

from nycti.chat.run_state import RequestScope, ToolExecutionResult, ToolStatus
from nycti_benchmarks.contracts import LiveBenchmarkExecution, LiveBenchmarkStatus
from nycti_benchmarks.fixtures import LiveBenchmarkFixtureExecutor
from nycti_benchmarks.suite import evaluate_live_benchmark, load_live_benchmark_manifest

_NVIDIA_URL = (
    "https://investor.nvidia.com/news/press-release-details/2026/"
    "NVIDIA-Announces-Financial-Results-for-First-Quarter-Fiscal-2027/default.aspx"
)
_AMD_URL = "https://ir.amd.com/news-events/press-releases/detail/1254/amd-reports-first-quarter-2026-financial-results"


def run(
    tool: str, arguments: str | dict[str, object], *, executor: LiveBenchmarkFixtureExecutor | None = None,
    user_id: int = 1,
) -> ToolExecutionResult:
    encoded = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return asyncio.run((executor or LiveBenchmarkFixtureExecutor()).execute(
        tool_name=tool, arguments=encoded, scope=RequestScope(user_id=user_id),
    ))


class LiveBenchmarkFixtureValidationTests(unittest.TestCase):
    def test_history_batch_does_not_silently_ignore_unknown_symbols(self):
        result = run("price_hist", {"symbols": ["ACME", "UNKNOWN"]})
        self.assertEqual(ToolStatus.OK, result.status)
        self.assertEqual(2, result.metrics["price_history_symbol_count"])
        self.assertEqual(1, result.metrics["price_history_success_symbol_count"])
        self.assertEqual(1, result.metrics["live_benchmark_fixture_miss_count"])
        self.assertIn("`UNKNOWN` unavailable", result.content)

    def test_answer_regexes_accept_equivalent_formatting_and_reject_wrong_values(self) -> None:
        manifest = load_live_benchmark_manifest()
        earnings = manifest.get_case("fixture-earnings-comparison").checks.answer_regex
        # (name, pattern, flags, accepted, rejected)
        rows = (
            (
                "news_time",
                manifest.get_case("fixture-fresh-news").checks.answer_regex[1],
                0,
                ("09:30 local", "9:30 a.m."),
                ("19:30", "09:31", "9:00"),
            ),
            (
                "nvidia_earnings_date",
                earnings[3],
                0,
                ("May 20, 2026", "As of July 2026: May 20."),
                ("May 20, 2025", "May 201, 2026"),
            ),
            (
                "amd_earnings_date",
                earnings[8],
                0,
                ("May 5, 2026", "As of July 2026: May 5."),
                ("May 5, 2025", "May 51, 2026"),
            ),
            (
                "overnight_percentage",
                manifest.get_case("fixture-market-overnight-session").checks.answer_regex[1],
                re.IGNORECASE,
                ("up $2.00 / 2.0%", "up **$2.00 / 2.0%**", "+2.00%", "rose 2%"),
                ("up 5.26%", "down 2.0%", "up 12.0%"),
            ),
        )
        for name, pattern, flags, accepted, rejected in rows:
            for answer in accepted:
                with self.subTest(name, accepted=answer):
                    self.assertIsNotNone(re.search(pattern, answer, flags))
            for answer in rejected:
                with self.subTest(name, rejected=answer):
                    self.assertIsNone(re.search(pattern, answer, flags))
        with self.subTest("earnings_shared_year_pattern"):
            self.assertIn(r"\b2026\b", earnings)

    def test_overnight_quote_and_production_report_share_typed_values(self) -> None:
        async def run_case(case_id: str):  # type: ignore[no-untyped-def]
            case = load_live_benchmark_manifest().get_case(case_id)
            executor = LiveBenchmarkFixtureExecutor(case.tool_fixtures)
            common = dict(scope=RequestScope(user_id=1))
            quote = await executor.execute(tool_name="quote", arguments='{"symbols":["ACME"]}', **common)
            repeat = await executor.execute(tool_name="quote", arguments='{"symbols":["ACME"]}', **common)
            report = await executor.execute(tool_name="market_report",
                arguments='{"symbols":["ACME"],"session":"overnight","finish":true}', **common)
            return quote, repeat, report

        for case_id in ("fixture-market-overnight-session", "fixture-market-casual-ah-boundary"):
            with self.subTest(case_id):
                quote, repeat, report = asyncio.run(run_case(case_id))
                self.assertEqual(ToolStatus.OK, quote.status)
                for fragment in ("Overnight price: USD 102.0000", "(+2.00%)", "Regular close (Yahoo): USD 100.0000"):
                    self.assertIn(fragment, quote.content)
                # Exact-argument replay consumes each fixture once, even when production renders it.
                self.assertEqual(ToolStatus.ERROR, repeat.status)
                self.assertIn("did not match", repeat.content)
                self.assertEqual(ToolStatus.OK, report.status)
                self.assertIn("$102.00", report.direct_reply)
                for fragment in ("+2.00%", "$100.00", "overnight"):
                    self.assertIn(fragment, report.content)

    def test_typed_market_snapshot_rejects_unknown_or_nonfinite_fields(self) -> None:
        from nycti_benchmarks.manifest import parse_market_snapshot

        for name, raw in (
            ("nonfinite", {"symbol": "ACME", "extended_price": float("nan")}),
            ("unknown_field", {"symbol": "ACME", "invented": 1}),
            ("non_string_symbol", {"symbol": 1}),
        ):
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    parse_market_snapshot(raw)

    def test_explicit_close_accepts_history_and_quote_from_the_same_series(self) -> None:
        case = load_live_benchmark_manifest().get_case("fixture-market-explicit-close")
        self.assertFalse(case.tool_fixtures)
        self.assertFalse(case.checks.required_tools)
        self.assertIn("price_hist", case.checks.required_any_tools)
        history = run("price_hist", {"symbol": "ACME", "interval": "1day", "outputsize": 5})
        self.assertEqual(ToolStatus.OK, history.status)
        self.assertIn("- 2026-07-09: close 136.0000", history.content)
        self.assertEqual(5, history.metrics["price_history_candle_count"])
        self.assertEqual(("https://bench.nycti.invalid/market/acme",), history.provenance)
        quote = run("quote", {"symbols": ["ACME"]})
        self.assertIn("Last price: USD 137.2500", quote.content)
        self.assertIn("vs prev close 136.0000", quote.content)

    def test_market_fixture_supports_broad_and_watchlist_quote_batches(self) -> None:
        result = run("quote", {"symbols": ["SPY", "QQQ", "SOXX", "NVDA", "AMD", "MU", "MemberB"]})

        self.assertEqual(ToolStatus.OK, result.status)
        self.assertEqual("mixed", result.metrics["stock_quote_status"])
        self.assertEqual(6, result.metrics["stock_quote_success_symbol_count"])
        self.assertEqual(1, result.metrics["live_benchmark_fixture_miss_count"])
        self.assertIn("Twelve Data market quote for: NVIDIA (NVDA)", result.content)
        self.assertIn("Overnight price: USD 210.2500", result.content)
        self.assertIn("Market quote for `MEMBERB` failed", result.content)

    def test_frozen_market_misses_score_as_model_failures_not_provider_outages(self) -> None:
        for tool, arguments, status_metric in (
            ("quote", {"symbols": ["NOPE"]}, "stock_quote_status"),
            ("price_hist", {"symbol": "ACME", "mode": "extrema"}, "price_history_status"),
        ):
            with self.subTest(tool):
                result = run(tool, arguments)
                self.assertEqual(ToolStatus.ERROR, result.status)
                self.assertEqual("fixture_miss", result.metrics[status_metric])
                self.assertEqual(1, result.metrics["live_benchmark_fixture_miss_count"])

    def test_unrelated_inputs_find_no_frozen_evidence(self) -> None:
        # (tool, unrelated args, withheld text, accepted [(args, expected texts)])
        rows = (
            (
                "web",
                {"queries": ["cat adoption"], "topic": None, "time_range": None},
                "LumenOS",
                (
                    ({"queries": ["latest LumenOS release"], "topic": None, "time_range": None}, ("LumenOS 7.4",)),
                    ({"queries": ["Pyra 3.0 migration"], "topic": None, "time_range": None}, ("lease sessions",)),
                ),
            ),
            (
                "img_search",
                {"query": "barn owl"},
                "snowy-owl.jpg",
                (({"query": "snowy owl in flight"}, ("snowy-owl.jpg",)),),
            ),
            (
                "deep_research",
                {"question": "Compare unrelated databases", "focus": None},
                "18,400",
                (({"question": "Compare AtlasDB and NovaDB", "focus": None}, ("18,400", "11.8")),),
            ),
        )
        for tool, unrelated, withheld, accepted in rows:
            with self.subTest(tool, input="unrelated"):
                result = run(tool, unrelated)
                self.assertEqual(ToolStatus.EMPTY, result.status)
                self.assertGreaterEqual(result.metrics["live_benchmark_fixture_miss_count"], 1)
                self.assertNotIn(withheld, result.content)
            for arguments, expected in accepted:
                with self.subTest(tool, input=arguments):
                    result = run(tool, arguments)
                    self.assertEqual(ToolStatus.OK, result.status)
                    self.assertNotIn("live_benchmark_fixture_miss_count", result.metrics)
                    for fragment in expected:
                        self.assertIn(fragment, result.content)

    def test_supplied_pages_distinguish_an_empty_shell_from_a_missing_page(self) -> None:
        dashboard = "https://bench.nycti.invalid/dashboard"
        shell = run("url_extract", {"url": dashboard})
        self.assertEqual(ToolStatus.EMPTY, shell.status)
        self.assertFalse(shell.provenance)
        self.assertNotIn("live_benchmark_fixture_miss_count", shell.metrics)
        missing = run("url_extract", {"url": "https://bench.nycti.invalid/missing"})
        self.assertEqual(ToolStatus.ERROR, missing.status)
        self.assertEqual(1, missing.metrics["live_benchmark_fixture_miss_count"])
        search = run("web", {"queries": ["Nycti fixture API policy"]})
        self.assertNotIn("37 requests", search.content)

    def test_annual_and_transcript_evidence_use_production_formatters(self) -> None:
        annual = run("annual_perf", {"symbols": ["ALFA"], "start_year": 2024})
        self.assertEqual(ToolStatus.OK, annual.status)
        self.assertIn("2024: price +12.50%", annual.content)
        self.assertIn("2025: price +8.20%", annual.content)
        self.assertIn("Source: https://bench.nycti.invalid/market/alfa-annual", annual.content)
        self.assertEqual(2, annual.metrics["annual_performance_year_count"])
        transcript = run("yt_transcript", {"url": "https://youtu.be/benchNycti01", "query": None})
        self.assertEqual(ToolStatus.OK, transcript.status)
        for fragment in ("inventory", "shadow traffic", "cutover", "https://www.youtube.com/watch?v=benchNycti01"):
            self.assertIn(fragment, transcript.content)
        self.assertEqual(ToolStatus.ERROR, run("yt_transcript", {"url": "https://youtu.be/wrong"}).status)

    def test_earnings_fixture_supports_search_extract_and_deep_research(self) -> None:
        results = {
            "web": run("web", {"queries": ["latest NVIDIA and AMD earnings"], "topic": "finance", "time_range": None}),
            "nvidia_extract": run("url_extract", {"url": _NVIDIA_URL, "query": "earnings"}),
            "amd_extract": run("url_extract", {"url": _AMD_URL, "query": "earnings"}),
            "deep": run("deep_research", {"question": "Compare NVIDIA and AMD latest earnings", "focus": None}),
        }

        for name, result in results.items():
            with self.subTest(name):
                self.assertEqual(ToolStatus.OK, result.status)
                self.assertTrue(result.provenance)
        # Snippets fit production's 180-character display cap, so both guidance ranges survive search.
        for fragment in ("$81.615 billion", "$10.253 billion", "plus or minus 2%", "plus or minus $300 million"):
            self.assertIn(fragment, results["web"].content)
        self.assertIn("$91.0 billion", results["nvidia_extract"].content)
        self.assertIn("$11.2 billion", results["amd_extract"].content)
        self.assertEqual(2, results["deep"].metrics["deep_research_source_count"])

    def test_database_evidence_is_available_without_the_meta_tool(self) -> None:
        search = run("web", {"queries": ["AtlasDB vs NovaDB"]})
        self.assertEqual(ToolStatus.OK, search.status)
        self.assertEqual(2, len(search.provenance))
        for url in search.provenance:
            with self.subTest(url=url):
                extracted = run("url_extract", {"url": url})
                self.assertEqual(ToolStatus.OK, extracted.status)
                self.assertEqual((url,), extracted.provenance)
                self.assertIn(extracted.content.rsplit("\n", 1)[-1], search.content)

    def test_invalid_composite_inputs_score_as_failure_not_infrastructure_error(self) -> None:
        result = run("deep_research", {
            "question": "Summarize the supplied inputs", "focus": None, "urls": ["https://wrong.invalid"],
            "symbols": ["WRONG"], "youtube_urls": ["https://youtu.be/wrong"], "calculations": ["2+2"],
        })
        self.assertEqual(ToolStatus.ERROR, result.status)
        self.assertEqual(1, result.metrics["live_benchmark_invalid_tool_arguments_count"])
        case = load_live_benchmark_manifest().get_case("fixture-composite-mixed")

        evaluation = evaluate_live_benchmark(
            case,
            LiveBenchmarkExecution(
                answer=result.content,
                called_tools=("deep_research",),
                successful_tools=(),
                metrics={**result.metrics, "agent_tool_call_count": 1},
            ),
        )

        self.assertEqual(LiveBenchmarkStatus.FAIL, evaluation.status)
        self.assertEqual("", evaluation.reason)
        self.assertTrue(any(check.startswith("answer:matches") for check in evaluation.failed_checks))

    def test_shared_and_lore_memory_fixtures_enforce_owner_filter(self) -> None:
        for query, scope, expected in (
            ("shared project codename", "guild_shared", "Aster"),
            ("mascot lore", "lore", "Nyx"),
        ):
            for owner, status in ((999, ToolStatus.EMPTY), (123, ToolStatus.OK)):
                with self.subTest(scope=scope, owner=owner):
                    result = run(
                        "memory_search",
                        {"query": query, "owner_user_ids": [owner], "visibility_scopes": [scope]},
                        user_id=123,
                    )
                    self.assertEqual(status, result.status)
                    if status is ToolStatus.OK:
                        self.assertIn(expected, result.content)
                        self.assertEqual(1, result.metrics[f"memory_search_{scope}_result_count"])
                    else:
                        self.assertNotIn(expected, result.content)


if __name__ == "__main__":
    unittest.main()
