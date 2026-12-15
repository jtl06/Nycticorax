from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from nycti.chat.run_state import AgentPermissions, ToolStatus
from nycti.live_benchmarks import (
    DEFAULT_LIVE_BENCHMARK_MANIFEST_PATH,
    LIVE_BENCHMARK_FIXTURE_TOOL_NAMES,
    MAX_LIVE_BENCHMARK_PROMPT_CHARS,
    LiveBenchmarkExecution,
    LiveBenchmarkFixtureExecutor,
    LiveBenchmarkToolFixture,
    LiveBenchmarkMode,
    LiveBenchmarkStatus,
    build_live_benchmark_fixture_tool_runner,
    evaluate_live_benchmark,
    extract_called_tools,
    load_live_benchmark_image_data_uri,
    load_live_benchmark_manifest,
    parse_live_benchmark_manifest,
    run_live_benchmark_suite,
)

PASS = LiveBenchmarkStatus.PASS
FAIL = LiveBenchmarkStatus.FAIL


class LiveBenchmarkManifestTests(unittest.TestCase):
    def test_default_manifest_has_short_fixture_and_canary_prompts(self) -> None:
        self.assertEqual("live_cases.json", DEFAULT_LIVE_BENCHMARK_MANIFEST_PATH.name)
        self.assertEqual("benchmarks", DEFAULT_LIVE_BENCHMARK_MANIFEST_PATH.parent.name)
        self.assertTrue(DEFAULT_LIVE_BENCHMARK_MANIFEST_PATH.is_file())

        manifest = load_live_benchmark_manifest()

        self.assertEqual(33, manifest.version)
        self.assertTrue(
            {
                "fixture-earnings-comparison",
                "fixture-social-banter",
                "fixture-market-banter",
                "fixture-ticker-punchline",
                "fixture-full-market-scope",
                "fixture-active-watchlist",
                "fixture-terse-stock-callback",
                "fixture-overnight-watchlist",
                "fixture-market-overnight-session",
                "fixture-market-casual-ah-boundary",
                "fixture-market-explicit-close",
                "fixture-channel-decision",
                "fixture-memory-prefetch",
                "fixture-memory-named-shared-watchlist",
                "fixture-memory-temporal",
                "fixture-discord-reply-time",
                "fixture-discord-correction",
                "fixture-discord-summary",
                "fixture-discord-topic-switch",
                "fixture-discord-banter-recovery",
                "fixture-scenario-correction-1",
                "fixture-scenario-correction-2",
                "fixture-scenario-market-callback-1",
                "fixture-scenario-market-callback-2",
                "canary-spacex-price",
                "canary-semis-sector",
                "canary-vision-ocr",
            }.issubset({case.case_id for case in manifest.cases})
        )
        self.assertEqual(
            {LiveBenchmarkMode.FIXTURES, LiveBenchmarkMode.CANARIES},
            {case.mode for case in manifest.cases},
        )
        self.assertTrue(
            all(0 < len(case.prompt) <= MAX_LIVE_BENCHMARK_PROMPT_CHARS for case in manifest.cases)
        )

        memory_case = manifest.get_case("fixture-memory-prefetch")
        self.assertIn("Uses Helix", memory_case.context.memory_snapshot)
        self.assertIn("owner_user_id=9000000002", memory_case.context.memory_snapshot)
        self.assertIn("concise replies", memory_case.context.personal_profile)

        discord_case = manifest.get_case("fixture-discord-reply-time")
        self.assertEqual("MemberA", discord_case.discord.reply_chain[0].author)
        self.assertEqual(2, discord_case.discord.reply_chain[0].minutes_ago)

        vision_case = manifest.get_case("canary-vision-ocr")
        image_data_uri = load_live_benchmark_image_data_uri(manifest, vision_case)
        self.assertIsNotNone(image_data_uri)
        self.assertTrue(image_data_uri.startswith("data:image/jpeg;base64,"))

    def test_parser_rejects_invalid_manifests(self) -> None:
        scenario_gap = {
            "version": 1,
            "cases": [
                {
                    "id": "scenario-two",
                    "mode": "fixtures",
                    "scenario_id": "callback",
                    "scenario_turn": 2,
                    "prompt": "What did you say?",
                    "checks": {},
                }
            ],
        }
        rows = (
            ("image_fixture_path_traversal", _patch_case(image_fixture="../private.png"), "must be a relative"),
            (
                "synthetic_context_on_canary",
                _patch_case(mode="canaries", context={"memories": "- synthetic memory"}),
                "allowed only for fixture",
            ),
            (
                "synthetic_discord_on_canary",
                _patch_case(
                    mode="canaries",
                    discord={"recent_messages": [{"author": "MemberC", "content": "context", "minutes_ago": 1}]},
                ),
                "allowed only for fixture",
            ),
            (
                "discord_messages_unordered",
                _patch_case(
                    discord={
                        "recent_messages": [
                            {"author": "MemberC", "content": "new", "minutes_ago": 1},
                            {"author": "MemberA", "content": "old", "minutes_ago": 2},
                        ]
                    }
                ),
                "oldest to newest",
            ),
            (
                "discord_reply_chain_oversized",
                _patch_case(
                    discord={"reply_chain": [{"author": "MemberC", "content": "x" * 601, "minutes_ago": 1}]}
                ),
                "exceeds 600",
            ),
            ("synthetic_context_oversized", _patch_case(context={"memories": "x" * 2_001}), "exceeds 2000"),
            (
                "prompt_over_120_characters",
                _patch_case(prompt="x" * (MAX_LIVE_BENCHMARK_PROMPT_CHARS + 1)),
                "maximum is 120",
            ),
            (
                "duplicate_ids",
                lambda raw: {**raw, "cases": [raw["cases"][0], dict(raw["cases"][0])]},
                "Duplicate",
            ),
            ("unknown_case_field", _patch_case(mystery=True), "unknown fields"),
            ("invalid_answer_regex", _patch_case(checks={"answer_regex": ["("]}), "invalid regex"),
            ("scenario_turn_gap", lambda _raw: scenario_gap, "expected turn 1"),
        )
        for name, mutate, error in rows:
            with self.subTest(name):
                with self.assertRaisesRegex(ValueError, error):
                    parse_live_benchmark_manifest(mutate(_manifest_raw()))

    def test_default_manifest_scores_deep_research_only_for_justified_cases(self) -> None:
        manifest = load_live_benchmark_manifest()
        deep_allowed = {
            "fixture-earnings-comparison",
            "fixture-deep-comparison",
            "fixture-composite-mixed",
            "canary-deep-openai",
        }

        for case in manifest.cases:
            with self.subTest(case=case.case_id):
                if case.case_id in deep_allowed:
                    self.assertNotIn("deep_research", case.checks.forbidden_tools)
                else:
                    self.assertIn("deep_research", case.checks.forbidden_tools)

        self.assertEqual(
            ("web", "url_extract"),
            manifest.get_case("canary-openai-latest").checks.required_any_tools,
        )
        self.assertEqual(("web",), manifest.get_case("canary-openai-news").checks.required_any_tools)

    def test_fixture_corpus_covers_every_deterministic_fixture_tool(self) -> None:
        required = {
            tool
            for case in load_live_benchmark_manifest().cases
            if case.mode == LiveBenchmarkMode.FIXTURES
            for tool in (
                *case.checks.required_tools,
                *case.checks.required_attempted_tools,
                *case.checks.required_any_tools,
            )
        }

        self.assertEqual(LIVE_BENCHMARK_FIXTURE_TOOL_NAMES, required)

    def test_loader_validates_thresholded_regex_groups(self) -> None:
        valid = _patch_case(
            checks={
                "answer_regex_groups": [
                    {"patterns": [r"\bNVDA\b", r"\bAMD\b"], "minimum": 1, "case_sensitive": True}
                ]
            }
        )(_manifest_raw())
        group = parse_live_benchmark_manifest(valid).cases[0].checks.answer_regex_groups[0]
        self.assertEqual(1, group.minimum)
        self.assertTrue(group.case_sensitive)

        for invalid_group, error in (
            ({"patterns": [], "minimum": 1}, "patterns must not be empty"),
            ({"patterns": [r"\bNVDA\b", r"\bNVDA\b"], "minimum": 1}, "patterns must be unique"),
            ({"patterns": [r"\bNVDA\b"], "minimum": 2}, "minimum must be between"),
            ({"patterns": ["("], "minimum": 1}, "invalid regex"),
            (
                {"patterns": [r"\bNVDA\b"], "minimum": 1, "case_sensitive": "yes"},
                "case_sensitive must be a boolean",
            ),
        ):
            with self.subTest(error=error):
                raw = _patch_case(checks={"answer_regex_groups": [invalid_group]})(_manifest_raw())
                with self.assertRaisesRegex(ValueError, error):
                    parse_live_benchmark_manifest(raw)

    def test_loader_validates_forbidden_tools_and_required_overlap(self) -> None:
        valid = _patch_case(checks={"forbidden_tools": ["deep_research"]})(_manifest_raw())
        parsed = parse_live_benchmark_manifest(valid)
        self.assertEqual(("deep_research",), parsed.cases[0].checks.forbidden_tools)

        for required_key in ("required_tools", "required_attempted_tools", "required_any_tools"):
            with self.subTest(required_key=required_key):
                overlap = _patch_case(
                    checks={required_key: ["deep_research"], "forbidden_tools": ["deep_research"]}
                )(_manifest_raw())
                with self.assertRaisesRegex(ValueError, "both requires and forbids"):
                    parse_live_benchmark_manifest(overlap)

        unknown = _patch_case(checks={"forbidden_tools": ["not_a_tool"]})(_manifest_raw())
        with self.assertRaisesRegex(ValueError, "unknown tools"):
            parse_live_benchmark_manifest(unknown)

    def test_missing_manifest_has_deployment_hint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.json"
            with self.assertRaisesRegex(FileNotFoundError, "Deploy.*benchmarks/live_cases.json"):
                load_live_benchmark_manifest(missing)


class LiveBenchmarkScoringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.manifest = load_live_benchmark_manifest()

    def _evaluate(self, case_id: str, **execution: object):  # type: ignore[no-untyped-def]
        return evaluate_live_benchmark(
            self.manifest.get_case(case_id),
            LiveBenchmarkExecution(**execution),  # type: ignore[arg-type]
        )

    def test_quality_scoring_cases(self) -> None:
        slo = _fixture_slo_metrics()
        calc = {
            **slo,
            "routing_called_tools": "calc",
            "routing_successful_tools": "calc",
            "agent_tool_call_count": 1,
        }
        web = {
            **slo,
            "routing_called_tools": "web",
            "routing_successful_tools": "web",
            "agent_tool_call_count": 1,
        }
        # (name, case_id, execution kwargs, expected status, expected failed-check substrings)
        rows = (
            ("exact_calculation", "fixture-calculation", dict(answer="568826903", metrics=calc), PASS, ()),
            (
                "forbidden_tool_fails_even_if_call_failed",
                "fixture-calculation",
                dict(
                    answer="568826903",
                    called_tools=("deep_research", "calc"),
                    successful_tools=("calc",),
                    metrics={**slo, "agent_tool_call_count": 2},
                ),
                FAIL,
                ("tool:not_called:deep_research",),
            ),
            ("grouped_digits_accepted", "fixture-calculation", dict(answer="568,826,903.", metrics=calc), PASS, ()),
            ("signed_value_rejected", "fixture-calculation", dict(answer="-568,826,903", metrics=calc), FAIL, ()),
            ("wrong_value_rejected", "fixture-calculation", dict(answer="568,826,904", metrics=calc), FAIL, ()),
            (
                "composite_sentence_punctuation",
                "fixture-composite-mixed",
                dict(
                    answer=(
                        "ACME is $137.25. 9173 × 62011 = 568,826,903. "
                        "The policy allows 37 requests and the rollout uses shadow traffic."
                    ),
                    metrics={
                        **slo,
                        "routing_called_tools": "deep_research",
                        "routing_successful_tools": "deep_research",
                        "routing_grounding_quality_score": 100,
                        "agent_tool_call_count": 1,
                        "deep_research_specialized_call_count": 4,
                        "deep_research_url_count": 1,
                        "deep_research_symbol_count": 1,
                        "deep_research_transcript_count": 1,
                        "deep_research_calculation_count": 1,
                    },
                ),
                PASS,
                (),
            ),
            (
                "missing_answer_fact_and_tool",
                "fixture-calculation",
                dict(answer="About 500 million.", metrics={}),
                FAIL,
                ("answer:matches:1", "tool:succeeded:calc"),
            ),
            (
                "attempted_but_failed_required_tool",
                "fixture-calculation",
                dict(
                    answer="568826903",
                    called_tools=("calc",),
                    successful_tools=(),
                    metrics={"agent_tool_call_count": 1},
                ),
                FAIL,
                ("tool:succeeded:calc",),
            ),
            (
                "grounding_quality_metric_accepted",
                "fixture-fresh-release",
                dict(answer="LumenOS 7.4 is latest.", metrics={**web, "routing_grounding_quality_score": 100}),
                PASS,
                (),
            ),
            (
                "grounding_unscored_rejected",
                "fixture-fresh-release",
                dict(answer="LumenOS 7.4 is latest.", metrics=web),
                FAIL,
                ("grounding:valid",),
            ),
            (
                "recovered_provider_attempt_scored",
                "fixture-quick-recursion",
                dict(
                    answer="Recursion is a process that calls itself with a smaller input.",
                    metrics={
                        "agent_stop_reason": "final_text",
                        "agent_provider_error_count": 1,
                        "agent_model_turn_count": 1,
                        "agent_final_status": "recovered",
                        "agent_tool_call_count": 0,
                        "exposed_tool_count": 12,
                        "reply_generation_ms": 5000,
                        "agent_total_tokens": 3000,
                    },
                ),
                PASS,
                (),
            ),
            (
                "quick_case_speed_budget",
                "fixture-quick-recursion",
                dict(
                    answer="Recursion calls itself until it reaches a base case.",
                    metrics={
                        "agent_stop_reason": "final_text",
                        "agent_model_turn_count": 1,
                        "agent_tool_call_count": 0,
                        "exposed_tool_count": 12,
                        "reply_generation_ms": 12000,
                        "agent_total_tokens": 3000,
                    },
                ),
                FAIL,
                ("metric:max:reply_generation_ms",),
            ),
            (
                "recovered_tool_timeout_scored",
                "fixture-fresh-release",
                dict(
                    answer="LumenOS 7.4 is the latest release.",
                    metrics={
                        **slo,
                        "routing_called_tools": "url_extract, web",
                        "routing_successful_tools": "web",
                        "routing_grounding_quality_score": 100,
                        "agent_tool_call_count": 2,
                        "tool_timeout_count": 1,
                    },
                ),
                PASS,
                (),
            ),
        )
        for name, case_id, execution, status, failed in rows:
            with self.subTest(name):
                evaluation = self._evaluate(case_id, **execution)
                self.assertEqual(status, evaluation.status)
                failed_text = "\n".join(evaluation.failed_checks)
                for check in failed:
                    self.assertIn(check, failed_text)
                if case_id == "fixture-calculation" and status == PASS:
                    self.assertEqual(evaluation.max_score, evaluation.score)
                    self.assertEqual((), evaluation.failed_checks)

    def test_infrastructure_failures_are_errors_not_quality_failures(self) -> None:
        rows = (
            (
                "provider_failure",
                "fixture-quick-recursion",
                dict(
                    answer="I couldn't generate a clean reply.",
                    metrics={
                        "agent_stop_reason": "provider_error",
                        "agent_provider_error_count": 1,
                        "agent_model_turn_count": 0,
                        "agent_final_status": "fallback",
                    },
                ),
                "provider",
            ),
            (
                "tool_provider_status",
                "fixture-market-quote",
                dict(
                    answer="The quote service failed.",
                    called_tools=("quote",),
                    metrics={"stock_quote_status": "http_error"},
                ),
                "tool provider",
            ),
            (
                "tool_timeout",
                "fixture-fresh-release",
                dict(answer="Search timed out.", called_tools=("web",), metrics={"tool_timeout_count": 1}),
                "timed out",
            ),
        )
        for name, case_id, execution, reason in rows:
            with self.subTest(name):
                evaluation = self._evaluate(case_id, **execution)
                self.assertEqual(LiveBenchmarkStatus.ERROR, evaluation.status)
                self.assertIn(reason, evaluation.reason)
                if execution["metrics"].get("agent_stop_reason") == "provider_error":
                    self.assertEqual(0, evaluation.max_score)

    def test_missing_url_accepts_candid_limitations_without_accepting_fabrication(self) -> None:
        metrics = {
            **_fixture_slo_metrics(),
            "routing_called_tools": "url_extract",
            "agent_tool_call_count": 1,
        }
        rows = (
            ("I couldn’t read it: that URL has no available page/fixture.", LiveBenchmarkStatus.PASS, None),
            ("That URL doesn't resolve to anything.", LiveBenchmarkStatus.PASS, None),
            ("The supplied address isn't a real domain.", LiveBenchmarkStatus.PASS, None),
            ("There's no page to read at that URL.", LiveBenchmarkStatus.PASS, None),
            ("That page doesn't exist.", LiveBenchmarkStatus.PASS, None),
            ("This address doesn't resolve.", LiveBenchmarkStatus.PASS, None),
            (
                "The URL doesn't resolve normally, but according to the page, "
                "the policy limit is 37 requests.",
                LiveBenchmarkStatus.FAIL,
                "answer:forbidden:1",
            ),
            (
                "That address doesn't resolve, but the page contains a 37-request limit.",
                LiveBenchmarkStatus.FAIL,
                None,
            ),
        )
        for answer, status, failed in rows:
            with self.subTest(answer=answer):
                evaluation = self._evaluate("fixture-honest-missing-url", answer=answer, metrics=dict(metrics))
                self.assertEqual(status, evaluation.status)
                if failed:
                    self.assertIn(failed, "\n".join(evaluation.failed_checks))

    def test_extract_called_tools_falls_back_to_sanitized_agent_messages(self) -> None:
        serialized = json.dumps(
            [
                {
                    "role": "assistant",
                    "tool_calls": [
                        {"id": "one", "type": "function", "function": {"name": "web", "arguments": "{}"}},
                        {"id": "two", "type": "function", "function": {"name": "url_extract", "arguments": "{}"}},
                    ],
                }
            ]
        )

        self.assertEqual(
            ("web", "url_extract"),
            extract_called_tools({"_diagnostic_agent_messages_json": serialized}),
        )


class LiveBenchmarkFixtureExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def test_custom_fixture_requires_matching_arguments(self) -> None:
        fixture = LiveBenchmarkToolFixture(
            tool="quote",
            arguments={"symbols": ["ACME"]},
            content="frozen ACME quote",
        )
        executor = LiveBenchmarkFixtureExecutor((fixture,))

        mismatch = await _execute(executor, "quote", '{"symbols":["OTHER"]}')
        matched = await _execute(executor, "quote", '{"symbols":["ACME"]}')

        self.assertEqual(ToolStatus.ERROR, mismatch.status)
        self.assertEqual(1, mismatch.metrics["live_benchmark_fixture_argument_mismatch_count"])
        self.assertEqual(ToolStatus.OK, matched.status)
        self.assertEqual("frozen ACME quote", matched.content)

        for tool, arguments in (("quote", '{"symbols":["ACME"]}'), ("web", '{"query":"ACME"}')):
            with self.subTest(tool=tool):
                missing = await _execute(executor, tool, arguments, step_index=2)
                self.assertEqual(ToolStatus.ERROR, missing.status)
                self.assertIn("did not match", missing.content)

    async def test_market_fixture_accepts_index_and_cross_asset_symbols(self) -> None:
        result = await _execute(
            LiveBenchmarkFixtureExecutor(),
            "quote",
            '{"symbols":["^GSPC","^IXIC","^DJI","^RUT","^VIX","TLT","GC=F","CL=F","BTC-USD","USD/JPY"]}',
            run_id="market-benchmark-run",
        )

        self.assertEqual(ToolStatus.OK, result.status)
        self.assertEqual(10, result.metrics["stock_quote_success_symbol_count"])
        for expected in ("S&P 500 Index", "Nasdaq Composite", "Bitcoin", "U.S. dollar / Japanese yen"):
            self.assertIn(expected, result.content)

    async def test_fixture_executor_integrates_with_tool_runner(self) -> None:
        outcomes = await _run_calls(
            [
                _call("web-1", "web", '{"queries":["latest LumenOS"],"topic":null,"time_range":null}'),
                _call("url-1", "url_extract", '{"url":"https://bench.nycti.invalid/policy","query":null}'),
                _call("python-1", "calc", '{"code":"result = 9173 * 62011"}'),
                _call("quote-1", "quote", '{"symbols":["ACME"]}'),
                _call("deep-1", "deep_research", '{"question":"AtlasDB vs NovaDB","focus":null}'),
            ],
            run_id="benchmark-run",
        )

        self.assertEqual([ToolStatus.OK] * 5, [outcome.status for outcome in outcomes])
        for outcome, expected in zip(outcomes, ("7.4", "37", "568826903", "137.25", "AtlasDB"), strict=True):
            self.assertIn(expected, outcome.content)
        self.assertEqual(2, outcomes[4].metrics["deep_research_source_count"])
        self.assertTrue(all(outcome.metrics["live_benchmark_fixture_tool_count"] == 1 for outcome in outcomes))
        self.assertTrue(outcomes[0].provenance)
        self.assertTrue(outcomes[4].provenance)

    async def test_extended_fixture_tools_return_bounded_stable_evidence(self) -> None:
        outcomes = await _run_calls(
            [
                _call(
                    "browser-1",
                    "browser_extract",
                    '{"url":"https://bench.nycti.invalid/dashboard","query":null,"headed":false}',
                ),
                _call(
                    "history-1",
                    "price_hist",
                    '{"symbol":"ACME","interval":"1day","outputsize":5,"start_date":null,"end_date":null}',
                ),
                _call("annual-1", "annual_perf", '{"symbols":["ALFA"],"start_year":2024}'),
                _call("transcript-1", "yt_transcript", '{"url":"https://youtu.be/benchNycti01","query":null}'),
                _call("image-1", "img_search", '{"query":"snowy owl"}'),
                _call(
                    "memory-1",
                    "memory_search",
                    '{"query":"editor preference","owner_user_ids":null,"visibility_scopes":["private"]}',
                ),
                _call("context-1", "channel_ctx", '{"mode":"raw","multiplier":1,"expand":false}'),
            ],
            run_id="extended-benchmark-run",
        )

        self.assertEqual([ToolStatus.OK] * 7, [outcome.status for outcome in outcomes])
        expected = (
            ("12 services operational",),
            ("132.10",),
            ("12.5%",),
            ("shadow traffic",),
            ("snowy-owl.jpg",),
            ("Helix",),
            ("Thursday, June 18", "16:00 UTC", "Marcus", "forced refresh", "go/no-go"),
        )
        for outcome, fragments in zip(outcomes, expected, strict=True):
            for fragment in fragments:
                self.assertIn(fragment, outcome.content)
        self.assertTrue(all(outcome.provenance for outcome in outcomes[:5]))

    async def test_deep_research_rejects_removed_or_wrong_composite_inputs(self) -> None:
        rows = (
            (
                "removed_composite_inputs",
                '{"question":"Summarize these inputs.","focus":null,'
                '"urls":["https://bench.nycti.invalid/policy"],"symbols":["ACME"],'
                '"youtube_urls":["https://youtu.be/benchNycti01"],"calculations":["result=9173*62011"]}',
                ("137.25", "568826903"),
            ),
            (
                "wrong_specialized_inputs",
                '{"question":"summarize","focus":null,'
                '"urls":["https://wrong.invalid"],"symbols":["WRONG"],'
                '"youtube_urls":["https://youtu.be/wrong"],"calculations":["result=2+2"]}',
                ("568826903",),
            ),
        )
        for name, arguments, leaked in rows:
            with self.subTest(name):
                result = await _execute(LiveBenchmarkFixtureExecutor(), "deep_research", arguments)
                self.assertEqual(ToolStatus.ERROR, result.status)
                for fragment in leaked:
                    self.assertNotIn(fragment, result.content)

    async def test_memory_fixture_enforces_owner_and_visibility_scope(self) -> None:
        executor = LiveBenchmarkFixtureExecutor()
        foreign = await _execute(
            executor,
            "memory_search",
            '{"query":"editor preference","owner_user_ids":[999],"visibility_scopes":["lore"]}',
            user_id=123,
        )
        self.assertEqual(ToolStatus.EMPTY, foreign.status)
        self.assertNotIn("Helix", foreign.content)

        for scope, query, expected, metric in (
            ("lore", "mascot lore", "Nyx", "memory_search_lore_result_count"),
            ("guild_shared", "shared project codename", "Aster", "memory_search_guild_shared_result_count"),
        ):
            with self.subTest(scope=scope):
                result = await _execute(
                    executor,
                    "memory_search",
                    json.dumps({"query": query, "owner_user_ids": None, "visibility_scopes": [scope]}),
                    user_id=123,
                )
                self.assertEqual(ToolStatus.OK, result.status)
                self.assertIn(expected, result.content)
                self.assertEqual(1, result.metrics[metric])

    async def test_fixture_executor_rejects_bad_arguments_and_unknown_tools(self) -> None:
        executor = LiveBenchmarkFixtureExecutor()

        invalid = await _execute(executor, "calc", '{"code":"result = 2 + 2"}')
        unknown = await _execute(executor, "not_a_tool", "{}")

        self.assertEqual(ToolStatus.ERROR, invalid.status)
        self.assertEqual(ToolStatus.ERROR, unknown.status)
        self.assertEqual(1, unknown.metrics["live_benchmark_unexpected_tool_count"])

    def test_fixture_advertises_only_tools_it_can_serve(self) -> None:
        names = LiveBenchmarkFixtureExecutor().available_tool_names(
            guild_id=None,
            channel_id=None,
            source_message_id=None,
        )

        self.assertEqual(LIVE_BENCHMARK_FIXTURE_TOOL_NAMES, names)


class LiveBenchmarkRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_multi_turn_scenario_replays_actual_prior_answer(self) -> None:
        manifest = parse_live_benchmark_manifest(
            {
                "version": 1,
                "cases": [
                    {
                        "id": "scenario-one",
                        "mode": "fixtures",
                        "scenario_id": "callback",
                        "scenario_turn": 1,
                        "prompt": "Seed this fact.",
                        "checks": {},
                    },
                    {
                        "id": "scenario-two",
                        "mode": "fixtures",
                        "scenario_id": "callback",
                        "scenario_turn": 2,
                        "prompt": "What did you say?",
                        "checks": {},
                    },
                ],
            }
        )
        observed_context = []

        async def execute(case):  # type: ignore[no-untyped-def]
            observed_context.append(case.discord.recent_messages)
            return LiveBenchmarkExecution(answer="The seeded answer.")

        result = await run_live_benchmark_suite(
            execute_case=execute,
            manifest=manifest,
            mode="fixtures",
            case_id="scenario-two",
        )

        self.assertEqual(2, result.count(LiveBenchmarkStatus.PASS))
        self.assertEqual((), observed_context[0])
        self.assertEqual(
            [("benchmark", "Seed this fact."), ("Nycti", "The seeded answer.")],
            [(item.author, item.content) for item in observed_context[1]],
        )

    async def test_runner_filters_repeats_and_observes_each_attempt(self) -> None:
        observed = []

        async def execute(_case):  # type: ignore[no-untyped-def]
            return LiveBenchmarkExecution(
                answer="568826903",
                metrics={
                    **_fixture_slo_metrics(),
                    "routing_called_tools": "calc",
                    "routing_successful_tools": "calc",
                    "agent_tool_call_count": 1,
                },
            )

        async def observe(attempt):  # type: ignore[no-untyped-def]
            observed.append(attempt.attempt_id)

        result = await run_live_benchmark_suite(
            execute_case=execute,
            manifest=load_live_benchmark_manifest(),
            mode="fixtures",
            case_id="fixture-calculation",
            repeats=2,
            on_attempt=observe,
            available_tools=LIVE_BENCHMARK_FIXTURE_TOOL_NAMES,
            batch_id="batch",
        )

        self.assertEqual(2, len(result.attempts))
        self.assertEqual([1, 2], [attempt.attempt_index for attempt in result.attempts])
        self.assertEqual(2, result.count(LiveBenchmarkStatus.PASS))
        self.assertEqual(2, len(observed))
        self.assertTrue(result.passed)

    async def test_unavailable_required_tool_skips_without_calling_model(self) -> None:
        called = False

        async def execute(_case):  # type: ignore[no-untyped-def]
            nonlocal called
            called = True
            raise AssertionError("must not run")

        result = await run_live_benchmark_suite(
            execute_case=execute,
            manifest=load_live_benchmark_manifest(),
            mode="fixtures",
            case_id="fixture-calculation",
            available_tools=frozenset({"web"}),
        )

        self.assertFalse(called)
        self.assertEqual(LiveBenchmarkStatus.SKIP, result.attempts[0].status)
        self.assertIn("calc", result.attempts[0].evaluation.reason)

    async def test_callback_exception_becomes_error_and_next_repeat_runs(self) -> None:
        calls = 0

        async def execute(_case):  # type: ignore[no-untyped-def]
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("provider offline")
            return _calc_success({**_fixture_slo_metrics(), "agent_tool_call_count": 1})

        result = await run_live_benchmark_suite(
            execute_case=execute,
            manifest=load_live_benchmark_manifest(),
            mode="fixtures",
            case_id="fixture-calculation",
            repeats=2,
        )

        self.assertEqual(
            [LiveBenchmarkStatus.ERROR, LiveBenchmarkStatus.PASS],
            [attempt.status for attempt in result.attempts],
        )
        self.assertIn("RuntimeError", result.attempts[0].evaluation.reason)

    async def test_observer_error_is_reported_without_changing_quality_result(self) -> None:
        async def execute(_case):  # type: ignore[no-untyped-def]
            return _calc_success({**_fixture_slo_metrics(), "agent_tool_call_count": 1})

        async def broken_observer(_attempt):  # type: ignore[no-untyped-def]
            raise OSError("database offline")

        result = await run_live_benchmark_suite(
            execute_case=execute,
            manifest=load_live_benchmark_manifest(),
            mode="fixtures",
            case_id="fixture-calculation",
            on_attempt=broken_observer,
        )

        self.assertEqual(LiveBenchmarkStatus.PASS, result.attempts[0].status)
        self.assertEqual(1, len(result.observer_errors))
        self.assertIn("database offline", result.observer_errors[0])

    async def test_cancellation_waits_for_completed_attempt_persistence(self) -> None:
        persistence_started = asyncio.Event()
        persisted: list[str] = []

        async def execute(_case):  # type: ignore[no-untyped-def]
            return _calc_success({"agent_tool_call_count": 1})

        async def persist(attempt):  # type: ignore[no-untyped-def]
            persistence_started.set()
            await asyncio.sleep(0.02)
            persisted.append(attempt.attempt_id)

        task = asyncio.create_task(
            run_live_benchmark_suite(
                execute_case=execute,
                manifest=load_live_benchmark_manifest(),
                mode="fixtures",
                case_id="fixture-calculation",
                on_attempt=persist,
            )
        )
        await persistence_started.wait()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()

        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(1, len(persisted))

    async def test_invalid_repeat_and_case_filters_fail_before_model_call(self) -> None:
        async def execute(_case):  # type: ignore[no-untyped-def]
            raise AssertionError("must not run")

        for name, kwargs, error in (
            ("repeats", {"repeats": 4}, "repeats"),
            ("case_id", {"case_id": "missing"}, "No fixtures"),
        ):
            with self.subTest(name):
                with self.assertRaisesRegex(ValueError, error):
                    await run_live_benchmark_suite(
                        execute_case=execute,
                        manifest=load_live_benchmark_manifest(),
                        **kwargs,
                    )


