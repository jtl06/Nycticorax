from __future__ import annotations

import json
import asyncio
import re
import unittest

from nycti.chat.run_state import AgentPermissions, ToolStatus
from nycti.live_benchmark_fixture_tools import (
    execute_fixture_deep_research,
    execute_fixture_image_search,
    execute_fixture_memory_search,
    execute_fixture_price_history,
    execute_fixture_quote,
    execute_fixture_url_extract,
    execute_fixture_web,
)
from nycti.live_benchmarks import (
    LiveBenchmarkExecution,
    LiveBenchmarkFixtureExecutor,
    LiveBenchmarkStatus,
    evaluate_live_benchmark,
    load_live_benchmark_manifest,
)


class LiveBenchmarkFixtureValidationTests(unittest.TestCase):
    def test_history_batch_does_not_silently_ignore_unknown_symbols(self):
        result = execute_fixture_price_history('{"symbols":["ACME","UNKNOWN"]}')
        self.assertEqual(ToolStatus.OK, result.status)
        self.assertEqual(2, result.metrics["price_history_symbol_count"])
        self.assertEqual(1, result.metrics["price_history_success_symbol_count"])
        self.assertEqual(1, result.metrics["live_benchmark_fixture_miss_count"])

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
        async def run(case_id: str):  # type: ignore[no-untyped-def]
            case = load_live_benchmark_manifest().get_case(case_id)
            executor = LiveBenchmarkFixtureExecutor(case.tool_fixtures)
            common = dict(guild_id=None, channel_id=None, user_id=1, source_message_id=None,
                          permissions=AgentPermissions(), run_id="fixture", step_index=1)
            quote = await executor.execute(tool_name="quote", arguments='{"symbols":["ACME"]}', **common)
            report = await executor.execute(tool_name="market_report",
                arguments='{"symbols":["ACME"],"session":"overnight","finish":true}', **common)
            return quote, report

        for case_id in ("fixture-market-overnight-session", "fixture-market-casual-ah-boundary"):
            with self.subTest(case_id):
                quote, report = asyncio.run(run(case_id))
                self.assertEqual(ToolStatus.OK, quote.status)
                self.assertEqual(ToolStatus.OK, report.status)
                self.assertIn("$102.00", report.direct_reply)
                for fragment in ("+2.00%", "$100.00", "overnight"):
                    self.assertIn(fragment, report.content)

    def test_typed_market_snapshot_rejects_unknown_or_nonfinite_fields(self) -> None:
        from nycti.live_benchmark_market import parse_market_snapshot

        for name, raw in (
            ("nonfinite", {"symbol": "ACME", "extended_price": float("nan")}),
            ("unknown_field", {"symbol": "ACME", "invented": 1}),
            ("non_string_symbol", {"symbol": 1}),
        ):
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    parse_market_snapshot(raw)

    def test_explicit_close_accepts_history_instead_of_forcing_quote(self) -> None:
        case = load_live_benchmark_manifest().get_case("fixture-market-explicit-close")
        self.assertFalse(case.tool_fixtures)
        self.assertFalse(case.checks.required_tools)
        self.assertIn("price_hist", case.checks.required_any_tools)
        result = execute_fixture_price_history('{"symbol":"ACME","interval":"1day","outputsize":5}')
        self.assertEqual(ToolStatus.OK, result.status)
        self.assertIn("2026-07-09 close $136.00", result.content)

    def test_market_fixture_supports_broad_and_watchlist_quote_batches(self) -> None:
        result = execute_fixture_quote('{"symbols":["SPY","QQQ","SOXX","NVDA","AMD","MU","MemberB"]}')

        self.assertEqual(ToolStatus.OK, result.status)
        self.assertEqual("mixed", result.metrics["stock_quote_status"])
        self.assertEqual(6, result.metrics["stock_quote_success_symbol_count"])
        self.assertIn("NVDA", result.content)
        self.assertIn("Unresolved symbols: MEMBERB", result.content)

    def test_query_gated_fixtures_reject_irrelevant_inputs(self) -> None:
        # (name, executor, rejected args, status metric, withheld text, accepted [(args, expected texts)])
        rows = (
            (
                "web",
                execute_fixture_web,
                '{"queries":["cat adoption"],"topic":null,"time_range":null}',
                "web_search_status",
                "LumenOS",
                (
                    ('{"queries":["latest LumenOS release"],"topic":null,"time_range":null}', ("LumenOS 7.4",)),
                    ('{"queries":["Pyra 3.0 migration"],"topic":null,"time_range":null}', ("lease sessions",)),
                ),
            ),
            (
                "image_search",
                execute_fixture_image_search,
                '{"query":"barn owl"}',
                "image_search_status",
                "snowy-owl.jpg",
                (('{"query":"snowy owl in flight"}', ("snowy-owl.jpg",)),),
            ),
            (
                "deep_research",
                execute_fixture_deep_research,
                _deep_arguments(question="Compare unrelated databases"),
                "deep_research_status",
                "18,400",
                ((_deep_arguments(question="Compare AtlasDB and NovaDB"), ("18,400", "11.8")),),
            ),
        )
        for name, execute, rejected_args, status_metric, withheld, accepted in rows:
            with self.subTest(name, input="rejected"):
                rejected = execute(rejected_args)
                self.assertEqual(ToolStatus.ERROR, rejected.status)
                self.assertEqual("invalid_inputs", rejected.metrics[status_metric])
                self.assertNotIn(withheld, rejected.content)
            for arguments, expected in accepted:
                with self.subTest(name, input=arguments):
                    result = execute(arguments)
                    self.assertEqual(ToolStatus.OK, result.status)
                    for fragment in expected:
                        self.assertIn(fragment, result.content)

    def test_earnings_fixture_supports_search_extract_and_deep_research(self) -> None:
        results = {
            "web": execute_fixture_web(
                '{"queries":["latest NVIDIA and AMD earnings"],"topic":"finance","time_range":null}'
            ),
            "nvidia_extract": execute_fixture_url_extract(
                json.dumps(
                    {
                        "url": (
                            "https://investor.nvidia.com/news/press-release-details/2026/"
                            "NVIDIA-Announces-Financial-Results-for-First-Quarter-Fiscal-2027/default.aspx"
                        ),
                        "query": "earnings",
                    }
                )
            ),
            "amd_extract": execute_fixture_url_extract(
                json.dumps(
                    {
                        "url": (
                            "https://ir.amd.com/news-events/press-releases/detail/1254/"
                            "amd-reports-first-quarter-2026-financial-results"
                        ),
                        "query": "earnings",
                    }
                )
            ),
            "deep": execute_fixture_deep_research(
                _deep_arguments(question="Compare NVIDIA and AMD latest earnings")
            ),
        }

        for name, result in results.items():
            with self.subTest(name):
                self.assertEqual(ToolStatus.OK, result.status)
                self.assertTrue(result.provenance)
        self.assertIn("$81.615 billion", results["web"].content)
        self.assertIn("$10.253 billion", results["web"].content)
        self.assertIn("$91.0 billion", results["nvidia_extract"].content)
        self.assertIn("$11.2 billion", results["amd_extract"].content)
        self.assertEqual(2, results["deep"].metrics["deep_research_source_count"])

    def test_database_evidence_is_available_without_the_meta_tool(self) -> None:
        search = execute_fixture_web('{"queries":["AtlasDB vs NovaDB"]}')
        self.assertEqual(ToolStatus.OK, search.status)
        self.assertEqual(2, len(search.provenance))
        for url in search.provenance:
            with self.subTest(url=url):
                extracted = execute_fixture_url_extract(json.dumps({"url": url}))
                self.assertEqual(ToolStatus.OK, extracted.status)
                self.assertIn(extracted.content.split("\n", 1)[1], search.content)

    def test_invalid_composite_inputs_score_as_failure_not_infrastructure_error(self) -> None:
        result = execute_fixture_deep_research(
            _deep_arguments(
                question="Summarize the supplied inputs",
                urls=["https://wrong.invalid"],
                symbols=["WRONG"],
                youtube_urls=["https://youtu.be/wrong"],
                calculations=["2+2"],
            )
        )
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
                    result = execute_fixture_memory_search(
                        json.dumps({"query": query, "owner_user_ids": [owner], "visibility_scopes": [scope]}),
                        requester_user_id=123,
                    )
                    self.assertEqual(status, result.status)
                    if status is ToolStatus.OK:
                        self.assertIn(expected, result.content)
                    else:
                        self.assertNotIn(expected, result.content)


def _deep_arguments(
    *,
    question: str,
    urls: list[str] | None = None,
    symbols: list[str] | None = None,
    youtube_urls: list[str] | None = None,
    calculations: list[str] | None = None,
) -> str:
    return json.dumps(
        {
            "question": question,
            "focus": None,
            **({"urls": urls} if urls is not None else {}),
            **({"symbols": symbols} if symbols is not None else {}),
            **({"youtube_urls": youtube_urls} if youtube_urls is not None else {}),
            **({"calculations": calculations} if calculations is not None else {}),
        }
    )


if __name__ == "__main__":
    unittest.main()
