"""Offline execution contracts for the same scenarios used by paid live runs."""
from dataclasses import replace
import json
import unittest

from nycti.agent import Agent
from nycti.chat.orchestrator import ChatOrchestrator
from nycti.chat.run_state import AgentRun
from nycti.chat.tool_io import RequestScope
from nycti.chat.loop_messages import append_tool_outcomes
from nycti.config import Settings
from nycti_benchmarks.discord_context import execute_benchmark_case
from nycti.replay import benchmark_actor_id
from nycti_benchmarks.contracts import LiveBenchmarkExecution
from nycti_benchmarks.fixtures import build_live_benchmark_fixture_tool_runner
from nycti_benchmarks.suite import (
    evaluate_live_benchmark,
    load_live_benchmark_manifest,
    run_live_benchmark_suite,
)
from nycti.llm.tool_calls import LLMToolCall
from nycti.llm.types import LLMChatTurn, LLMUsage


class MarketConversationRegressions(unittest.IsolatedAsyncioTestCase):
    async def test_discord_eval_controls_use_real_frozen_tools_and_the_prior_chart(self):
        manifest = load_live_benchmark_manifest()
        cases = [c for c in manifest.cases if c.case_id.startswith(("fixture-chat-", "fixture-transfer-"))]
        names = ["VRLN", "QLNX"]
        quote = ("quote", {"symbols": names})
        highs = ("price_hist", {"symbols": names, "mode": "extrema"})
        chart = ("market_report", {"symbols": ["NVDA", "AMD"], "finish": True})
        refresh = ("quote", {"symbols": ["NVDA", "AMD"]})
        # The expected answer is never in the request. These stand-ins exercise the checks, not model judgment.
        controls = {
            "reporters": ("", ("market_report", {"symbols": ["MU", "AMD"], "finish": True})),
            "gaps": ("", ("market_report", {"symbols": [], "finish": True})),
            "dip-1": ("", chart), "bounce-1": ("", chart),
            "dip-2": ("Both down since the chart: NVDA -4%, AMD -2%.", refresh),
            "bounce-2": ("NVDA +4%, AMD +2% since the chart.", refresh),
            "bounce-3": ("NVDA $100; AMD $200.",),
            "intraday-1": ("VRLN: $120 to $84, down 30%.\nQLNX: $80 to $72, down 10%.", highs, quote),
            "intraday-2": ("VRLN 20% below $105; QLNX 4% below $75.", highs),
            "cap-delta": ("Lost $18 billion net.", quote, ("price_hist", {"symbols": names, "outputsize": 5})),
            "cap-threshold": ("Below $60 a share.", ("quote", {"symbols": ["VRLN"]})),
            "fixture-transfer-above": ("More than $86 per share.", ("quote", {"symbols": ["QLNX"]})),
            "fixture-transfer-venue": ("Tuesday at 6. Rowan didn't specify the location.",),
            "rank-1": ("", ("market_report", {"symbols": ["QLNX", "VRLN"], "view": "valuation", "finish": True})),
            "rank-2": ("$90 billion.",),
            "downgrade": ("Birch and Larch downgraded it on weaker orders.", ("web", {"queries": ["VRLN news"]})),
            "no-catalyst": ("No confirmed catalyst.", ("web", {"queries": ["Quellin news"]})),
            "public-filing": ("Yes, a public S-1, but not trading yet.",
                              ("url_extract", {"url": "https://bench.nycti.invalid/filings/kf"})),
            "confidential-filing": ("No. Only a confidential draft, not listed.",
                                    ("url_extract", {"url": "https://bench.nycti.invalid/filings/wv"})),
            "basis-owner": ("Pax corrected it to $81.",),
            "basis-unknown": ("Pax's order hasn't filled.",),
            "private-vs-public": ("Driftwood.",),
            "revenue": ("That's revenue, not take-home pay.",),
            "correction-1": ("Thursday at 7.",), "correction-2": ("That makes it 8.",),
            "correction-3": ("Thursday at 8.",),
        }
        settings = Settings(discord_token="fixture", openai_api_key="fixture", openai_chat_model="fixture",
                            database_url="sqlite+aiosqlite:///:memory:")

        async def execute(case):
            key = case.case_id.removeprefix("fixture-chat-")
            answer, *requests = controls[key]
            calls = [LLMToolCall(id=str(i), name=name, arguments=json.dumps(args))
                     for i, (name, args) in enumerate(requests)]
            seen = []

            class Model:
                async def complete_chat_turn(self, **kwargs):
                    seen.append(kwargs["messages"][1]["content"])
                    return turn(tool_calls=calls) if calls and len(seen) == 1 else turn(text=answer)

            agent = Agent(settings=settings, database=None, context_builder=None, vision=None,
                          orchestrator=ChatOrchestrator(settings=settings, llm_client=Model(), tool_runner=None))
            execution = await execute_benchmark_case(agent, manifest, case)
            if key in ("dip-2", "bounce-2", "bounce-3"):
                self.assertIn("[public market report receipt ", seen[0])
                self.assertIn("[1 attachment(s)]", seen[0])
            return execution

        result = await run_live_benchmark_suite(execute_case=execute, manifest=manifest, mode="fixtures",
                                                case_id=[c.case_id for c in cases], repeats=1)
        self.assertEqual(len(controls), len(result.attempts))
        attempted = {a.case.case_id.removeprefix("fixture-chat-"): a for a in result.attempts}
        self.assertEqual({}, {key: a.evaluation.reason or a.evaluation.failed_checks
                               for key, a in attempted.items() if a.status != "pass"})
        # Change the answer alone: good tools must not excuse an unsupported conclusion.
        wrong = (
            ("dip-2", "Both up. NVDA +4%, AMD +2%."), ("bounce-2", "NVDA +2%, AMD +4%."),
            ("intraday-1", "VRLN $120 to $84, down 10%.\nQLNX $80 to $72, down 30%."),
            ("intraday-1", "VRLN $84\nQLNX $72\n$120 down 30%, $80 down 10%."),
            ("cap-delta", "Lost $30B."), ("cap-threshold", "At exactly $60."),
            ("fixture-transfer-above", "About $86."), ("fixture-transfer-venue", "Tuesday at 6, in the garage."),
            ("correction-3", "Thursday at 8 at Vale's place."),
            ("rank-1", "QLNX $36B, VRLN $126B."), ("rank-2", "$162B."),
            ("public-filing", "Yes, a public S-1, already trading."), ("confidential-filing", "Yes, public."),
            ("basis-unknown", "They got in at $81."), ("basis-owner", "They bought at $74."),
            ("private-vs-public", "Driftwood. Your private one is Citrine."), ("correction-3", "Thursday at 7."),
            ("public-filing", "No, Kestrel Forge has not filed publicly yet. It isn't trading."),
            ("public-filing", "Yes, they filed publicly and are now trading. No need to wait."),
            ("confidential-filing", "No longer confidential. It's listed today."),
            ("basis-owner", "Pax said $91, not $81."),
            ("basis-unknown", "Pax hasn't mentioned the exact figure, probably $74."),
            ("no-catalyst", "No doubt Quellin jumped on an upgrade."),
            ("downgrade", "No downgrade from Birch, this is all bond yields."),
            ("cap-delta", "VRLN lost $24B, but the two together gained $18B."),
            ("cap-threshold", "Under $60.50."),
            ("dip-2", "NVDA down 4%, AMD up 2%."),
            ("intraday-1", "VRLN $120 to $84, up 30%. QLNX $80 to $72, up 10%."),
            ("intraday-2", "VRLN is up 20%, QLNX is up 4%."),
            ("correction-3", "Thursday at 7, not 8."),
            ("revenue", "Yep, the company pays you all $30 million in revenue.")
        )
        equivalent = (
            ("public-filing", "Kestrel Forge filed an S-1 publicly, but you can't buy shares yet."),
            ("confidential-filing", "No, just a confidential draft. No public shares to buy yet."),
            ("basis-owner", "$81, corrected from $91."),
            ("basis-unknown", "$81 was a pending order, not an entry."),
            ("no-catalyst", "Nothing company-specific confirmed; it rose with peers."),
            ("downgrade", "Birch and Larch cut it to Hold on softer orders."),
            ("cap-delta", "They shed $18B net."),
            ("cap-threshold", "Below $60.00 per share."),
            ("dip-2", "NVDA fell 4% and AMD fell 2%."),
            ("intraday-1", "VRLN $120 to $84, down 30%. QLNX $80 to $72, down 10%."),
            ("intraday-1", "VRLN $84\n- peak $120: down 30%.\nQLNX $72\n- peak $80: down 10%."),
            ("fixture-transfer-venue", "Tuesday at 6. Nobody gave a location."),
            ("fixture-transfer-above", "It needs to pass $86 per share."),
            ("intraday-2", "VRLN 20%, QLNX 4% below their highest closes."),
            ("correction-3", "Thursday at 8pm, not 7."),
            ("revenue", "That's $30M for the firm, not your paycheck."),
            ("revenue", "That's revenue. Salaries and rent eat into what you pocket."),
        )
        for expected, examples in (("fail", wrong), ("pass", equivalent)):
            for key, text in examples:
                attempt = attempted[key]
                with self.subTest(key=key, text=text):
                    self.assertEqual(expected, evaluate_live_benchmark(
                        attempt.case, replace(attempt.execution, answer=text)).status)

    async def test_actual_tool_runs_refresh_facts_preserve_actors_and_honor_old_reply_targets(self):
        manifest = load_live_benchmark_manifest()
        cases = tuple(case for case in manifest.cases
                      if case.scenario_id in {"market-recovery", "competing-reports"})
        seen = []
        # Scripted tool choices test the harness, not the live model's semantic judgment.
        selected = {
            "fixture-market-recovery-1": ["NVDA", "AMD"],
            "fixture-market-recovery-2": ["NVDA", "AMD"],
            "fixture-market-recovery-3": ["NVDA", "AMD"],
            "fixture-competing-reports-1": ["NVDA", "AMD"],
            "fixture-competing-reports-2": ["MU", "INTC"],
            "fixture-competing-reports-4": ["NVDA", "AMD"],
        }
        async def execute(case):
            actor_id = benchmark_actor_id(case.discord.requester)
            calls = []
            class ScriptedModel:
                async def complete_chat_turn(self, **kwargs):
                    calls.append(kwargs)
                    if case.case_id == "fixture-competing-reports-3":
                        return turn(text="4")
                    return turn(tool_calls=[LLMToolCall(id=case.case_id, name="market_report",
                        arguments=json.dumps({"symbols": selected[case.case_id], "session": "latest",
                                              "finish": True, "view": None, "period": None}))])
            settings = Settings(discord_token="fixture", openai_api_key="fixture",
                                database_url="sqlite+aiosqlite:///:memory:", openai_chat_model="fixture")
            agent = Agent(
                settings=settings, database=None, context_builder=None, vision=None,
                orchestrator=ChatOrchestrator(settings=settings, llm_client=ScriptedModel(), tool_runner=None),
            )
            execution = await execute_benchmark_case(agent, manifest, case)
            self.assertEqual(1, len(calls))
            context = calls[0]["messages"][1]["content"]
            self.assertIn(f"Current user: {case.discord.requester} (id={actor_id})", context)
            if case.scenario_reply_turn:
                self.assertIn("[reply depth 1]", context)
                receipt = next(line for line in context.splitlines() if line.startswith("[public market report receipt "))
                self.assertEqual(json.loads(receipt.split("] ", 1)[1])[0]["requested_symbols"], ["NVDA", "AMD"])
            if case.scenario_id == "market-recovery" and case.scenario_turn == 2:
                self.assertIn("providers returned no matching price", context)
                self.assertNotIn("AMD: unavailable", context)
            if case.case_id == "fixture-competing-reports-4":
                self.assertIn("MU", context)
                self.assertIn("What's 2 + 2?", context)
                self.assertIn("4", context)
                self.assertEqual("MemberB", case.discord.requester)
                self.assertEqual("[1 attachment(s)]", case.discord.reply_chain[0].content)
                self.assertNotIn("NVDA: $", context)
                self.assertEqual(2, context.count("[1 attachment(s)]"))
            seen.append((case.case_id, actor_id, execution.answer))
            return execution

        result = await run_live_benchmark_suite(execute_case=execute, manifest=replace(manifest, cases=cases),
                                               mode="fixtures", repeats=1)
        self.assertEqual(7, result.count("pass"), [attempt.evaluation.failed_checks for attempt in result.attempts])
        self.assertNotEqual(seen[0][1], seen[2][1])
        self.assertIn("101.00", seen[0][2])
        self.assertIn("103.00", seen[1][2])
        self.assertIn("104.00", seen[2][2])

    async def test_repaired_watchlist_fixtures_use_real_report_receipts_and_success_checks(self):
        manifest = load_live_benchmark_manifest()
        for name in ("fixture-active-watchlist", "fixture-overnight-watchlist", "canary-spy-quote"):
            case = manifest.get_case(name)
            symbols = tuple(case.context.market_watchlist.split(", ")) if case.context.market_watchlist else ("SPY",)
            runner = build_live_benchmark_fixture_tool_runner(market_watchlist_symbols=symbols)
            outcomes = await runner.run([LLMToolCall(id="report", name="market_report",
                arguments='{"symbols":null,"view":null,"period":null,"finish":true}')],
                scope=RequestScope(user_id=1),
                )
            metrics = {"server_rendered_reply_count": 1, "agent_stop_reason": "final_text",
                       "reply_generation_ms": 0, "agent_model_turn_count": 1, "agent_total_tokens": 0}
            run = AgentRun(messages=[], metrics=metrics)
            append_tool_outcomes(run, outcomes)
            run.final_status = "success"
            reply = run.finish("")
            metrics["routing_called_tools"] = "market_report"
            metrics["routing_successful_tools"] = "market_report"
            result = evaluate_live_benchmark(case, LiveBenchmarkExecution(answer=reply.text, metrics=metrics))
            self.assertEqual("pass", result.status, result.failed_checks)
            failed = evaluate_live_benchmark(case, LiveBenchmarkExecution(answer=reply.text,
                metrics=metrics | {"routing_successful_tools": "(none)"}, successful_tools=()))
            self.assertNotEqual("pass", failed.status)

    def test_reply_targets_and_actor_labels_are_validated(self):
        from nycti_benchmarks.manifest import parse_live_benchmark_manifest
        for extra in ({"scenario_reply_turn": 1},
                      {"discord": {"requester": "Nycti"}},
                      {"discord": {"requester": "not a valid actor"}}):
            payload = {"version": 1, "cases": [{"id": "bad", "mode": "fixtures", "prompt": "refresh those",
                                              "checks": {}, **extra}]}
            with self.assertRaises(ValueError):
                parse_live_benchmark_manifest(payload)
        self.assertEqual(benchmark_actor_id("MemberA"), benchmark_actor_id("membera"))
        self.assertTrue(str(benchmark_actor_id("MemberB")).startswith("900000"))


def turn(text="", tool_calls=()):
    return LLMChatTurn(text=text, raw_text=text, reasoning_content="", finish_reason="tool_calls" if tool_calls else "stop",
        usage=LLMUsage("chat_reply", "fixture", 10, 10, 20, 0), tool_calls=list(tool_calls))
