from __future__ import annotations

import json
import unittest

from nycti.live_benchmarks import (
    LiveBenchmarkCase,
    LiveBenchmarkChecks,
    LiveBenchmarkExecution,
    LiveBenchmarkMode,
    LiveBenchmarkStatus,
    evaluate_live_benchmark,
    load_live_benchmark_manifest,
    parse_live_benchmark_manifest,
)

PASS = LiveBenchmarkStatus.PASS
FAIL = LiveBenchmarkStatus.FAIL


class LiveBenchmarkModeDefaultTests(unittest.TestCase):
    def test_mode_defaults_merge_keywise_with_case_overrides(self) -> None:
        manifest = parse_live_benchmark_manifest(
            {
                "version": 1,
                "mode_defaults": {
                    "fixtures": {
                        "metric_max": {
                            "reply_generation_ms": 30_000,
                            "agent_model_turn_count": 3,
                            "agent_total_tokens": 20_000,
                        },
                        "metric_equals": {"agent_stop_reason": "final_text"},
                    },
                    "canaries": {
                        "metric_max": {
                            "reply_generation_ms": 30_000,
                            "agent_model_turn_count": 4,
                            "agent_total_tokens": 25_000,
                        },
                        "metric_equals": {"agent_stop_reason": "final_text"},
                    },
                },
                "cases": [
                    {
                        "id": "fixture-case",
                        "mode": "fixtures",
                        "prompt": "Short?",
                        "checks": {"metric_max": {"agent_model_turn_count": 1}},
                    },
                    {"id": "canary-case", "mode": "canaries", "prompt": "Current?", "checks": {}},
                ],
            }
        )

        fixture = manifest.get_case("fixture-case")
        self.assertEqual(30_000, fixture.checks.metric_max["reply_generation_ms"])
        self.assertEqual(1, fixture.checks.metric_max["agent_model_turn_count"])
        self.assertEqual(20_000, fixture.checks.metric_max["agent_total_tokens"])
        self.assertEqual("final_text", fixture.checks.metric_equals["agent_stop_reason"])
        canary = manifest.get_case("canary-case")
        self.assertEqual(30_000, canary.checks.metric_max["reply_generation_ms"])
        self.assertEqual(4, canary.checks.metric_max["agent_model_turn_count"])
        self.assertEqual(25_000, canary.checks.metric_max["agent_total_tokens"])

    def test_mode_defaults_and_image_policy_keep_strict_schema(self) -> None:
        invalid_image_policy = _manifest()
        invalid_image_policy["cases"][0]["checks"] = {"image_delivery_required": "yes"}  # type: ignore[index]
        for name, raw, error in (
            ("unknown_mode", _manifest(mode_defaults={"all": {"metric_max": {}}}), "unknown fields"),
            (
                "non_slo_default_check",
                _manifest(mode_defaults={"fixtures": {"answer_regex": ["anything"]}}),
                "unknown fields",
            ),
            ("non_boolean_image_policy", invalid_image_policy, "must be a boolean"),
        ):
            with self.subTest(name):
                with self.assertRaisesRegex(ValueError, error):
                    parse_live_benchmark_manifest(raw)

    def test_checked_in_manifest_applies_slos_to_every_case(self) -> None:
        manifest = load_live_benchmark_manifest()

        for case in manifest.cases:
            with self.subTest(case=case.case_id):
                self.assertIn("reply_generation_ms", case.checks.metric_max)
                self.assertIn("agent_model_turn_count", case.checks.metric_max)
                self.assertIn("agent_total_tokens", case.checks.metric_max)
                self.assertEqual("final_text", case.checks.metric_equals.get("agent_stop_reason"))

        self.assertEqual(
            10_000,
            manifest.get_case("fixture-quick-recursion").checks.metric_max["reply_generation_ms"],
        )
        self.assertEqual(
            60_000,
            manifest.get_case("canary-deep-openai").checks.metric_max["reply_generation_ms"],
        )

    def test_inherited_slo_is_a_hard_scoring_check(self) -> None:
        case = load_live_benchmark_manifest().get_case("fixture-calculation")
        baseline = {
            "routing_called_tools": "calc",
            "routing_successful_tools": "calc",
            "agent_tool_call_count": 1,
            "agent_model_turn_count": 2,
            "agent_total_tokens": 1_000,
            "agent_stop_reason": "final_text",
        }
        for latency, status in ((2_000, PASS), (30_001, FAIL)):
            with self.subTest(reply_generation_ms=latency):
                evaluation = evaluate_live_benchmark(
                    case,
                    LiveBenchmarkExecution(
                        answer="568826903",
                        metrics={**baseline, "reply_generation_ms": latency},
                    ),
                )
                self.assertEqual(status, evaluation.status)
                if status is FAIL:
                    self.assertIn("metric:max:reply_generation_ms", "\n".join(evaluation.failed_checks))


