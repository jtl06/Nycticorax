from dataclasses import replace
import json
import unittest

from nycti_benchmarks.discord_context import build_live_benchmark_message_context
from nycti_benchmarks.contracts import LIVE_BENCHMARK_FIXTURE_NOW, LiveBenchmarkDiscordMessage, LiveBenchmarkExecution
from nycti_benchmarks.scenarios import case_with_scenario_history
from nycti_benchmarks.suite import (
    evaluate_live_benchmark,
    load_live_benchmark_manifest,
    run_live_benchmark_suite,
)


class BadBotRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_market_report_fixture_receipt_reaches_next_turn(self):
        from nycti.chat.tool_io import RequestScope
        from nycti_benchmarks.fixtures import LiveBenchmarkFixtureExecutor
        from nycti.market_receipts import RECEIPTS_KEY, serialize_receipts
        executor = LiveBenchmarkFixtureExecutor(market_watchlist_symbols=("GOOG", "MSFT"))
        result = await executor.execute(
            tool_name="market_report", scope=RequestScope(user_id=1),
            arguments='{"symbols":["NVDA","AMD","MU"],"session":"latest","finish":true}',
        )
        self.assertTrue(result.terminal)
        self.assertIn("NVDA: $210.25", result.direct_reply)
        metrics = {RECEIPTS_KEY: serialize_receipts((result.receipt,))}
        from nycti_benchmarks.diagnostics import grounding_passed
        proof = {**metrics, "server_rendered_reply_count": 1, "market_report_success_count": 3}
        self.assertTrue(grounding_passed(proof))
        for invalid in ("[]", "not JSON", '[{"rows":[{"price":true}]}]', '[{"rows":[{"price":Infinity}]}]'):
            with self.subTest(receipts=invalid):
                self.assertFalse(grounding_passed({**proof, RECEIPTS_KEY: invalid, "routing_grounding_quality_score": 100}))
        self.assertFalse(grounding_passed({**proof, "market_report_success_count": 0}))
        manifest = load_live_benchmark_manifest()
        case = case_with_scenario_history(
            manifest.get_case("fixture-badbot-basket-3"),
            [(manifest.get_case("fixture-badbot-basket-2"), LiveBenchmarkExecution(result.direct_reply, metrics))],
            repeat=1,
        )
        context = await build_live_benchmark_message_context(
            case, channel_context_limit=12, now=LIVE_BENCHMARK_FIXTURE_NOW,
        )
        lines = "\n".join(context.context_lines).splitlines()
        receipt = next(line for line in lines if line.startswith("[public market report receipt "))
        public, = json.loads(receipt.split("] ", 1)[1])
        self.assertEqual(public["requested_symbols"], ["AMD", "MU", "NVDA"])
        self.assertEqual(public["requested_session"], "latest")

    def test_scoring_rejects_wrong_scope_ungrounded_and_repeated_calls(self):
        case = load_live_benchmark_manifest().get_case("fixture-badbot-basket-2")
        metrics = {
            "agent_stop_reason": "final_text", "agent_model_turn_count": 2,
            "agent_total_tokens": 200, "reply_generation_ms": 200,
            "routing_grounding_quality_score": 100, "agent_tool_call_count": 1,
            "stock_quote_success_symbol_count": 3,
        }
        good = LiveBenchmarkExecution(
            answer="NVDA $210.25; AMD $190.10; MU $135.50 overnight.",
            metrics=metrics, called_tools=("quote",), successful_tools=("quote",),
        )
        self.assertEqual(evaluate_live_benchmark(case, good).status, "pass")
        for bad in (
            replace(good, answer="GOOG $205; MSFT $510."),
            replace(good, answer="NVDA $210.25; AMD $190.10."),
            replace(good, answer="NVDA $211.25; AMD $190.10; MU $135.50."),
            replace(good, metrics={**metrics, "routing_grounding_quality_score": 0}),
            replace(good, metrics={**metrics, "agent_tool_call_count": 4}),
        ):
            with self.subTest(answer=bad.answer, metrics=bad.metrics):
                self.assertEqual(evaluate_live_benchmark(case, bad).status, "fail")

    async def test_failed_actual_answer_is_carried_forward_not_replaced_with_gold(self):
        observed = []

        async def execute(case):
            observed.append(case)
            return LiveBenchmarkExecution(answer="Wrong response: a motivational saying.")

        result = await run_live_benchmark_suite(
            execute_case=execute, manifest=load_live_benchmark_manifest(),
            mode="fixtures", case_id="fixture-badbot-basket-2", repeats=2,
        )
        self.assertEqual(len(result.attempts), 4)
        followups = [case for case in observed if case.scenario_turn == 2]
        self.assertEqual(len(followups), 2)
        for case in followups:
            self.assertEqual(case.discord.recent_messages[-1].content, "Wrong response: a motivational saying.")
            self.assertEqual(case.context.market_watchlist, "GOOG, MSFT")
            self.assertEqual(len(case.discord.recent_messages), 2)

    async def test_long_bot_report_preserves_scope_but_user_imitation_does_not(self):
        symbols = ("NVDA", "AMD", "MU", "SNDK", "INTC", "SPCX", "SPY", "QQQ", "GOOG", "MSFT")
        report = "Quotes:\n" + "\n".join(
            f"- {symbol}: $100.00 | +1.00% vs close $99.01 | overnight market " + " " * 30
            for symbol in symbols
        )
        case = load_live_benchmark_manifest().get_case("fixture-badbot-basket-3")
        for author in ("Nycti", "Member A"):
            with self.subTest(author=author):
                message = LiveBenchmarkDiscordMessage(author, report, minutes_ago=1)
                replay = replace(case, discord=replace(case.discord, recent_messages=(message,)))
                self.assertIn("MSFT", replay.discord.recent_messages[-1].content)
                context = await build_live_benchmark_message_context(
                    replay, channel_context_limit=12, now=LIVE_BENCHMARK_FIXTURE_NOW,
                )
                lines = "\n".join(context.context_lines)
                if author == "Nycti":
                    self.assertIn("visible report symbols: " + ", ".join(symbols), lines)
                else:
                    self.assertNotIn("visible report symbols:", lines)

    def test_narrowed_scope_and_topic_change_have_negative_checks(self):
        manifest = load_live_benchmark_manifest()
        narrow = manifest.get_case("fixture-badbot-basket-4")
        self.assertTrue(narrow.checks.forbidden_answer_regex)
        changed = manifest.get_case("fixture-badbot-basket-5")
        self.assertEqual(changed.checks.max_tool_calls, 0)
        self.assertTrue(changed.checks.forbidden_answer_regex)