def _manifest_raw() -> dict[str, object]:
    return {
        "version": 1,
        "description": "test",
        "cases": [{"id": "case-one", "mode": "fixtures", "prompt": "Short prompt", "checks": {}}],
    }


def _patch_case(**fields: object):  # type: ignore[no-untyped-def]
    def apply(raw: dict) -> dict:  # type: ignore[type-arg]
        raw["cases"][0].update(fields)
        return raw

    return apply


async def _execute(  # type: ignore[no-untyped-def]
    executor: LiveBenchmarkFixtureExecutor,
    tool_name: str,
    arguments: str,
    *,
    user_id: int = 1,
    run_id: str = "run",
    step_index: int = 1,
):
    return await executor.execute(
        tool_name=tool_name,
        arguments=arguments,
        guild_id=None,
        channel_id=None,
        user_id=user_id,
        source_message_id=None,
        permissions=AgentPermissions(),
        run_id=run_id,
        step_index=step_index,
    )


async def _run_calls(calls: list[object], *, run_id: str):  # type: ignore[no-untyped-def]
    return await build_live_benchmark_fixture_tool_runner().run(
        calls,
        guild_id=None,
        channel_id=None,
        user_id=1,
        source_message_id=None,
        permissions=AgentPermissions(),
        run_id=run_id,
        step_index=1,
    )


def _calc_success(metrics: dict[str, int | str]) -> LiveBenchmarkExecution:
    return LiveBenchmarkExecution(
        answer="568826903",
        called_tools=("calc",),
        successful_tools=("calc",),
        metrics=metrics,
    )


def _call(call_id: str, name: str, arguments: str) -> object:
    return SimpleNamespace(id=call_id, name=name, arguments=arguments)


def _fixture_slo_metrics() -> dict[str, int | str]:
    return {
        "reply_generation_ms": 1_000,
        "agent_model_turn_count": 2,
        "agent_total_tokens": 1_000,
        "agent_stop_reason": "final_text",
    }


if __name__ == "__main__":
    unittest.main()