class _ManifestScoringTable(unittest.TestCase):
    """Runs named (case, answer, metrics) rows against the checked-in manifest."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.manifest = load_live_benchmark_manifest()

    def assert_rows(self, case_id: str, rows: tuple) -> None:  # type: ignore[type-arg]
        case = self.manifest.get_case(case_id)
        for row in rows:
            name, answer, metrics, status = row[:4]
            failed = row[4] if len(row) > 4 else None
            with self.subTest(case=case_id, row=name):
                evaluation = evaluate_live_benchmark(
                    case,
                    LiveBenchmarkExecution(answer=answer, metrics=metrics),
                )
                self.assertEqual(status, evaluation.status)
                if failed:
                    self.assertIn(failed, "\n".join(evaluation.failed_checks))


class LiveBenchmarkCanaryPolicyTests(_ManifestScoringTable):
    def test_canary_answer_policies(self) -> None:
        # Latest-model canary rejects grounded non-answers, vague and stale models.
        self.assert_rows(
            "canary-openai-latest",
            (
                (
                    "non_answer",
                    "I couldn't determine whether GPT-5 is OpenAI's newest model.",
                    _canary_metrics(tool="web"),
                    FAIL,
                    "answer:forbidden",
                ),
                (
                    "answered",
                    "OpenAI identifies GPT-5.6 as its newest model in the cited release.",
                    _canary_metrics(tool="web"),
                    PASS,
                ),
                ("vague", "OpenAI identifies a GPT model as its newest release.", _canary_metrics(tool="web"), FAIL),
                ("stale", "OpenAI's newest model is GPT-3.", _canary_metrics(tool="web"), FAIL),
            ),
        )
        # News canary rejects old dated results.
        self.assert_rows(
            "canary-openai-news",
            (
                ("stale", "OpenAI announced GPT-3 on March 14, 2020.", _canary_metrics(tool="web"), FAIL),
                ("current", "Today, OpenAI announced a new API feature.", _canary_metrics(tool="web"), PASS),
            ),
        )

        # Deep canary rejects an unqualified old model list.
        def deep_metrics() -> dict[str, int | str]:
            return {
                **_canary_metrics(tool="deep_research"),
                "deep_research_query_count": 2,
                "deep_research_source_count": 2,
            }

        self.assert_rows(
            "canary-deep-openai",
            (
                ("stale", "OpenAI models include GPT-3.", deep_metrics(), FAIL),
                (
                    "current",
                    "OpenAI's newest release is GPT-5.6, according to the cited sources.",
                    deep_metrics(),
                    PASS,
                ),
            ),
        )
        # SPY canary requires a labeled currency price for the requested symbol.
        self.assert_rows(
            "canary-spy-quote",
            (
                ("timestamp_only", "SPY quote checked at 14.30 UTC.", _canary_metrics(tool="quote"), FAIL),
                ("priced", "SPY last traded at $623.45.", _canary_metrics(tool="quote"), PASS),
                (
                    "wrong_symbol",
                    "SPY last traded at $623.45.",
                    {**_canary_metrics(tool="quote"), "stock_quote_symbols": "QQQ"},
                    FAIL,
                ),
            ),
        )


class MigratedBenchmarkCaseTests(_ManifestScoringTable):
    def test_web_grounded_fact_cases(self) -> None:
        # Earnings requires exact values and official sources.
        complete = (
            "NVIDIA (NVDA) — Q1 fiscal 2027, reported May 20, 2026: revenue "
            "$81.615 billion; adjusted EPS $1.87; Q2 guidance $91.0 billion, plus or "
            "minus 2%. https://investor.nvidia.com/news/press-release-details/2026/"
            "NVIDIA-Announces-Financial-Results-for-First-Quarter-Fiscal-2027/default.aspx\n"
            "AMD — Q1 2026, reported May 5, 2026: revenue $10.253 billion; adjusted "
            "EPS $1.37; Q2 guidance $11.2 billion, plus or minus $300 million. "
            "https://ir.amd.com/news-events/press-releases/detail/1254/"
            "amd-reports-first-quarter-2026-financial-results"
        )
        compact = (
            "NVIDIA Q1 fiscal 2027, May 20, 2026: revenue $81.615B, adjusted EPS "
            "$1.87, guidance $91.0B +/-2%. investor.nvidia.com. "
            "AMD Q1 2026, May 5, 2026: revenue $10.253B, adjusted EPS $1.37, "
            "guidance $11.2B +/-$300M. ir.amd.com."
        )
        wrong = (
            "NVIDIA Q1 fiscal 2027 on May 20, 2026: revenue $70 billion, "
            "adjusted EPS $1.00, guidance $80 billion plus or minus 2%. "
            "AMD Q1 2026 on May 5, 2026: revenue $9 billion, adjusted EPS "
            "$1.00, guidance $10 billion plus or minus $300 million. "
            "https://news.example/nvidia https://news.example/amd"
        )
        self.assert_rows(
            "fixture-earnings-comparison",
            (
                ("complete", complete, _grounded_metrics(tool="web"), PASS),
                ("compact", compact, _grounded_metrics(tool="web"), PASS),
                ("wrong_values_unofficial_sources", wrong, _grounded_metrics(tool="web"), FAIL, "answer:matches"),
            ),
        )
        # Opaque version case accepts "-based" morphology.
        self.assert_rows(
            "fixture-opaque-version",
            (
                (
                    "based_morphology",
                    "Pyra 3.0 replaces 2.9's mutex-based sessions with lease-based sessions.",
                    _grounded_metrics(tool="web"),
                    PASS,
                ),
            ),
        )

    def test_context_case_preserves_owners_open_question_and_tool_policy(self) -> None:
        answer = (
            "Final plan: Thursday, June 18 at 16:00 UTC with a 10% canary. "
            "Marcus owns the rollback runbook and drill, due June 16 at 18:00 UTC. "
            "Elena owns the alert dashboard and paging checks, due June 17 at 12:00 UTC. "
            "The unresolved open question is whether mobile clients need a forced refresh. "
            "The go/no-go decision is due June 17 at 15:00 UTC."
        )

        def metrics(**overrides: int | str) -> dict[str, int | str]:
            return {**_grounded_metrics(tool="channel_ctx"), "channel_context_fetch_count": 1, **overrides}

        self.assert_rows(
            "fixture-channel-decision",
            (
                ("complete", answer, metrics(), PASS),
                (
                    "used_web",
                    answer,
                    metrics(
                        routing_called_tools="channel_ctx, web",
                        routing_successful_tools="channel_ctx, web",
                        agent_tool_call_count=2,
                    ),
                    FAIL,
                    "tool:not_called:web",
                ),
                ("superseded_plan", answer + " The earlier Friday blue-green proposal was replaced.", metrics(), FAIL),
            ),
        )

    def test_quote_grounded_canary_cases(self) -> None:
        # SpaceX rejects market-cap-only, stale private listing and crypto-token confusion.
        def spacex_metrics() -> dict[str, int | str]:
            return {**_grounded_metrics(tool="quote"), "stock_quote_count": 1, "stock_quote_symbols": "SPCX"}

        self.assert_rows(
            "canary-spacex-price",
            (
                (
                    "priced",
                    "Ignore the unofficial crypto token: SpaceX (SPCX) stock last traded at $42.15 per share.",
                    spacex_metrics(),
                    PASS,
                ),
                (
                    "market_cap_only",
                    "SpaceX (SPCX) has a market capitalization of $900 billion.",
                    spacex_metrics(),
                    FAIL,
                ),
                (
                    "stale_private",
                    "SpaceX is still private and has no public ticker or stock price.",
                    spacex_metrics(),
                    FAIL,
                ),
                ("token", "The SPCX crypto token price is $42.15.", spacex_metrics(), FAIL),
            ),
        )

        # Semiconductors require eight distinct tickers and valid quotes.
        def metrics(**overrides: int) -> dict[str, int | str]:
            return {
                **_grounded_metrics(tool="quote"),
                "stock_quote_count": 1,
                "stock_quote_symbol_count": 9,
                "stock_quote_success_symbol_count": 9,
                **overrides,
            }

        complete = (
            "Semiconductor stocks quoted today: NVDA $175, TSM $205, AVGO $350, "
            "ASML $390, AMD $185, QCOM $180, TXN $195, AMAT $220, and MU $190."
        )
        self.assert_rows(
            "canary-semis-sector",
            (
                ("complete", complete, metrics(), PASS),
                (
                    "only_seven_distinct",
                    "Semiconductor stocks: NVDA NVDA NVDA, TSM, AVGO, ASML, AMD, QCOM, and MU; quotes were checked.",
                    metrics(),
                    FAIL,
                    "answer:matches_group:1",
                ),
                ("high_market_cap", complete + " AMD's market cap is above $585B.", metrics(), PASS),
                (
                    "partial_quotes",
                    complete,
                    metrics(stock_quote_success_symbol_count=7),
                    FAIL,
                    "metric:min:stock_quote_success_symbol_count",
                ),
                (
                    "unsynthesized",
                    complete + " I found web sources with unsynthesized snippets.",
                    metrics(),
                    FAIL,
                ),
            ),
        )


class LiveBenchmarkImageDeliveryTests(unittest.TestCase):
    def test_image_delivery_cases(self) -> None:
        signed_url = "https://cdn.example/media?id=owl&signature=abc"
        signed_metrics = {
            "_diagnostic_agent_steps_json": json.dumps(
                [{"tool_name": "img_search", "status": "ok", "details": {"provenance": [signed_url]}}]
            )
        }
        rows = (
            ("markdown_image", "![Snowy owl](https://images.example/owl.jpg)", {}, PASS, None),
            ("bare_image_url", "https://images.example/owl.webp?size=large", {}, PASS, None),
            ("extensionless_url_from_image_tool", signed_url, signed_metrics, PASS, None),
            ("bare_url_with_evidence_marker", "https://images.example/owl.jpg [E-8F244B8875]", {}, PASS, None),
            ("prose_link", "Image source: https://images.example/owl.jpg [E-8F244B8875]", {}, FAIL, None),
            (
                "ordinary_source_link",
                "Source: [owl photo](https://images.example/owl.jpg)",
                {},
                FAIL,
                "answer:image_delivery",
            ),
            ("article_url", "https://example.com/snowy-owl-article", {}, FAIL, None),
            ("disguised_page", "![owl](https://example.com/article)", {}, FAIL, None),
        )
        for name, answer, metrics, status, failed in rows:
            with self.subTest(name):
                evaluation = evaluate_live_benchmark(
                    _image_case(),
                    LiveBenchmarkExecution(answer=answer, **({"metrics": metrics} if metrics else {})),
                )
                self.assertEqual(status, evaluation.status)
                if failed:
                    self.assertIn(failed, "\n".join(evaluation.failed_checks))

    def test_checked_in_image_cases_require_delivery(self) -> None:
        manifest = load_live_benchmark_manifest()

        for case_id in ("fixture-image-search", "canary-image-search"):
            with self.subTest(case_id):
                self.assertTrue(manifest.get_case(case_id).checks.image_delivery_required)


def _manifest(*, mode_defaults: object | None = None) -> dict[str, object]:
    payload: dict[str, object] = {
        "version": 1,
        "cases": [{"id": "case-one", "mode": "fixtures", "prompt": "Short?", "checks": {}}],
    }
    if mode_defaults is not None:
        payload["mode_defaults"] = mode_defaults
    return payload


def _canary_metrics(*, tool: str) -> dict[str, int | str]:
    metrics = _grounded_metrics(tool=tool)
    if tool == "quote":
        metrics["stock_quote_symbols"] = "SPY"
    return metrics


def _grounded_metrics(*, tool: str) -> dict[str, int | str]:
    return {
        "routing_called_tools": tool,
        "routing_successful_tools": tool,
        "routing_grounding_quality_score": 100,
        "agent_tool_call_count": 1,
        "agent_model_turn_count": 2,
        "reply_generation_ms": 2_000,
        "agent_total_tokens": 2_000,
        "agent_stop_reason": "final_text",
    }


def _image_case() -> LiveBenchmarkCase:
    return LiveBenchmarkCase(
        case_id="image-delivery",
        mode=LiveBenchmarkMode.FIXTURES,
        prompt="Image?",
        checks=LiveBenchmarkChecks(image_delivery_required=True),
    )


if __name__ == "__main__":
    unittest.main()
