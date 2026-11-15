"""Offline execution contracts for the same scenarios used by paid live runs."""
from dataclasses import replace
import json
import time
from types import SimpleNamespace
import unittest

from nycti.agent_trace import AgentTrace
from nycti.chat.orchestrator import ChatOrchestrator
from nycti.chat.run_state import AgentBudget, AgentPermissions, AgentRun
from nycti.chat.loop_messages import append_tool_outcomes
from nycti.config import Settings
from nycti.live_benchmark_discord import build_live_benchmark_message_context
from nycti.live_benchmark_scenarios import benchmark_actor_id
from nycti.live_benchmarks import (
    LIVE_BENCHMARK_FIXTURE_NOW,
    LiveBenchmarkExecution, build_live_benchmark_fixture_tool_runner,
    evaluate_live_benchmark, load_live_benchmark_manifest, run_live_benchmark_suite,
)
from nycti.llm.tool_calls import LLMToolCall
from nycti.llm.types import LLMChatTurn, LLMUsage
from nycti.message_context import MessageContextCollector


class MarketConversationRegressions(unittest.IsolatedAsyncioTestCase):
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
        template = MessageContextCollector(bot=SimpleNamespace(cached_messages=[]), channel_context_limit=12,
            max_reply_chain_depth=3, max_linked_message_count=3, max_context_image_count=3,
            anchor_context_per_side=1)
        async def execute(case):
            started = time.perf_counter()
            ctx = await build_live_benchmark_message_context(case, template_collector=template,
                                                            now=LIVE_BENCHMARK_FIXTURE_NOW)
            context = "\n".join(ctx.context_lines)
            if case.scenario_reply_turn:
                self.assertIn("[reply depth 1]", context)
                self.assertIn('"requested_symbols": ["NVDA", "AMD"]', context)
            if case.scenario_id == "market-recovery" and case.scenario_turn == 2:
                self.assertIn("AMD: unavailable", context)
            if case.case_id == "fixture-competing-reports-4":
                self.assertIn("MU", context)
                self.assertIn("What's 2 + 2?", context)
                self.assertIn("4", context)
                self.assertEqual("MemberB", case.discord.requester)
                self.assertIn('NVDA', case.discord.reply_chain[0].content)
                self.assertNotIn("MU", case.discord.reply_chain[0].content)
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
            orchestrator = object.__new__(ChatOrchestrator)
            orchestrator.settings = Settings(discord_token="fixture", openai_api_key="fixture",
                                             database_url="sqlite+aiosqlite:///:memory:")
            orchestrator.llm_client = ScriptedModel()
            orchestrator.tool_runner = build_live_benchmark_fixture_tool_runner(case.tool_fixtures,
                market_watchlist_symbols=tuple(case.context.market_watchlist.split(", ")) if case.context.market_watchlist else ())
            orchestrator.agent_budget = AgentBudget()
            metrics = {}
            answer, _ = await orchestrator.run_chat_with_tools(chat_model="fixture",
                messages=[{"role": "user", "content": context}, {"role": "user", "content": case.prompt}],
                guild_id=None, channel_id=None, user_id=actor_id, source_message_id=None,
                request_text=case.prompt, metrics=metrics)
            metrics["reply_generation_ms"] = round((time.perf_counter() - started) * 1000)
            self.assertEqual(1, len(calls))
            seen.append((case.case_id, actor_id, answer))
            return LiveBenchmarkExecution(answer=answer, metrics=metrics)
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
                guild_id=None, channel_id=None, user_id=1, source_message_id=None,
                permissions=AgentPermissions(),
                run_id="fixture", step_index=1)
            run = AgentRun(messages=[])
            metrics = {"server_rendered_reply_count": 1, "agent_stop_reason": "final_text",
                       "reply_generation_ms": 0, "agent_model_turn_count": 1, "agent_total_tokens": 0}
            append_tool_outcomes(run, outcomes, metrics=metrics, trace=AgentTrace(enabled=False))
            metrics["routing_called_tools"] = "market_report"
            metrics["routing_successful_tools"] = "market_report"
            result = evaluate_live_benchmark(case, LiveBenchmarkExecution(answer=outcomes[0].direct_reply, metrics=metrics))
            self.assertEqual("pass", result.status, result.failed_checks)
            failed = evaluate_live_benchmark(case, LiveBenchmarkExecution(answer=outcomes[0].direct_reply,
                metrics=metrics | {"routing_successful_tools": "(none)"}, successful_tools=()))
            self.assertNotEqual("pass", failed.status)

    def test_reply_targets_and_actor_labels_are_validated(self):
        from nycti.live_benchmarks import parse_live_benchmark_manifest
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
